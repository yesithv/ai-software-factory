"""Opt-in live smoke test of GitHub Copilot CLI (costs AI credits, capped at 30, the CLI's minimum cap).

Run it only on purpose:

    $env:FACTORY_LIVE_COPILOT = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -m live tests\\test_live_copilot.py -rA -s

It works in a temporary local git repository (never a managed project, never trusted with --trust-folder) with the
same runner, flags, allowlisted environment and prompt method as a development run, and confirms that:
the prompt reaches the agent through stdin, the agent can edit an untrusted folder, HEAD does not move and the
usage file is written. Like real worktrees and run folders, the repository lives under FACTORY_WORKSPACES_DIR (not
in the system temp folder, which the agent cannot use because of --disallow-temp-dir); it is removed afterwards.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from app.config import DEFAULT_WORKSPACES_DIR, MIN_AI_CREDITS
from app.services.development.agent import (DEFAULT_PROMPT_METHOD, PROMPT_VIA_FILE, SWITCH_FLAGS, CopilotCliRunner,
                                            read_usage)
from app.services.development.process import SubprocessRunner

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("FACTORY_LIVE_COPILOT") != "1",
                       reason="Set FACTORY_LIVE_COPILOT=1 to run the Copilot CLI smoke test (costs AI credits)."),
    pytest.mark.skipif(shutil.which("git") is None or shutil.which("copilot") is None,
                       reason="git and the Copilot CLI must be installed."),
]

TASK = """Create a file named hello.txt in the current folder. Its whole content must be the two letters: hi
Do not create or change any other file. Do not use git. End with one short sentence saying what you did."""


def git(*args: str, cwd) -> str:
    return subprocess.run(["git", "-c", "user.name=Factory Smoke Test", "-c", "user.email=smoke@example.com",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def smoke_dir():
    root = Path(os.environ.get("FACTORY_WORKSPACES_DIR") or DEFAULT_WORKSPACES_DIR) / "smoke-tests"
    folder = root / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    yield folder

    def writable(function, path, _error):  # git object files are read-only on Windows
        os.chmod(path, stat.S_IWRITE)
        function(path)

    shutil.rmtree(folder, onexc=writable)
    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()


def test_copilot_cli_edits_an_untrusted_temporary_repository(smoke_dir):
    tmp_path = smoke_dir
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    (repo / "README.md").write_text("# Smoke test\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "Initial commit", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    run_dir = tmp_path / "run"

    agent = CopilotCliRunner(SubprocessRunner(), max_ai_credits=MIN_AI_CREDITS)
    version = agent.version(tmp_path)
    result, folder = _attempt(agent, repo, run_dir, 1)
    method = agent.prompt_method
    if result.status != "completed" and not (repo / "hello.txt").exists() and result.usage.ai_credits in (None, 0):
        # The prompt never reached the model: try the documented fallback once, so this single run picks the method.
        print(f"\nThe {method} prompt method failed without any work; trying {PROMPT_VIA_FILE}.")
        agent.prompt_method = PROMPT_VIA_FILE
        result, folder = _attempt(agent, repo, run_dir, 2)

    stdout = (folder / "stdout.log").read_text(encoding="utf-8", errors="replace")
    stderr = (folder / "stderr.log").read_text(encoding="utf-8", errors="replace")
    usage = read_usage(folder / "usage.json")
    print(f"\nCopilot CLI {version}, prompt via {agent.prompt_method}, flags {' '.join(SWITCH_FLAGS)}: exit code "
          f"{result.process.exit_code}, {result.process.duration_ms / 1000:.1f} s, AI credits {usage.ai_credits}, "
          f"models {usage.models}")
    print(f"Agent output:\n{stdout[-1500:]}\nErrors:\n{stderr[-1500:]}")

    assert result.status == "completed", stderr[-2000:]
    assert (repo / "hello.txt").read_text(encoding="utf-8").strip() == "hi"
    assert git("rev-parse", "HEAD", cwd=repo) == head
    assert (folder / "usage.json").is_file()
    assert agent.prompt_method == DEFAULT_PROMPT_METHOD, (
        f"Only the {agent.prompt_method} prompt method works: set DEFAULT_PROMPT_METHOD accordingly.")


def _attempt(agent: CopilotCliRunner, repo, run_dir, number: int):
    folder = run_dir / f"attempt-{number}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "task.md").write_text(TASK, encoding="utf-8")
    return agent.run(TASK, worktree=repo, attempt_dir=folder, run_dir=run_dir, shell_tools=(), timeout_s=600), folder
