"""The stages of the workflow that use an AI model, and the model chosen for each one."""

from __future__ import annotations

from dataclasses import dataclass

STAGE_ANALYSIS = "analysis"
STAGE_DEVELOPMENT = "development"
STAGES = {STAGE_ANALYSIS: "Issue analysis", STAGE_DEVELOPMENT: "Development"}
CLI_DEFAULT = "CLI default"  # stored as the model of a run that lets the CLI choose


@dataclass(frozen=True)
class ModelChoice:
    provider: str  # a key of CODING_AGENTS: ollama, claude or copilot
    model: str | None  # None: the CLI's own default (Copilot only)

    @property
    def value(self) -> str:
        return f"{self.provider}|{self.model or ''}"

    @property
    def model_text(self) -> str:
        return self.model or CLI_DEFAULT
