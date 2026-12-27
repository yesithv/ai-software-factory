"""Ollama adapter (local LLM) using the /api/chat endpoint with JSON-schema structured outputs."""

from __future__ import annotations

import time
from typing import Any, Callable, Sequence

import httpx

from ..domain.errors import LLMError, PolicyViolation
from ..logging_setup import get_logger
from ..ports.llm import ChatMessage, LLMHealth, LLMResponse

log = get_logger("ollama")

# The Factory only reads model metadata and generates text. Pulling, deleting, copying or creating
# models is never allowed from the application.
ALLOWED_ENDPOINTS = frozenset({("GET", "/api/version"), ("GET", "/api/tags"), ("POST", "/api/chat")})

DEFAULT_OPTIONS: dict[str, Any] = {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": 3072}
# Connection refused or reset (not timeouts): retried once.
RETRYABLE_CONNECTION_ERRORS = (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)


def _enforce_allowed_endpoint(request: httpx.Request) -> None:
    if (request.method.upper(), request.url.path) not in ALLOWED_ENDPOINTS:
        raise PolicyViolation(f"Blocked Ollama {request.method} {request.url.path}: endpoint not allowed by the Factory.")


def _same_model(requested: str, available: str) -> bool:
    def normalize(name: str) -> str:
        name = name.strip().lower()
        return name if ":" in name else f"{name}:latest"

    return normalize(requested) == normalize(available)


class OllamaProvider:
    provider_name = "ollama"

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "llama3.2:latest",
        timeout_s: float = 180.0,
        health_timeout_s: float = 5.0,
        allow_remote: bool = False,
        options: dict[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
        retry_delay_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = timeout_s
        self._health_timeout_s = health_timeout_s
        self._retry_delay_s = retry_delay_s
        self._sleep = sleep
        self._options = {**DEFAULT_OPTIONS, **(options or {})}
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            transport=transport,
            trust_env=allow_remote,  # a local server must never be reached through a proxy
            event_hooks={"request": [_enforce_allowed_endpoint]},
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url(self) -> str:
        return self._base_url

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ health

    def check_health(self) -> LLMHealth:
        base = {"provider": self.provider_name, "base_url": self._base_url, "model": self._model}
        try:
            version = self._request("GET", "/api/version", timeout=self._health_timeout_s).json().get("version")
            tags = self._request("GET", "/api/tags", timeout=self._health_timeout_s).json()
        except LLMError as exc:
            return LLMHealth(ok=False, error_code=exc.code, message=exc.message, **base)
        except ValueError:
            return LLMHealth(ok=False, error_code="LLM_UNAVAILABLE",
                             message="Ollama returned an unexpected response to the health check.", **base)

        models = [str(item.get("name") or item.get("model")) for item in tags.get("models", []) if isinstance(item, dict)]
        available = any(_same_model(self._model, name) for name in models)
        server = f"Ollama {version}" if version else "Ollama"
        if not available:
            return LLMHealth(
                ok=False, version=version, model_available=False, available_models=models,
                error_code="LLM_MODEL_NOT_FOUND",
                message=f"{server} is running, but the model {self._model} is not installed.",
                **base,
            )
        return LLMHealth(
            ok=True, version=version, model_available=True, available_models=models,
            message=f"Connected to {server} with model {self._model}.",
            **base,
        )

    # ------------------------------------------------------------------ generation

    def complete_json(self, messages: Sequence[ChatMessage], schema: dict[str, Any]) -> LLMResponse:
        payload = {
            "model": self._model,
            "messages": [message.as_dict() for message in messages],
            "stream": False,
            "format": schema,
            "options": self._options,
        }
        started = time.monotonic()
        response = self._request("POST", "/api/chat", json=payload)
        try:
            data = response.json()
            content = data["message"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMError("Ollama returned a response without a message.", code="LLM_INVALID_OUTPUT") from exc
        if not isinstance(content, str):
            raise LLMError("Ollama returned a non-text message.", code="LLM_INVALID_OUTPUT")

        total_ns = data.get("total_duration")
        duration_ms = int(total_ns / 1_000_000) if isinstance(total_ns, (int, float)) else int((time.monotonic() - started) * 1000)
        log.info(
            "Ollama completed in %d ms (prompt tokens: %s, output tokens: %s, finish: %s)",
            duration_ms, data.get("prompt_eval_count"), data.get("eval_count"), data.get("done_reason"),
            extra={"provider": self.provider_name, "model": self._model, "duration_ms": duration_ms},
        )
        return LLMResponse(
            content=content,
            model=str(data.get("model") or self._model),
            duration_ms=duration_ms,
            prompt_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
            finish_reason=data.get("done_reason"),
        )

    # ------------------------------------------------------------------ internals

    def _request(self, method: str, path: str, *, json: Any = None, timeout: float | None = None) -> httpx.Response:
        kwargs: dict[str, Any] = {}
        if json is not None:
            kwargs["json"] = json
        if timeout is not None:
            kwargs["timeout"] = timeout
        for attempt in (1, 2):
            try:
                response = self._client.request(method, path, **kwargs)
                break
            except httpx.TimeoutException as exc:  # never retried: the model may still be working
                limit = timeout or self._timeout_s
                raise LLMError(f"Ollama did not respond within {limit:g} seconds.", code="LLM_TIMEOUT") from exc
            except RETRYABLE_CONNECTION_ERRORS as exc:
                if attempt == 1:
                    # A VPN or network change can drop the local connection once; retry a single time.
                    log.warning("Connection to Ollama failed (%s); retrying once", exc.__class__.__name__)
                    self._sleep(self._retry_delay_s)
                    continue
                raise LLMError(
                    f"Could not connect to Ollama at {self._base_url} ({exc.__class__.__name__}).",
                    code="LLM_UNAVAILABLE") from exc
            except httpx.HTTPError as exc:
                raise LLMError(
                    f"Could not connect to Ollama at {self._base_url} ({exc.__class__.__name__}).", code="LLM_UNAVAILABLE"
                ) from exc

        if response.status_code == 200:
            return response
        try:
            error_text = str((response.json() or {}).get("error", ""))[:300]
        except ValueError:
            error_text = response.text[:300]
        detail = f"HTTP {response.status_code}" + (f": {error_text}" if error_text else "")
        if response.status_code == 404 and "not found" in error_text.lower():
            raise LLMError(f"The model {self._model} is not installed in Ollama.", code="LLM_MODEL_NOT_FOUND", detail=detail)
        raise LLMError(f"Ollama returned an error (HTTP {response.status_code}).", code="LLM_UNAVAILABLE", detail=detail)
