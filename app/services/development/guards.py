"""Deterministic guards on the agent's result. A violation fails the run; a warning is shown for review."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from ...config import is_within
from ...schemas.development import ChangedFile

# Searched in the lines the agent added; any match fails the run (the diff is never published with a secret).
SECRET_PATTERNS = (
    ("a GitHub token (ghp_)", re.compile(r"ghp_")),
    ("a GitHub token (github_pat_)", re.compile(r"github_pat_")),
    ("a GitHub App installation token (ghs_)", re.compile(r"ghs_")),
    ("an Authorization header", re.compile(r"Authorization:", re.IGNORECASE)),
    ("a private key or PEM block (-----BEGIN)", re.compile(r"-----BEGIN|BEGIN .*PRIVATE KEY")),
)
DEPENDENCY_FILES = frozenset({"pubspec.yaml", "pubspec.lock"})
MAX_CHANGED_LINES = 500


def added_lines(patch_text: str) -> list[str]:
    """Lines added by a unified diff (file headers excluded)."""
    added = []
    in_hunk = False
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
    return added


def secret_findings(patch_text: str) -> list[str]:
    found = []
    lines = added_lines(patch_text)
    for label, pattern in SECRET_PATTERNS:
        if any(pattern.search(line) for line in lines):
            found.append(f"The diff adds what looks like {label}. Remove it before the change can be used.")
    return found


def path_violation(path: str, worktree: Path) -> str | None:
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if not parts or ".." in parts or PurePosixPath(path).is_absolute():
        return f"{path}: the path is outside the worktree."
    if parts[0].lower() == ".github":
        return f"{path}: files under .github/ (workflows and repository settings) must not be changed."
    if parts[-1].lower() == "codeowners":
        return f"{path}: CODEOWNERS files must not be changed."
    target = worktree / Path(*parts)
    if not is_within(target, worktree):
        return f"{path}: the path resolves outside the worktree (for example through a link)."
    return None


def scope_violations(*, head: str, base_sha: str, current_branch: str, expected_branch: str,
                     files: list[ChangedFile], worktree: Path) -> list[str]:
    violations = []
    if head != base_sha:
        violations.append(f"HEAD moved from the base commit {base_sha[:12]} to {head[:12]}: the agent must not "
                          "commit or switch branches.")
    if current_branch != expected_branch:
        violations.append(f"The worktree is on {current_branch or 'a detached HEAD'} instead of {expected_branch}.")
    for item in files:
        problem = path_violation(item.path, worktree)
        if problem:
            violations.append(problem)
    return violations


def result_warnings(files: list[ChangedFile], *, lines_added: int, lines_removed: int) -> list[str]:
    warnings = []
    dependency = sorted({item.path for item in files if PurePosixPath(item.path).name.lower() in DEPENDENCY_FILES})
    if dependency:
        warnings.append(f"Dependencies changed ({', '.join(dependency)}). Review new or upgraded packages.")
    total = lines_added + lines_removed
    if total > MAX_CHANGED_LINES:
        warnings.append(f"The diff changes {total} lines (more than {MAX_CHANGED_LINES}). Review it carefully; "
                        "the task asked for a minimal change.")
    if any(item.added is None for item in files):
        warnings.append("The diff contains binary files; they are not shown in the diff viewer.")
    return warnings
