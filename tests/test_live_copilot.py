"""Opt-in live smoke test of GitHub Copilot CLI (costs AI credits, capped at 10).

Run it only on purpose:

    $env:FACTORY_LIVE_COPILOT = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -m live tests\\test_live_copilot.py -rA -s

It works in a temporary local git repository (never a managed project, never trusted with --trust-folder) with the
same runner, flags, allowlisted environment and prompt method as a development run, and confirms that:
the prompt reaches the agent through stdin, the agent can edit an untrusted folder, HEAD does not move and the
usage file is written.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from app.services.development.agent import DEFAULT_PROMPT_METHOD, CopilotCliRunner, read_usage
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


def test_copilot_cli_edits_an_untrusted_temporary_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    (repo / "README.md").write_text("# Smoke test\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "Initial commit", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    run_dir = tmp_path / "run"

    agent = CopilotCliRunner(SubprocessRunner(), max_ai_credits=10)
    version = agent.version(tmp_path)
    result = agent.run(TASK, worktree=repo, attempt_dir=run_dir / "attempt-1", run_dir=run_dir, shell_tools=(),
                       timeout_s=600)

    stdout = (run_dir / "attempt-1" / "stdout.log").read_text(encoding="utf-8", errors="replace")
    stderr = (run_dir / "attempt-1" / "stderr.log").read_text(encoding="utf-8", errors="replace")
    usage = read_usage(run_dir / "attempt-1" / "usage.json")
    print(f"\nCopilot CLI {version}, prompt via {DEFAULT_PROMPT_METHOD}: exit code {result.process.exit_code}, "
          f"{result.process.duration_ms / 1000:.1f} s, AI credits {usage.ai_credits}, models {usage.models}")
    print(f"Agent output:\n{stdout[-1500:]}\nErrors:\n{stderr[-1500:]}")

    assert result.status == "completed", stderr[-2000:]
    assert (repo / "hello.txt").read_text(encoding="utf-8").strip() == "hi"
    assert git("rev-parse", "HEAD", cwd=repo) == head
    assert (run_dir / "attempt-1" / "usage.json").is_file()
