"""Claude Code as the coding agent (offline: the CLI is a scripted fake; git works on local repositories only)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import create_app
from app.config import ConfigError, load_settings
from app.db.database import Database
from app.db.stage_models import SqlStageModelStore
from app.domain.coding_agents import CLAUDE, COPILOT, agent_for_provider, cost_text
from app.domain.errors import PolicyViolation
from app.services.development.agent import CopilotCliRunner
from app.services.development.claude_agent import (ClaudeCodeRunner, agent_prompt, build_claude_args,
                                                   ensure_safe_claude_args, read_result, result_error, usage_from)
from app.services.development.process import ProcessResult
from app.services.stage_models import StageModels
from tests.test_development import (HybridRunner, approve, development_runs, origin, run_development,  # noqa: F401
                              start, svc)

pytestmark = pytest.mark.local_processes("git")

SHELL = ("shell(flutter:*)", "shell(dart:*)")
SIGNED_IN = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "private@example.com"})
SIGNED_OUT = json.dumps({"loggedIn": False, "authMethod": "none"})


def result_event(**changes) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "result": "Changed the files. Tests pass.",
            "total_cost_usd": 1.23456, "num_turns": 9, "modelUsage": {"claude-opus-5-6": {"costUSD": 1.23456}}, **changes}


def claude(files: dict[str, str] | None = None, *, auth: tuple[int, str] = (0, SIGNED_IN), exit_code: int = 0,
           event: dict | None = None):
    """A scripted Claude Code: `auth status`, and sessions that edit the worktree and stream JSON events."""

    def handler(call):
        if call.args[1:] == ["auth", "status"]:
            return auth
        for relative, text in (files or {}).items():
            target = call.cwd / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        lines = [{"type": "system", "subtype": "init"}, event or result_event(), {"type": "system", "subtype": "x"}]
        return exit_code, "\n".join(map(json.dumps, lines)) + "\n"

    return handler


def sessions(runner) -> list:
    return [call for call in runner.calls if Path(call.args[0]).stem == "claude" and "-p" in call.args]


@pytest.fixture
def claude_app(settings, fake_github, fake_llm, origin):  # noqa: F811
    runner = HybridRunner()
    runner.missing = {"copilot"}
    runner.handlers["claude"] = claude()
    application = create_app(settings.with_overrides(coding_agent="claude"), github_reader=fake_github,
                             llm_provider=fake_llm, process_runner=runner, clone_url=lambda repository: str(origin))
    application.config["runner"] = runner
    yield application
    application.extensions["factory"].close()


# ---------------------------------------------------------------- flags


def build(**changes) -> list[str]:
    return build_claude_args("claude", **{"shell_tools": SHELL, "max_budget_usd": 5.0, "model": "opus", **changes})


def test_the_command_has_narrow_permissions():
    args = build()
    pairs = set(zip(args, args[1:]))
    for flag, value in (("--model", "opus"), ("--permission-mode", "dontAsk"), ("--max-budget-usd", "5"),
                        ("--tools", "Read,Edit,Write,Glob,Grep,Bash"),
                        ("--allowedTools", "Edit(*),Write(*),Bash(flutter *),Bash(dart *)"),
                        ("--disallowedTools", "Bash(git *),Bash(gh *),mcp__*")):
        assert (flag, value) in pairs
    for flag in ("-p", "--restricted", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in args
    assert "--add-dir" not in args and "--bare" not in args


@pytest.mark.parametrize("flags", [["--dangerously-skip-permissions"], ["--resume", "x"], ["--continue"], ["--bare"],
                                   ["--mcp-config", "x.json"], ["--settings", "x.json"], ["--add-dir", "C:\\"],
                                   ["--permission-mode=bypassPermissions"], ["--allowedTools", "Bash"]])
def test_flags_that_widen_permissions_are_refused(flags):
    with pytest.raises(PolicyViolation):
        ensure_safe_claude_args([*build(), *flags], shell_tools=SHELL)


@pytest.mark.parametrize("flag", ["--restricted", "--safe-mode", "--strict-mcp-config", "-p"])
def test_every_safety_flag_is_required(flag):
    with pytest.raises(PolicyViolation, match=flag):
        ensure_safe_claude_args([arg for arg in build() if arg != flag], shell_tools=SHELL)


@pytest.mark.parametrize("old, new", [("dontAsk", "bypassPermissions"), ("Bash(git *),Bash(gh *),mcp__*", "mcp__*"),
                                      ("Read,Edit,Write,Glob,Grep,Bash", "default")])
def test_changed_permission_values_are_refused(old, new):
    with pytest.raises(PolicyViolation, match="missing or wrong"):
        ensure_safe_claude_args([new if arg == old else arg for arg in build()], shell_tools=SHELL)


@pytest.mark.parametrize("tool", ["shell(git:*)", "shell(gh:*)", "shell(*)", "write", "shell(a),Bash(b:*)"])
def test_unsafe_shell_tools_are_refused(tool):
    with pytest.raises(PolicyViolation):
        build(shell_tools=(tool,))


# ---------------------------------------------------------------- results


def test_usage_and_errors_come_from_the_result_event(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text('not json "result"\n' + json.dumps(result_event()) + '\n{"type":"system","x":"result"}\n',
                    encoding="utf-8")
    result = read_result(path)
    usage = usage_from(result)
    assert (usage.estimated_cost_usd, usage.models, usage.ai_credits) == (1.2346, ["claude-opus-5-6"], None)
    assert result_error(result) is None
    assert "FACTORY_CODING_MAX_BUDGET_USD" in result_error(result_event(subtype="error_max_budget_usd", is_error=True))
    assert "Not logged in" in result_error(result_event(is_error=True, result="Not logged in"))
    assert "without a final result" in result_error(read_result(tmp_path / "missing.jsonl"))
    assert usage_from(None).estimated_cost_usd is None


def test_a_session_that_reports_an_error_with_exit_code_0_is_not_completed(fake_processes, tmp_path):
    fake_processes.handlers["claude"] = claude(event=result_event(is_error=True, result="Usage limit reached"))
    result = ClaudeCodeRunner(fake_processes).run("Task", worktree=tmp_path, attempt_dir=tmp_path / "attempt-1",
                                                  run_dir=tmp_path, shell_tools=SHELL, timeout_s=5)
    assert result.status == "failed" and result.usage.estimated_cost_usd == 1.2346
    assert "Usage limit reached" in (tmp_path / "attempt-1" / "stderr.log").read_text(encoding="utf-8")


def test_a_timeout_keeps_the_partial_transcript(fake_processes, tmp_path):
    fake_processes.handlers["claude"] = lambda call: ProcessResult(exit_code=1, duration_ms=5, timed_out=True,
                                                                   stdout='{"type":"system"}\n')
    result = ClaudeCodeRunner(fake_processes).run("Task", worktree=tmp_path, attempt_dir=tmp_path / "a",
                                                  run_dir=tmp_path, shell_tools=SHELL, timeout_s=5)
    assert result.status == "timeout" and result.agent_error is None
    assert (tmp_path / "a" / "session.jsonl").read_text(encoding="utf-8") == '{"type":"system"}\n'


def test_images_are_readable_and_named_in_the_prompt(fake_processes, tmp_path):
    fake_processes.handlers["claude"] = claude()
    image = tmp_path / "images" / "image-1.png"
    ClaudeCodeRunner(fake_processes).run("Task", worktree=tmp_path, attempt_dir=tmp_path / "a", run_dir=tmp_path,
                                         shell_tools=SHELL, timeout_s=5, attachments=[image])
    call = sessions(fake_processes)[0]
    assert ("--add-dir", str(image.parent)) in set(zip(call.args, call.args[1:]))
    assert str(image) in call.stdin_text and call.stdin_text.startswith("Task\n")
    assert "Read tool" not in agent_prompt("Task", [])


def test_the_environment_has_no_api_key_and_no_powershell_tool(fake_processes, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "D:\\claude")
    env = ClaudeCodeRunner(fake_processes).environment()
    assert "secret-value" not in env.values()
    assert env["CLAUDE_CONFIG_DIR"] == "D:\\claude" and env["CLAUDE_CODE_USE_POWERSHELL_TOOL"] == "0"


# ---------------------------------------------------------------- configuration


def stage_models(settings, tmp_path, runner, **options):
    db = Database(f"sqlite:///{(tmp_path / 'models.db').as_posix()}")
    db.init_schema()
    return StageModels(settings, SqlStageModelStore(db), runner, **options)


def test_the_environment_gives_the_first_agent(fake_processes, tmp_path):
    default = load_settings({})
    agent = stage_models(default, tmp_path, fake_processes).agent()
    assert isinstance(agent, CopilotCliRunner) and (agent.executable, agent.model) == ("copilot", None)
    chosen = load_settings({"FACTORY_CODING_AGENT": "Claude", "FACTORY_CODING_MAX_BUDGET_USD": "2.5"})
    agent = stage_models(chosen, tmp_path, fake_processes).agent()
    assert type(agent) is ClaudeCodeRunner
    assert (agent.executable, agent.model, agent.limit_text) == ("claude", "opus", "$2.50 (estimated)")
    assert load_settings({"FACTORY_CODING_AGENT": "claude", "FACTORY_CODING_MODEL": "sonnet"}).coding_model_name \
        == "sonnet"


@pytest.mark.parametrize("env", [{"FACTORY_CODING_AGENT": "other"}, {"FACTORY_CODING_MAX_BUDGET_USD": "0"},
                                 {"FACTORY_CODING_MAX_BUDGET_USD": "500"}])
def test_invalid_agent_settings_are_refused(env):
    with pytest.raises(ConfigError, match=next(iter(env))):
        load_settings(env)


def test_costs_in_different_units_are_never_added():
    assert cost_text(18.7, None) == "18.7 AI credits"
    assert cost_text(18.7, 0.5) == "18.7 AI credits + $0.50 (estimated)"
    assert cost_text(None, None) is None
    assert agent_for_provider("claude-code") is CLAUDE and agent_for_provider("copilot-cli") is COPILOT


# ---------------------------------------------------------------- readiness


def readiness(app):
    services = svc(app)
    return services.development.readiness(services.projects.get("demo"), force=True)


def test_readiness_checks_the_sign_in_without_showing_the_account(claude_app, caplog):
    ready = readiness(claude_app)
    assert ready.ok and ready.tool("Claude Code").version == "2.1.358"
    html = claude_app.test_client().get("/settings/").get_data(as_text=True)
    assert "Claude Code" in html and "FACTORY_CODING_MAX_BUDGET_USD" in html and "$5.00 (estimated)" in html
    assert "private@example.com" not in html + caplog.text


@pytest.mark.parametrize("auth, version, message", [
    ((1, SIGNED_OUT), "2.1.358", "not signed in"), ((0, "oops"), "2.1.358", "could not be read"),
    ((0, SIGNED_IN), "2.1.247", "too old"),
])
def test_readiness_explains_why_claude_cannot_be_used(claude_app, auth, version, message):
    runner = claude_app.config["runner"]
    runner.handlers["claude"] = claude(auth=auth)
    runner.versions["claude"] = f"{version} (Claude Code)"
    ready = readiness(claude_app)
    assert not ready.ok and message in ready.reason


def test_a_signed_out_claude_never_starts_a_run(claude_app, fake_github):
    client = claude_app.test_client()
    ref = approve(client, claude_app, fake_github)
    claude_app.config["runner"].handlers["claude"] = claude(auth=(1, SIGNED_OUT))
    start(client, approval_hash=ref.approval_hash)
    assert development_runs(claude_app) == [] and sessions(claude_app.config["runner"]) == []


# ---------------------------------------------------------------- a whole development run


def test_an_approved_change_is_developed_with_claude(claude_app, fake_github):
    client = claude_app.test_client()
    _, run, record = run_development(client, claude_app, fake_github, agent=None, claude_agent=claude(
        {"lib/new.dart": "void main() {}\n"}))
    assert run.state.value == "succeeded", run.error_message
    assert (run.provider, run.model) == ("claude-code", "opus")
    assert (record.estimated_cost_usd, record.ai_credits) == (1.2346, None)
    assert record.models_used == ["claude-opus-5-6"] and record.checks_passed
    call = sessions(claude_app.config["runner"])[0]
    assert call.cwd == Path(record.worktree_path) and call.stdin_text.startswith("# Task for the coding agent")
    html = client.get(f"/executions/{run.id}").get_data(as_text=True)
    assert "$1.23 (estimated)" in html and "Changed the files. Tests pass." in html and "Copilot" not in html
    assert client.get(f"/executions/{run.id}/artifacts/attempt-1/session.jsonl").status_code == 200


def test_the_spending_limit_ends_the_run_with_a_clear_reason(claude_app, fake_github):
    _, run, record = run_development(
        claude_app.test_client(), claude_app, fake_github, agent=None,
        claude_agent=claude(exit_code=1, event=result_event(subtype="error_max_budget_usd", is_error=True)))
    assert (run.state.value, run.error_code) == ("failed", "CODING_AGENT_FAILED")
    assert "spending limit" in run.error_detail and record.estimated_cost_usd == 1.2346
