"""Coding-agent port (Slice 8). `app.services.development.agent.CopilotCliRunner` implements it.

A runner receives the task prompt of an approved, immutable proposal and works in an isolated git worktree outside
the Factory repository. It never commits, pushes or merges; the Factory runs the project checks itself afterwards.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol


class CodingAgentRunner(Protocol):
    name: str
    executable: str

    def version(self, cwd: Path) -> str | None: ...

    def run(self, prompt: str, *, worktree: Path, attempt_dir: Path, run_dir: Path, shell_tools: tuple[str, ...],
            timeout_s: float, attachments: list[Path] | None = None,
            on_start: Callable[[int], None] | None = None) -> Any:
        """One new agent session in `worktree`; logs, transcript and usage go to `attempt_dir`."""
        ...
