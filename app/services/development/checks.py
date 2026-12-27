"""Project checks the Factory runs itself after each agent attempt (it never trusts the agent's own summary)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ...schemas.development import CheckResult
from .env import scrubbed_environment
from .process import ProcessRunner

UI_TAIL_LINES = 40
RETRY_TAIL_LINES = 80
_SAFE_NAME = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class CheckSpec:
    name: str
    command: tuple[str, ...]

    @property
    def slug(self) -> str:
        return _SAFE_NAME.sub("-", self.name.lower()).strip("-")


@dataclass(frozen=True)
class StackProfile:
    stack: str
    tool: str  # executable that must be installed (its version is shown in the readiness checks)
    shell_tools: tuple[str, ...]  # shell commands the coding agent may run
    checks: tuple[CheckSpec, ...]
    preview_commands: tuple[str, ...] = ()

    @property
    def check_names(self) -> list[str]:
        return [check.name for check in self.checks]


FLUTTER_CHECKS = (
    CheckSpec("flutter pub get", ("flutter", "pub", "get")),
    CheckSpec("flutter analyze", ("flutter", "analyze")),
    CheckSpec("flutter test", ("flutter", "test")),
)
FLUTTER_BUILD_WEB = CheckSpec("flutter build web --release", ("flutter", "build", "web", "--release"))


def profile_for(stack: str, *, build_web: bool = False) -> StackProfile | None:
    """The development profile of a project stack. Only Flutter is supported in Slice 8."""
    if stack != "flutter":
        return None
    return StackProfile(
        stack="flutter", tool="flutter", shell_tools=("shell(flutter:*)", "shell(dart:*)"),
        checks=FLUTTER_CHECKS + ((FLUTTER_BUILD_WEB,) if build_web else ()),
        preview_commands=("flutter run -d web-server --web-port 8080 --release",),
    )


def tail_lines(text: str, count: int) -> str:
    return "\n".join(text.rstrip().splitlines()[-count:])


def read_tail(path: Path, count: int) -> str:
    try:
        return tail_lines(path.read_text(encoding="utf-8", errors="replace"), count)
    except OSError:
        return ""


class CheckRunner:
    def __init__(self, runner: ProcessRunner, *, timeout_s: float) -> None:
        self._runner = runner
        self._timeout_s = timeout_s

    def run_all(self, profile: StackProfile, worktree: Path, run_dir: Path, attempt: int) -> list[CheckResult]:
        folder = run_dir / "checks"
        folder.mkdir(parents=True, exist_ok=True)
        results = []
        for spec in profile.checks:
            log_file = folder / f"attempt-{attempt}-{spec.slug}.log"
            process = self._runner.run(list(spec.command), cwd=worktree, env=scrubbed_environment(),
                                       timeout_s=self._timeout_s, stdout_path=log_file, merge_stderr=True)
            if process.error:
                log_file.write_text(process.error + "\n", encoding="utf-8")
                status = "error"
            elif process.timed_out:
                with open(log_file, "a", encoding="utf-8") as handle:
                    handle.write(f"\n[Factory] Stopped after {self._timeout_s:g} seconds (FACTORY_CHECK_TIMEOUT_SECONDS).\n")
                status = "timeout"
            else:
                status = "passed" if process.exit_code == 0 else "failed"
            results.append(CheckResult(name=spec.name, command=list(spec.command), status=status,
                                       exit_code=process.exit_code, duration_ms=process.duration_ms,
                                       log=log_file.relative_to(run_dir).as_posix(),
                                       tail=read_tail(log_file, UI_TAIL_LINES)))
        return results
