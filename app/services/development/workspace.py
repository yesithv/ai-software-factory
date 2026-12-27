"""Managed clones and per-run worktrees under FACTORY_WORKSPACES_DIR (always outside the Factory repository).

Layout:
    <workspaces>\\<owner>__<repo>\\repo                 managed clone (anonymous HTTPS, core.longpaths=true)
    <workspaces>\\<owner>__<repo>\\wt\\i<n>-r<run_id>    worktree of one development run
    <workspaces>\\runs\\r<run_id>\\                       artifacts of one run (kept when the worktree is discarded)
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ...config import PROJECT_ROOT, is_within
from ...domain.errors import PolicyViolation
from ...schemas.development import ChangedFile
from .git import GitClient, GitError

NO_INDEX_NULL = "/dev/null"


def github_clone_url(repository: str) -> str:
    return f"https://github.com/{repository}.git"


def branch_name(issue_number: int, approval_hash: str) -> str:
    return f"factory/issue-{issue_number}-{approval_hash[:8]}"


@dataclass(frozen=True)
class PreparedWorkspace:
    clone: Path
    worktree: Path
    branch: str
    base_sha: str


@dataclass(frozen=True)
class WorkspaceChanges:
    head: str
    current_branch: str
    files: list[ChangedFile] = field(default_factory=list)
    patch: bytes = b""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.patch).hexdigest()

    @property
    def patch_text(self) -> str:
        return self.patch.decode("utf-8", errors="replace")

    @property
    def lines_added(self) -> int:
        return sum(item.added or 0 for item in self.files)

    @property
    def lines_removed(self) -> int:
        return sum(item.removed or 0 for item in self.files)


def parse_porcelain(output: str) -> list[tuple[str, str]]:
    """`git status --porcelain=v1 -z` entries as (two-letter status, path)."""
    entries = output.split("\0")
    found: list[tuple[str, str]] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC":
            index += 1  # the original path of a staged rename or copy follows
        found.append((status, path))
    return found


def parse_numstat(output: str) -> dict[str, tuple[int | None, int | None]]:
    """`git diff --numstat -z --no-renames` as {path: (added, removed)}; binary files report None."""
    stats: dict[str, tuple[int | None, int | None]] = {}
    for entry in output.split("\0"):
        parts = entry.split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        stats[path] = (int(added) if added.isdigit() else None, int(removed) if removed.isdigit() else None)
    return stats


def count_new_file_lines(patch: bytes) -> int | None:
    text = patch.decode("utf-8", errors="replace")
    if "GIT binary patch" in text or "\nBinary files " in text:
        return None
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    return sum(1 for line in lines[start:] if line.startswith("+"))


class WorkspaceManager:
    def __init__(self, root: Path, git: GitClient, *, factory_root: Path = PROJECT_ROOT,
                 clone_url: Callable[[str], str] = github_clone_url) -> None:
        self.root = root
        self._git = git
        self._factory_root = factory_root
        self._clone_url = clone_url

    # ------------------------------------------------------------------ paths

    def validation_error(self) -> str | None:
        """Why the workspaces folder cannot be used, or None."""
        if not self.root.is_absolute():
            return "The workspaces folder must be an absolute path."
        if is_within(self.root, self._factory_root):
            return "The workspaces folder must be outside the Factory repository."
        if self.root.exists() and not self.root.is_dir():
            return "The workspaces path exists but is not a folder."
        if not self.root.exists() and not self.root.parent.is_dir():
            return f"The parent folder {self.root.parent} does not exist."
        return None

    def repo_folder(self, repository: str) -> Path:
        owner, name = repository.split("/", 1)
        return self.root / f"{owner}__{name}"

    def clone_dir(self, repository: str) -> Path:
        return self.repo_folder(repository) / "repo"

    def worktree_dir(self, repository: str, issue_number: int, run_id: int) -> Path:
        return self.repo_folder(repository) / "wt" / f"i{issue_number}-r{run_id}"

    def run_dir(self, run_id: int) -> Path:
        return self.root / "runs" / f"r{run_id}"

    def ensure_worktree_path(self, repository: str, path: Path) -> Path:
        """A worktree path must lie inside <workspaces>\\<owner>__<repo>\\wt (never anywhere else)."""
        folder = self.repo_folder(repository) / "wt"
        if not is_within(path, folder) or path.resolve() == folder.resolve():
            raise PolicyViolation(f"{path} is not a worktree folder of the Factory.")
        if is_within(path, self._factory_root):
            raise PolicyViolation("A worktree can never be inside the Factory repository.")
        return path

    # ------------------------------------------------------------------ prepare and discard

    def prepare(self, repository: str, base_branch: str, issue_number: int, run_id: int, approval_hash: str,
                progress: Callable[[str], None] = lambda _message: None) -> PreparedWorkspace:
        problem = self.validation_error()
        if problem:
            raise GitError(problem, code="DEVELOPMENT_NOT_READY")
        clone = self.clone_dir(repository)
        clone.parent.mkdir(parents=True, exist_ok=True)
        if not (clone / ".git").exists():
            if clone.exists() and any(clone.iterdir()):
                raise GitError(f"{clone} exists but is not a git clone. Move it aside and start again.")
            progress("Cloning the repository (first run only)")
            self._git.run(["-c", "credential.helper=", "clone", "--config", "core.longpaths=true", "--",
                           self._clone_url(repository), str(clone)], cwd=clone.parent, timeout_s=1800)
        progress(f"Fetching origin/{base_branch}")
        self._git.run(["-C", str(clone), "-c", "credential.helper=", "fetch", "origin", base_branch], cwd=clone)
        base_sha = self._git.rev_parse(clone, "--verify", "--quiet", f"refs/remotes/origin/{base_branch}^{{commit}}")
        if not base_sha:
            raise GitError(f"origin/{base_branch} was not found in {repository}.")
        worktree = self.ensure_worktree_path(repository, self.worktree_dir(repository, issue_number, run_id))
        if worktree.exists():
            raise GitError(f"The worktree folder {worktree} already exists.")
        branch = branch_name(issue_number, approval_hash)
        if self._git.branch_exists(clone, branch):
            # Left over by an earlier run whose worktree is gone; git refuses if a worktree still uses it.
            self._git.run(["-C", str(clone), "branch", "-D", branch], cwd=clone)
        progress(f"Creating the worktree on branch {branch}")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self._git.run(["-C", str(clone), "worktree", "add", "-b", branch, str(worktree), base_sha], cwd=clone)
        head = self._git.rev_parse(worktree, "HEAD")
        if head != base_sha:
            raise GitError(f"The new worktree is at {head[:12]} instead of {base_sha[:12]}.")
        return PreparedWorkspace(clone=clone, worktree=worktree, branch=branch, base_sha=base_sha)

    def discard(self, repository: str, worktree: Path, branch: str | None) -> None:
        """Remove a run's worktree and its local branch. The run's artifacts are kept."""
        worktree = self.ensure_worktree_path(repository, worktree)
        clone = self.clone_dir(repository)
        if not (clone / ".git").exists():
            raise GitError(f"The managed clone {clone} is missing, so the worktree cannot be removed with git.")
        self._git.run(["-C", str(clone), "worktree", "remove", "--force", str(worktree)], cwd=clone)
        if branch and self._git.branch_exists(clone, branch):
            self._git.run(["-C", str(clone), "branch", "-D", branch], cwd=clone)

    # ------------------------------------------------------------------ result

    def head(self, worktree: Path) -> tuple[str, str]:
        """The worktree's HEAD commit and its current branch name."""
        return self._git.rev_parse(worktree, "HEAD"), self._git.rev_parse(worktree, "--abbrev-ref", "HEAD")

    def changes(self, worktree: Path, base_sha: str, scratch: Path) -> WorkspaceChanges:
        """Everything that differs from the base commit, including new (untracked) files, as one git patch."""
        head, current_branch = self.head(worktree)
        status = parse_porcelain(self._git.run(
            ["-C", str(worktree), "status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=worktree).stdout)
        diff_flags = ["--no-ext-diff", "--no-textconv", "--no-renames", "--binary"]
        scratch.mkdir(parents=True, exist_ok=True)
        tracked_file = scratch / "tracked.patch"
        self._git.run(["-C", str(worktree), "diff", *diff_flags, base_sha], cwd=worktree, stdout_path=tracked_file)
        patch = tracked_file.read_bytes()
        numstat = parse_numstat(self._git.run(
            ["-C", str(worktree), "diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--no-renames",
             base_sha], cwd=worktree).stdout)
        files = [ChangedFile(path=path, status="M", added=added, removed=removed)
                 for path, (added, removed) in numstat.items()]
        statuses = {path: code for code, path in status}
        for item in files:
            code = statuses.get(item.path, " M").strip() or "M"
            item.status = code[-1] if code != "??" else "A"
        for code, path in status:
            if code != "??":
                continue
            new_file = scratch / "new.patch"
            self._git.run(["-C", str(worktree), "diff", "--no-index", *diff_flags, "--", NO_INDEX_NULL, path],
                          cwd=worktree, stdout_path=new_file, accept=(0, 1))
            part = new_file.read_bytes()
            patch += part
            files.append(ChangedFile(path=path, status="A", added=count_new_file_lines(part), removed=0))
        for leftover in (tracked_file, scratch / "new.patch"):
            leftover.unlink(missing_ok=True)
        files.sort(key=lambda item: item.path)
        return WorkspaceChanges(head=head, current_branch=current_branch, files=files, patch=patch)
