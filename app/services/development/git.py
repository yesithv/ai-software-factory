"""Git for development runs and pull requests, behind an argument guard.

The Factory may only clone, fetch, add, remove or prune worktrees, read status, diffs and revisions, delete its own
local `factory/` branches, and, to open a pull request (Slice 9), apply a stored patch, commit it with
`--no-verify` and push exactly one `refs/heads/factory/issue-<n>-<hash8>` branch, never with --force. It never tags,
merges, rebases or resets: `ensure_allowed_git` rejects any other command before a process starts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ...domain.errors import FactoryError, PolicyViolation
from ...logging_setup import redact
from .env import git_environment
from .process import ProcessResult, ProcessRunner

FACTORY_BRANCH_PREFIX = "factory/"
# `-c key=value` options allowed before the subcommand (an empty credential helper forces anonymous access).
ALLOWED_CONFIG = frozenset({"credential.helper=", "core.longpaths=true", "commit.gpgsign=false"})
ALLOWED_SUBCOMMANDS = frozenset({"clone", "fetch", "worktree", "status", "diff", "rev-parse", "branch", "apply",
                                 "commit", "push"})
ALLOWED_WORKTREE_ACTIONS = frozenset({"add", "remove", "prune"})
ALLOWED_APPLY_MODES = frozenset({"--check", "--index"})
# The only refspec a push may use: the run's own branch, never another ref, never forced ("+").
PUSH_REFSPEC_RE = re.compile(r"^HEAD:refs/heads/factory/issue-[1-9][0-9]{0,9}-[0-9a-f]{8}$")
GITHUB_PUSH_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}\.git$")
# Options that make git run other programs or change configuration; never needed by the Factory.
FORBIDDEN_OPTIONS = ("--upload-pack", "--receive-pack", "--exec", "--template", "--ext-diff", "--textconv",
                     "--output", "-u")
DEFAULT_TIMEOUT_S = 600.0


class GitError(FactoryError):
    default_code = "WORKSPACE_FAILED"


def push_refspec(branch: str) -> str:
    return f"HEAD:refs/heads/{branch}"


def _is_push_target(url: str) -> bool:
    """The project's GitHub repository over HTTPS, or (in the offline tests) a local repository given by absolute
    path. Never a remote name or a URL with credentials, and never a network share."""
    if GITHUB_PUSH_URL_RE.match(url):
        return True
    return Path(url).is_absolute() and not url.startswith(("\\\\", "//"))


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
        raise PolicyViolation(f"git {command} is not allowed: the Factory never tags, merges, rebases or resets, "
                              "and commits and pushes only its own pull request branch.")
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
        raise PolicyViolation("Only git worktree add, remove and prune are allowed.")
    if command == "worktree" and options[0] == "prune" and len(options) != 1:
        raise PolicyViolation("git worktree prune takes no options.")
    if command == "branch":
        if len(options) != 2 or options[0] != "-D" or not options[1].startswith(FACTORY_BRANCH_PREFIX):
            raise PolicyViolation("Only git branch -D factory/<name> (a local Factory branch) is allowed.")
    if command == "fetch" and any(option.startswith(("--refmap", "--recurse-submodules")) for option in options):
        raise PolicyViolation("This git fetch option is not allowed.")
    if command == "apply" and (len(options) != 2 or options[0] not in ALLOWED_APPLY_MODES
                               or options[1].startswith("-")):
        raise PolicyViolation("Only git apply --check <patch> and git apply --index <patch> are allowed.")
    if command == "commit" and (len(options) != 3 or options[:2] != ["--no-verify", "-F"]
                                or options[2].startswith("-")):
        raise PolicyViolation("Only git commit --no-verify -F <message file> is allowed.")
    if command == "push":
        _ensure_guarded_push(options)


def _ensure_guarded_push(options: list[str]) -> None:
    """The single allowed push: `push --no-verify <repository URL> HEAD:refs/heads/factory/issue-<n>-<hash8>`."""
    if len(options) != 3 or options[0] != "--no-verify":
        raise PolicyViolation("Only git push --no-verify <repository> HEAD:refs/heads/factory/issue-<n>-<hash8> is "
                              "allowed (never --force, --all, --tags, --mirror or --delete).")
    target, refspec = options[1], options[2]
    if not _is_push_target(target):
        raise PolicyViolation("git push must name the project's https://github.com/<owner>/<repo>.git URL.")
    if not PUSH_REFSPEC_RE.match(refspec):
        raise PolicyViolation(f"git push may only push HEAD to refs/heads/factory/issue-<n>-<hash8>, not {refspec}.")


@dataclass(frozen=True)
class GitClient:
    runner: ProcessRunner
    executable: str = "git"
    timeout_s: float = DEFAULT_TIMEOUT_S

    def environment(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return git_environment(extra)

    def run(self, args: list[str], *, cwd: Path, check: bool = True, timeout_s: float | None = None,
            stdout_path: Path | None = None, accept: tuple[int, ...] = (0,),
            env: dict[str, str] | None = None) -> ProcessResult:
        """`env` adds the bot identity or GIT_CONFIG_* variables (pull requests only); see env.git_environment."""
        ensure_allowed_git(args)
        result = self.runner.run([self.executable, *args], cwd=cwd, env=self.environment(env),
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
        reason = redact((result.stderr.strip().splitlines() or [""])[-1])[:300]
        return f"git {subcommand} failed (exit code {result.exit_code}){': ' + reason if reason else ''}."

    def version(self, cwd: Path) -> ProcessResult:
        return self.run(["--version"], cwd=cwd, check=False, timeout_s=60)

    def rev_parse(self, repo: Path, *args: str) -> str:
        return self.run(["-C", str(repo), "rev-parse", *args], cwd=repo).stdout.strip()

    def branch_exists(self, repo: Path, branch: str) -> bool:
        result = self.run(["-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo,
                          check=False)
        return result.ok and bool(result.stdout.strip())
