"""Coding-agent port (Slice 8). Implemented by `CopilotCliRunner` (agent.py) and `ClaudeCodeRunner`
(claude_agent.py) in `app/services/development/`; the owner chooses one in Settings.

A runner receives the task prompt of an approved, immutable proposal and works in an isolated git worktree outside
the Factory repository. It never commits, pushes or merges; the Factory runs the project checks itself afterwards.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol

from ..domain.coding_agents import CodingAgentInfo


class CodingAgentRunner(Protocol):
    info: CodingAgentInfo
    name: str
    executable: str
    model: str | None

    @property
    def limit_text(self) -> str:
        """The spending limit of one attempt, in the agent's own unit."""
        ...

    def environment(self) -> dict[str, str]: ...

    def version(self, cwd: Path) -> str | None: ...

    def problem(self, cwd: Path, version: str) -> str | None:
        """Why the installed CLI cannot be used (too old, not signed in), or None. Never calls a model."""
        ...

    def run(self, prompt: str, *, worktree: Path, attempt_dir: Path, run_dir: Path, shell_tools: tuple[str, ...],
            timeout_s: float, attachments: list[Path] | None = None,
            on_start: Callable[[int], None] | None = None) -> Any:
        """One new agent session in `worktree`; logs, transcript and usage go to `attempt_dir`."""
        ...
