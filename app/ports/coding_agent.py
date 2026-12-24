"""Coding-agent port (planned for v0.3; intentionally not implemented in v0.1).

A future runner (for example GitHub Copilot CLI in non-interactive mode, or another local agent)
will receive an approved, immutable proposal and work in an isolated Git worktree. The Factory
will never run untrusted edits in its own source directory, push to protected branches or merge.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CodingTask:
    repository: str
    issue_number: int
    base_branch: str
    proposal_content_hash: str
    instructions: str
    allowed_commands: tuple[str, ...] = ()
    time_limit_s: int = 1800


@dataclass
class CodingResult:
    exit_code: int
    changed_files: list[str] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""


class CodingAgentRunner(Protocol):
    name: str

    def run(self, task: CodingTask, workdir: Path) -> CodingResult: ...
