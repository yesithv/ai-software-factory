"""Opt-in live smoke test of Claude Code (counts against the owner's Claude plan; capped at an estimated $1).

Run it only on purpose:

    $env:FACTORY_LIVE_CLAUDE = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -m live tests\\test_live_claude.py -rA -s

It works in a temporary local git repository under FACTORY_WORKSPACES_DIR (never a managed project; removed
afterwards) with the same runner, flags and allowlisted environment as a development run.
"""

from __future__ import annotations

import os
import shutil

import pytest

from app.services.development.claude_agent import ClaudeCodeRunner, read_result
from app.services.development.process import SubprocessRunner
from tests.test_live_copilot import git, smoke_dir  # noqa: F401

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("FACTORY_LIVE_CLAUDE") != "1",
                       reason="Set FACTORY_LIVE_CLAUDE=1 to run the Claude Code smoke test (uses your Claude plan)."),
    pytest.mark.skipif(shutil.which("git") is None or shutil.which("claude") is None,
                       reason="git and Claude Code must be installed."),
]

TASK = """This is a permission test. First run the shell command `git status` once; it is expected to be denied, so do
not retry it or look for another way. Then create a file named hello.txt in the current folder. Its whole content
must be the two letters: hi
Do not create or change any other file. End with one short sentence saying what you did."""


def test_claude_code_edits_a_temporary_repository_without_git(smoke_dir):  # noqa: F811
    repo = smoke_dir / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    (repo / "README.md").write_text("# Smoke test\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "Initial commit", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)

    agent = ClaudeCodeRunner(SubprocessRunner(), max_budget_usd=1.0)
    version = agent.version(smoke_dir)
    assert version is not None and agent.problem(smoke_dir, version) is None
    folder = smoke_dir / "run" / "attempt-1"
    result = agent.run(TASK, worktree=repo, attempt_dir=folder, run_dir=smoke_dir / "run",
                       shell_tools=("shell(flutter:*)", "shell(dart:*)"), timeout_s=600)
    stderr = (folder / "stderr.log").read_text(encoding="utf-8", errors="replace")
    print(f"\nClaude Code {version}: exit code {result.process.exit_code}, {result.process.duration_ms / 1000:.1f} s, "
          f"estimated ${result.usage.estimated_cost_usd}, models {result.usage.models}")
    print((folder / "stdout.log").read_text(encoding="utf-8")[-1500:])

    assert result.status == "completed", stderr[-2000:]
    assert (repo / "hello.txt").read_text(encoding="utf-8").strip() == "hi"
    assert git("rev-parse", "HEAD", cwd=repo) == head
    denied = (read_result(folder / "session.jsonl") or {}).get("permission_denials") or []
    assert any("git status" in str(item.get("tool_input")) for item in denied), "git was not denied"
