from __future__ import annotations

import json

import httpx
import pytest

from app.adapters.ollama import OllamaProvider
from app.domain.errors import LLMError, PolicyViolation
from app.ports.llm import ChatMessage

MESSAGES = [ChatMessage("system", "rules"), ChatMessage("user", "issue")]
SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}


def provider_with(handler, **kwargs) -> OllamaProvider:
    kwargs.setdefault("retry_delay_s", 0)
    return OllamaProvider(transport=httpx.MockTransport(handler), **kwargs)


def tags_handler(models: list[str], version: str = "0.40.19"):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": version})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": name} for name in models]})
        return httpx.Response(500)

    return handler


def test_complete_json_sends_schema_and_deterministic_options():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "llama3.2:latest", "message": {"role": "assistant", "content": '{"summary": "ok"}'},
            "done_reason": "stop", "total_duration": 2_500_000_000, "prompt_eval_count": 100, "eval_count": 20,
        })

    response = provider_with(handler).complete_json(MESSAGES, SCHEMA)

    assert seen["path"] == "/api/chat"
    body = seen["body"]
    assert body["model"] == "llama3.2:latest"
    assert body["stream"] is False
    assert body["format"] == SCHEMA
    assert body["options"]["temperature"] == 0
    assert body["messages"] == [{"role": "system", "content": "rules"}, {"role": "user", "content": "issue"}]
    assert response.content == '{"summary": "ok"}'
    assert response.duration_ms == 2500
    assert (response.prompt_tokens, response.output_tokens, response.finish_reason) == (100, 20, "stop")


def test_health_reports_connected_model_and_normalizes_latest_tag():
    health = provider_with(tags_handler(["llama3.2:latest", "qwen2.5:7b"]), model="llama3.2").check_health()
    assert health.ok and health.model_available
    assert health.version == "0.40.19"
    assert "Connected to Ollama 0.40.19" in health.message


def test_health_reports_missing_model_with_installed_models():
    health = provider_with(tags_handler(["qwen2.5:7b"]), model="llama3.2:latest").check_health()
    assert not health.ok
    assert health.error_code == "LLM_MODEL_NOT_FOUND"
    assert health.available_models == ["qwen2.5:7b"]
    assert "is not installed" in health.message


def test_health_reports_unreachable_server():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    health = provider_with(handler).check_health()
    assert not health.ok
    assert health.error_code == "LLM_UNAVAILABLE"
    assert "Could not connect to Ollama" in health.message


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)), "LLM_UNAVAILABLE"),
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)), "LLM_TIMEOUT"),
        (lambda r: httpx.Response(404, json={"error": 'model "llama3.2:latest" not found, try pulling it first'}),
         "LLM_MODEL_NOT_FOUND"),
        (lambda r: httpx.Response(500, json={"error": "out of memory"}), "LLM_UNAVAILABLE"),
        (lambda r: httpx.Response(200, json={"done": True}), "LLM_INVALID_OUTPUT"),
        (lambda r: httpx.Response(200, text="not json"), "LLM_INVALID_OUTPUT"),
    ],
    ids=["connect-error", "timeout", "model-not-found", "server-error", "no-message", "not-json"],
)
def test_complete_json_maps_failures_to_error_codes(handler, code):
    with pytest.raises(LLMError) as excinfo:
        provider_with(handler).complete_json(MESSAGES, SCHEMA)
    assert excinfo.value.code == code
    assert excinfo.value.info.guidance


CHAT_OK = {"model": "llama3.2:latest", "message": {"role": "assistant", "content": '{"summary": "ok"}'}}


@pytest.mark.parametrize("error", [httpx.ConnectError("connection refused"), httpx.ReadError("connection reset"),
                                   httpx.RemoteProtocolError("server disconnected")],
                         ids=["refused", "reset", "disconnected"])
def test_a_dropped_connection_is_retried_once(error):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise error
        return httpx.Response(200, json=CHAT_OK)

    assert provider_with(handler).complete_json(MESSAGES, SCHEMA).content == '{"summary": "ok"}'
    assert calls == ["/api/chat", "/api/chat"]


def test_a_second_connection_error_or_a_timeout_is_not_retried_again():
    calls = []

    def refused(request):
        calls.append(request.url.path)
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(LLMError) as excinfo:
        provider_with(refused).complete_json(MESSAGES, SCHEMA)
    assert excinfo.value.code == "LLM_UNAVAILABLE" and len(calls) == 2

    calls.clear()

    def slow(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LLMError) as excinfo:
        provider_with(slow).complete_json(MESSAGES, SCHEMA)
    assert excinfo.value.code == "LLM_TIMEOUT" and len(calls) == 1


def test_server_error_detail_is_kept_for_diagnosis():
    with pytest.raises(LLMError) as excinfo:
        provider_with(lambda r: httpx.Response(500, json={"error": "out of memory"})).complete_json(MESSAGES, SCHEMA)
    assert "out of memory" in excinfo.value.detail


@pytest.mark.parametrize(("method", "path"), [("POST", "/api/pull"), ("DELETE", "/api/delete"), ("POST", "/api/create"),
                                              ("POST", "/api/generate")])
def test_only_read_and_chat_endpoints_are_allowed(method, path):
    calls = []
    provider = provider_with(lambda r: calls.append(r) or httpx.Response(200, json={}))
    with pytest.raises(PolicyViolation):
        provider._client.request(method, path)
    assert calls == []


def test_local_server_is_never_reached_through_environment_proxies():
    provider = provider_with(lambda r: httpx.Response(200))
    assert provider._client.trust_env is False
