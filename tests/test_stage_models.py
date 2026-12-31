"""The provider and model of each stage, chosen in Settings (offline: every CLI is a scripted fake)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import create_app
from app.adapters.cli_llm import build_prompt, extract_json
from app.config import Settings
from app.domain.coding_agents import CLAUDE
from app.domain.errors import LLMError
from app.domain.stages import ModelChoice
from app.ports.llm import ChatMessage, LLMHealth
from app.services.development.claude_agent import OllamaCodeRunner
from app.services.development.process import ProcessResult
from app.services.stage_models import is_ollama_cloud, parse_copilot_models
from tests.conftest import COPILOT_HELP, FakeLLMProvider, set_csrf, valid_analysis
from tests.test_claude_agent import SIGNED_IN, SIGNED_OUT, claude, result_event, sessions
from tests.test_development import HybridRunner, origin, run_development, svc  # noqa: F401

pytestmark = pytest.mark.local_processes("git")
MESSAGES = [ChatMessage("system", "Rules"), ChatMessage("user", "Issue text")]


@pytest.fixture
def runner():
    return HybridRunner()


@pytest.fixture
def stage_app(settings, fake_github, fake_llm, origin, runner):  # noqa: F811
    fake_llm.health = LLMHealth(ok=True, provider="ollama", base_url="x", model="fake-model:1b", message="Connected.",
                                available_models=["fake-model:1b", "qwen3.5:9b", "glm:cloud"])
    runner.handlers["claude"] = claude()
    application = create_app(settings, github_reader=fake_github, llm_provider=fake_llm, process_runner=runner,
                             clone_url=lambda repository: str(origin))
    application.config["runner"] = runner
    yield application
    application.extensions["factory"].close()


def choose(client, stage: str, choice: str, custom: str = "") -> str:
    return client.post(f"/settings/models/{stage}", data={"csrf_token": set_csrf(client), "choice": choice,
                                                             "custom_model": custom},
                       follow_redirects=True).get_data(as_text=True)


# ---------------------------------------------------------------- Settings


def test_settings_offers_the_available_models_of_each_provider(stage_app):
    html = stage_app.test_client().get("/settings/").get_data(as_text=True)
    assert "Models by stage" in html
    for value in ("ollama|qwen3.5:9b", "claude|opus", "claude|sonnet", "copilot|", "copilot|gpt-6-sol"):
        assert html.count(f'value="{value}"') == 2  # one per stage
    assert "glm:cloud" not in html  # it would send the Issue to a remote server
    assert 'value="ollama|fake-model:1b" selected' in html and 'value="copilot|" selected' in html


def test_the_choice_is_saved_per_stage_and_survives_a_restart(stage_app, settings, fake_github, fake_llm):
    client = stage_app.test_client()
    assert "Issue analysis now uses sonnet (Claude). It applies to new executions." in \
        choose(client, "analysis", "claude|sonnet")
    assert "Development now uses opus (Claude)" in choose(client, "development", "claude|opus")
    html = client.get("/settings/").get_data(as_text=True)
    assert 'value="claude|sonnet" selected' in html and 'value="claude|opus" selected' in html
    again = create_app(settings, github_reader=fake_github, llm_provider=fake_llm, process_runner=HybridRunner())
    assert svc(again).stage_models.choice("analysis") == ModelChoice("claude", "sonnet")
    assert svc(again).stage_models.choice("development") == ModelChoice("claude", "opus")
    svc(again).close()


def test_another_model_name_keeps_the_selected_provider(stage_app):
    client = stage_app.test_client()
    choose(client, "development", "copilot|", "gpt-7")
    assert svc(stage_app).stage_models.choice("development") == ModelChoice("copilot", "gpt-7")
    assert 'value="copilot|gpt-7" selected' in client.get("/settings/").get_data(as_text=True)


@pytest.mark.parametrize("choice, custom, message", [
    ("other|x", "", "Choose a provider"), ("", "", "Choose a provider"), ("claude|", "", "Choose a model"),
    ("claude|opus", "--resume", "The model name can only"), ("claude|opus", "a b", "The model name can only"),
    ("ollama|glm:cloud", "", "runs on Ollama&#39;s servers"),
])
def test_invalid_choices_change_nothing(stage_app, choice, custom, message):
    assert message in choose(stage_app.test_client(), "analysis", choice, custom)
    assert not svc(stage_app).stage_models.is_saved("analysis")


def test_an_unknown_stage_is_not_found(stage_app):
    client = stage_app.test_client()
    data = {"csrf_token": set_csrf(client), "choice": "claude|opus"}
    assert client.post("/settings/models/review", data=data).status_code == 404


def test_saving_says_when_the_provider_is_not_ready(stage_app, runner):
    runner.handlers["claude"] = claude(auth=(1, SIGNED_OUT))
    client = stage_app.test_client()
    assert "It is not ready yet: Claude Code: not signed in" in choose(client, "analysis", "claude|sonnet")
    assert "It is not ready yet: Claude Code: not signed in" in choose(client, "development", "claude|opus")
    runner.missing = {"claude"}
    assert "Claude (Claude Code), not installed" in client.get("/settings/").get_data(as_text=True)


def test_the_copilot_models_come_from_its_own_help():
    assert parse_copilot_models(COPILOT_HELP) == ["claude-sonnet-5.5", "gpt-6-sol"]
    assert parse_copilot_models("nothing useful") == []
    assert is_ollama_cloud("glm:cloud") and is_ollama_cloud("gpt-oss:120b-cloud") and not is_ollama_cloud("qwen3.5:9b")


# ---------------------------------------------------------------- analysis with a CLI


def analyze(app, number: int = 84):
    services = svc(app)
    project = services.projects.get("demo")
    return services.scheduler.request_analysis(project, number)


def cli_calls(runner, stem: str) -> list:
    return [call for call in runner.calls if Path(call.args[0]).stem == stem and call.stdin_text]


def test_an_issue_is_analyzed_with_claude(stage_app, runner, fake_llm):
    answer = json.dumps(result_event(result=f"```json\n{json.dumps(valid_analysis())}\n```"))
    runner.handlers["claude"] = lambda call: (0, SIGNED_IN) if "auth" in call.args else (0, answer)
    choose(stage_app.test_client(), "analysis", "claude|sonnet")
    run = analyze(stage_app)
    assert (run.provider, run.model) == ("claude-code", "sonnet")
    assert svc(stage_app).worker.run_pending() == 1
    run = svc(stage_app).runs.get(run.id)
    assert run.state.value == "succeeded", run.error_message
    proposal = svc(stage_app).proposals.latest("demo", 84)
    assert (proposal.provider, proposal.model) == ("claude-code", "sonnet")
    assert fake_llm.calls == []
    call = cli_calls(runner, "claude")[0]
    pairs = set(zip(call.args, call.args[1:]))
    assert {("--tools", ""), ("--model", "sonnet"), ("--permission-mode", "dontAsk")} <= pairs
    assert "--restricted" in call.args and "--bare" not in call.args and "--allowedTools" not in call.args
    assert not call.cwd.exists()  # the empty temporary folder was removed


def test_an_issue_is_analyzed_with_copilot_without_any_tool(stage_app, runner):
    runner.handlers["copilot"] = lambda call: (0, json.dumps(valid_analysis()))
    choose(stage_app.test_client(), "analysis", "copilot|")
    run = analyze(stage_app)
    assert (run.provider, run.model) == ("copilot-cli", "CLI default")
    svc(stage_app).worker.run_pending()
    assert svc(stage_app).runs.get(run.id).state.value == "succeeded"
    call = cli_calls(runner, "copilot")[0]
    assert [call.args[i + 1] for i, arg in enumerate(call.args) if arg == "--deny-tool"] == \
        ["shell", "write", "read", "url"]
    assert "--allow-tool" not in call.args and "--model" not in call.args


def test_a_queued_run_keeps_the_model_it_was_created_with(stage_app, fake_llm, runner):
    run = analyze(stage_app)
    choose(stage_app.test_client(), "analysis", "claude|sonnet")
    svc(stage_app).worker.run_pending()
    assert svc(stage_app).runs.get(run.id).state.value == "succeeded"
    assert fake_llm.calls and not cli_calls(runner, "claude")


@pytest.mark.parametrize("outcome, code, message", [
    (ProcessResult(exit_code=None, duration_ms=0, error="claude was not found on PATH."), "LLM_UNAVAILABLE",
     "could not be started"),
    (ProcessResult(exit_code=1, duration_ms=5, timed_out=True), "LLM_TIMEOUT", "within 300 seconds"),
    ((1, json.dumps(result_event(is_error=True, result="Usage limit reached"))), "LLM_UNAVAILABLE", "Usage limit"),
    ((0, "not json"), "LLM_UNAVAILABLE", "reported an error"),
])
def test_cli_failures_become_analysis_errors(stage_app, runner, outcome, code, message):
    svc(stage_app).stage_models.save("analysis", "claude|sonnet")
    runner.handlers["claude"] = lambda call: outcome
    with pytest.raises(LLMError, match=message) as caught:
        svc(stage_app).stage_models.llm().complete_json(MESSAGES, {})
    assert caught.value.code == code


def test_the_prompt_has_the_rules_the_correction_and_the_schema():
    prompt = build_prompt([*MESSAGES, ChatMessage("assistant", "{bad"), ChatMessage("user", "Fix it")], {"type": "object"})
    assert prompt.index("Rules") < prompt.index("Issue text") < prompt.index("{bad") < prompt.index("Fix it")
    assert '{"type": "object"}' in prompt
    assert extract_json('Here:\n```json\n{"a": {"b": 1}}\n```') == '{"a": {"b": 1}}'
    assert extract_json(" no object ") == "no object"


# ---------------------------------------------------------------- development


def test_development_uses_the_model_chosen_in_settings(stage_app, fake_github, runner):
    client = stage_app.test_client()
    choose(client, "development", "claude|sonnet")
    _, run, record = run_development(client, stage_app, fake_github, agent=None,
                                     claude_agent=claude({"lib/new.dart": "void main() {}\n"}))
    assert run.state.value == "succeeded", run.error_message
    assert (run.provider, run.model, record.requested_model) == ("claude-code", "sonnet", "sonnet")
    call = sessions(runner)[0]
    assert ("--model", "sonnet") in set(zip(call.args, call.args[1:]))


def test_development_with_ollama_stays_on_this_pc_and_costs_nothing(stage_app, fake_github, runner, monkeypatch):
    models = svc(stage_app).stage_models
    local = FakeLLMProvider(model="qwen3.5:9b")
    monkeypatch.setattr(models, "_new_llm", lambda key, model: local)
    client = stage_app.test_client()
    choose(client, "development", "ollama|qwen3.5:9b")
    _, run, record = run_development(client, stage_app, fake_github, agent=None,
                                     claude_agent=claude({"lib/new.dart": "void main() {}\n"}, auth=(1, SIGNED_OUT)))
    assert run.state.value == "succeeded", run.error_message  # no Claude sign-in is needed
    assert (run.provider, run.model) == ("claude-code-ollama", "qwen3.5:9b")
    assert record.estimated_cost_usd is None
    call = sessions(runner)[0]
    assert call.env["ANTHROPIC_BASE_URL"] == Settings().ollama_base_url
    assert call.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "qwen3.5:9b"
    assert "--restricted" in call.args and "--max-budget-usd" not in call.args
    html = client.get(f"/executions/{run.id}").get_data(as_text=True)
    assert "Claude Code with Ollama" in html and "session.jsonl" in html


def test_ollama_development_needs_the_model_installed(stage_app, runner, tmp_path):
    server = FakeLLMProvider(health=LLMHealth(ok=False, provider="ollama", base_url="x", model="m",
                                              message="The model m is not installed."))
    agent = OllamaCodeRunner(runner, executable="claude", model="m", base_url="http://127.0.0.1:11434", server=server)
    assert agent.problem(tmp_path, "2.1.358") == "The model m is not installed."
    assert "too old" in agent.problem(tmp_path, "2.0.0") and agent.info is not CLAUDE
