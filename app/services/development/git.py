"""Git for development runs, behind an argument guard.

The Factory may only clone, fetch, add or remove worktrees, read status, diffs and revisions, and delete its own
local `factory/` branches. It never commits, pushes, tags, merges, rebases or resets: `ensure_allowed_git` rejects
any other command before a process starts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...domain.errors import FactoryError, PolicyViolation
from .env import GIT_EXTRA, scrubbed_environment
from .process import ProcessResult, ProcessRunner

FACTORY_BRANCH_PREFIX = "factory/"
# `-c key=value` options allowed before the subcommand (an empty credential helper forces anonymous access).
ALLOWED_CONFIG = frozenset({"credential.helper=", "core.longpaths=true"})
ALLOWED_SUBCOMMANDS = frozenset({"clone", "fetch", "worktree", "status", "diff", "rev-parse", "branch"})
ALLOWED_WORKTREE_ACTIONS = frozenset({"add", "remove"})
# Options that make git run other programs or change configuration; never needed by the Factory.
FORBIDDEN_OPTIONS = ("--upload-pack", "--receive-pack", "--exec", "--template", "--ext-diff", "--textconv",
                     "--output", "-u")
DEFAULT_TIMEOUT_S = 600.0


class GitError(FactoryError):
    default_code = "WORKSPACE_FAILED"


def _subcommand(args: list[str]) -> str:
    rest = list(args)
    while len(rest) >= 2 and rest[0] in {"-C", "-c"}:
        rest = rest[2:]
    return rest[0] if rest else "git"


def ensure_allowed_git(args: list[str]) -> None:
    """Raise PolicyViolation unless `args` (without the leading `git`) is a command the Factory may run."""
    if any(not isinstance(arg, str) or "\n" in arg or "\x00" in arg for arg in args):
        raise PolicyViolation("Git arguments must be single-line strings.")
    rest = list(args)
    if rest == ["--version"]:
        return
    while rest and rest[0] in {"-C", "-c"}:
        if len(rest) < 2:
            raise PolicyViolation(f"git {rest[0]} needs a value.")
        if rest[0] == "-c" and rest[1] not in ALLOWED_CONFIG:
            raise PolicyViolation(f"git -c {rest[1]} is not allowed.")
        rest = rest[2:]
    if not rest:
        raise PolicyViolation("A git subcommand is required.")
    command, options = rest[0], rest[1:]
    if command not in ALLOWED_SUBCOMMANDS:
        raise PolicyViolation(f"git {command} is not allowed: the Factory never commits, pushes, tags, merges, "
                              "rebases or resets.")
    for index, option in enumerate(options):
        if option == "--":
            break
        if option.startswith(FORBIDDEN_OPTIONS):
            raise PolicyViolation(f"git {command} {option} is not allowed.")
        if option in {"-c", "--config"} or option.startswith("--config="):
            allowed = (command == "clone" and option == "--config"
                       and options[index + 1:index + 2] == ["core.longpaths=true"])
            if not allowed:
                raise PolicyViolation("git may only set core.longpaths=true when cloning.")
    if command == "worktree" and (not options or options[0] not in ALLOWED_WORKTREE_ACTIONS):
        raise PolicyViolation("Only git worktree add and git worktree remove are allowed.")
    if command == "branch":
        if len(options) != 2 or options[0] != "-D" or not options[1].startswith(FACTORY_BRANCH_PREFIX):
            raise PolicyViolation("Only git branch -D factory/<name> (a local Factory branch) is allowed.")
    if command == "fetch" and any(option.startswith(("--refmap", "--recurse-submodules")) for option in options):
        raise PolicyViolation("This git fetch option is not allowed.")


@dataclass(frozen=True)
class GitClient:
    runner: ProcessRunner
    executable: str = "git"
    timeout_s: float = DEFAULT_TIMEOUT_S

    def environment(self) -> dict[str, str]:
        return scrubbed_environment(extra=GIT_EXTRA)

    def run(self, args: list[str], *, cwd: Path, check: bool = True, timeout_s: float | None = None,
            stdout_path: Path | None = None, accept: tuple[int, ...] = (0,)) -> ProcessResult:
        ensure_allowed_git(args)
        result = self.runner.run([self.executable, *args], cwd=cwd, env=self.environment(),
                                 timeout_s=timeout_s or self.timeout_s, stdout_path=stdout_path)
        failed = result.error is not None or result.timed_out or result.exit_code not in accept
        if check and failed:
            raise GitError(self.describe_failure(args, result), detail=f"git {_subcommand(args)}")
        return result

    @staticmethod
    def describe_failure(args: list[str], result: ProcessResult) -> str:
        subcommand = _subcommand(args)
        if result.error:
            return f"Git could not run: {result.error}"
        if result.timed_out:
            return f"git {subcommand} did not finish in time."
        reason = (result.stderr.strip().splitlines() or [""])[-1][:300]
        return f"git {subcommand} failed (exit code {result.exit_code}){': ' + reason if reason else ''}."

    def version(self, cwd: Path) -> ProcessResult:
        return self.run(["--version"], cwd=cwd, check=False, timeout_s=60)

    def rev_parse(self, repo: Path, *args: str) -> str:
        return self.run(["-C", str(repo), "rev-parse", *args], cwd=repo).stdout.strip()

    def branch_exists(self, repo: Path, branch: str) -> bool:
        result = self.run(["-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo,
                          check=False)
        return result.ok and bool(result.stdout.strip())
