"""LLM provider port.

Any provider that can return JSON constrained by a JSON schema can implement this interface
(Ollama in v0.1). Services depend only on this port, so providers are interchangeable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, Sequence

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str

    def as_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    duration_ms: int | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


class LLMHealth(BaseModel):
    ok: bool
    provider: str
    base_url: str
    model: str
    version: str | None = None
    model_available: bool = False
    available_models: list[str] = Field(default_factory=list)
    error_code: str | None = None
    message: str


class LLMProvider(Protocol):
    provider_name: str

    @property
    def model(self) -> str: ...

    def check_health(self) -> LLMHealth: ...

    def complete_json(self, messages: Sequence[ChatMessage], schema: dict[str, Any]) -> LLMResponse:
        """Return the model's reply, constrained to `schema`. Raises LLMError on transport failures."""
