"""GitHub Copilot CLI as the coding agent, run non-interactively with narrow permissions.

Every attempt is a new session with the full flag set (never --resume/--continue: the CLI does not keep permission
settings across resumed sessions). The prompt goes through stdin; `-p @task.md` is the documented fallback.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ...domain.coding_agents import COPILOT
from ...domain.errors import PolicyViolation
from .env import scrubbed_environment
from .process import ProcessResult, ProcessRunner

PROMPT_VIA_STDIN = "stdin"
PROMPT_VIA_FILE = "file"
# Confirmed by the opt-in live smoke test (tests/test_live_copilot.py) on 2026-12-26 with Copilot CLI 1.0.129: the
# piped prompt works in a never-trusted folder without --trust-folder (6.6 AI credits for the smoke task). On
# 2026-12-28 it passed again with --disallow-temp-dir (the agent cannot use the system temp folder).
DEFAULT_PROMPT_METHOD = PROMPT_VIA_STDIN

BASE_ALLOWED_TOOLS = ("read", "write")
DENIED_TOOLS = ("shell(git:*)", "shell(gh:*)")
FORBIDDEN_FLAGS = frozenset({
    "--allow-all", "--yolo", "--allow-all-tools", "--allow-all-paths", "--allow-all-urls", "--allow-url",
    "--trust-folder", "--resume", "--continue", "--share-gist", "-r",
})
SWITCH_FLAGS = ("--no-ask-user", "--disable-builtin-mcps", "--no-auto-update", "--disallow-temp-dir")
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class AttemptFiles:
    folder: Path

    @property
    def prompt(self) -> Path:
        return self.folder / "prompt.md"

    @property
    def stdout(self) -> Path:
        return self.folder / "stdout.log"

    @property
    def stderr(self) -> Path:
        return self.folder / "stderr.log"

    @property
    def session(self) -> Path:
        return self.folder / "session.md"

    @property
    def events(self) -> Path:
        """Claude Code's transcript (one JSON event per line)."""
        return self.folder / "session.jsonl"

    @property
    def usage(self) -> Path:
        return self.folder / "usage.json"


@dataclass(frozen=True)
class Usage:
    ai_credits: float | None = None
    estimated_cost_usd: float | None = None
    models: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AgentRunResult:
    process: ProcessResult
    usage: Usage
    agent_error: str | None = None  # the CLI ended, but reported that the session did not finish well

    @property
    def status(self) -> str:
        if self.process.error:
            return "error"
        if self.process.timed_out:
            return "timeout"
        return "completed" if self.process.exit_code == 0 and not self.agent_error else "failed"


def build_agent_args(executable: str, *, shell_tools: tuple[str, ...], files: AttemptFiles, max_ai_credits: int,
                     model: str | None = None, attachments: list[Path] | None = None,
                     prompt_method: str = DEFAULT_PROMPT_METHOD, run_dir: Path | None = None) -> list[str]:
    args = [executable]
    for tool in (*BASE_ALLOWED_TOOLS, *shell_tools):
        args += ["--allow-tool", tool]
    for tool in DENIED_TOOLS:
        args += ["--deny-tool", tool]
    args += [*SWITCH_FLAGS, "--max-ai-credits", str(max_ai_credits),
             "--share", str(files.session), "--usage-output-file", str(files.usage), "--silent", "--no-color"]
    if model:
        args += ["--model", model]
    for attachment in attachments or []:
        args += ["--attachment", str(attachment)]
    if prompt_method == PROMPT_VIA_FILE:
        if run_dir is None:
            raise ValueError("The file prompt method needs the run directory.")
        args += ["--add-dir", str(run_dir), "-p", f"Read @{files.prompt} and complete the task it describes."]
    ensure_safe_agent_args(args, shell_tools=shell_tools)
    return args


def ensure_safe_agent_args(args: list[str], *, shell_tools: tuple[str, ...]) -> None:
    """Every required permission flag is present and no flag that widens permissions or resumes a session is."""
    for arg in args[1:]:
        name = arg.split("=", 1)[0]
        if name in FORBIDDEN_FLAGS:
            raise PolicyViolation(f"The coding agent must never run with {name}.")
    pairs = set(zip(args, args[1:]))
    required = [("--allow-tool", tool) for tool in (*BASE_ALLOWED_TOOLS, *shell_tools)]
    required += [("--deny-tool", tool) for tool in DENIED_TOOLS]
    missing = [f"{flag} {value}" for flag, value in required if (flag, value) not in pairs]
    missing += [flag for flag in (*SWITCH_FLAGS, "--max-ai-credits", "--share", "--usage-output-file")
                if flag not in args]
    if missing:
        raise PolicyViolation(f"The coding agent command is missing required flags: {', '.join(missing)}.")


def read_usage(path: Path) -> Usage:
    """AI credits and models from `--usage-output-file` (totalNanoAiu: 10^9 nano AIU = 1 AI credit)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Usage()
    if not isinstance(data, dict):
        return Usage()
    nano = data.get("totalNanoAiu")
    credits = round(nano / 1_000_000_000, 4) if isinstance(nano, (int, float)) else None
    metrics = data.get("modelMetrics")
    models = sorted(str(name) for name in metrics) if isinstance(metrics, dict) else []
    return Usage(ai_credits=credits, models=models)


class CopilotCliRunner:
    info = COPILOT
    name = COPILOT.provider

    def __init__(self, runner: ProcessRunner, *, executable: str = "copilot", max_ai_credits: int = 60,
                 model: str | None = None, prompt_method: str = DEFAULT_PROMPT_METHOD) -> None:
        self._runner = runner
        self.executable = executable
        self.max_ai_credits = max_ai_credits
        self.model = model
        self.prompt_method = prompt_method

    @property
    def limit_text(self) -> str:
        return f"{self.max_ai_credits} AI credits"

    def environment(self) -> dict[str, str]:
        return scrubbed_environment()

    def version(self, cwd: Path) -> str | None:
        result = self._runner.run([self.executable, "--version"], cwd=cwd, env=self.environment(), timeout_s=60)
        if not result.ok:
            return None
        match = VERSION_RE.search(result.stdout or result.stderr)
        return match.group(1) if match else (result.stdout.strip().splitlines() or [None])[0]

    def problem(self, cwd: Path, version: str) -> str | None:
        """The Copilot CLI has no command that reports its sign-in, so a signed-out CLI fails when a run starts."""
        return None

    def run(self, prompt: str, *, worktree: Path, attempt_dir: Path, run_dir: Path, shell_tools: tuple[str, ...],
            timeout_s: float, attachments: list[Path] | None = None,
            on_start: Callable[[int], None] | None = None) -> AgentRunResult:
        files = AttemptFiles(attempt_dir)
        attempt_dir.mkdir(parents=True, exist_ok=True)
        files.prompt.write_text(prompt, encoding="utf-8")
        args = build_agent_args(self.executable, shell_tools=shell_tools, files=files,
                                max_ai_credits=self.max_ai_credits, model=self.model, attachments=attachments,
                                prompt_method=self.prompt_method, run_dir=run_dir)
        result = self._runner.run(args, cwd=worktree, env=self.environment(), timeout_s=timeout_s,
                                  stdin_text=prompt if self.prompt_method == PROMPT_VIA_STDIN else None,
                                  stdout_path=files.stdout, stderr_path=files.stderr, on_start=on_start)
        return AgentRunResult(process=result, usage=read_usage(files.usage))
