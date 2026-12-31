"""The provider and model of each stage: Issue analysis (with its Evidence Check) and development.

The owner chooses them in Settings; the choice is stored in the database and applies to new runs without a restart.
Until a stage has a stored choice, it uses the `.env` values: Ollama with OLLAMA_MODEL for the analysis and
FACTORY_CODING_AGENT / FACTORY_CODING_MODEL for development. Every run records its provider and model when it is
created, and runs with those, so a change in Settings never affects a run that is already queued.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..adapters.cli_llm import CliLLMProvider
from ..adapters.ollama import OllamaProvider
from ..config import MODEL_NAME_RE, Settings
from ..db.runs import RunRecord
from ..db.stage_models import SqlStageModelStore
from ..domain.coding_agents import CLAUDE, CODING_AGENTS, COPILOT, OLLAMA, agent_for_provider
from ..domain.errors import InputError
from ..domain.stages import CLI_DEFAULT, STAGE_ANALYSIS, STAGE_DEVELOPMENT, STAGES, ModelChoice
from ..logging_setup import get_logger
from ..ports.coding_agent import CodingAgentRunner
from ..ports.llm import LLMProvider
from .development.agent import CopilotCliRunner
from .development.claude_agent import ClaudeCodeRunner, OllamaCodeRunner
from .development.env import scrubbed_environment
from .development.process import ProcessRunner

log = get_logger("stage_models")

# Claude Code's aliases always point to the latest model of each family.
CLAUDE_MODELS = (("opus", "Opus"), ("sonnet", "Sonnet"), ("haiku", "Haiku"), ("fable", "Fable"))
CACHE_TTL_S = 60.0
_QUOTED_MODEL_RE = re.compile(r'^\s+- "([^"]+)"$')


@dataclass(frozen=True)
class ModelOption:
    value: str  # "<provider>|<model>"
    label: str


@dataclass(frozen=True)
class ModelGroup:
    label: str
    options: list[ModelOption]


def parse_copilot_models(help_text: str) -> list[str]:
    """The model names that `copilot help config` lists under its `model` setting."""
    models: list[str] = []
    inside = False
    for line in help_text.splitlines():
        if line.startswith("  `"):
            if inside:
                break
            inside = line.startswith("  `model`:")
        elif inside and (match := _QUOTED_MODEL_RE.match(line)) and MODEL_NAME_RE.match(match.group(1)):
            models.append(match.group(1))
    return models


def is_ollama_cloud(model: str) -> bool:
    """Ollama's `:cloud` models run on Ollama's servers, although the local server answers."""
    return model.lower().rsplit(":", 1)[-1].endswith("cloud")


class StageModels:
    def __init__(self, settings: Settings, store: SqlStageModelStore, runner: ProcessRunner, *,
                 ollama: LLMProvider | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._store = store
        self._runner = runner
        self._injected_ollama = ollama
        self._clock = clock
        self._llms: dict[tuple[str, str | None], LLMProvider] = {}
        self._cache: dict[str, tuple[float, list[str]]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ choices

    def choice(self, stage: str) -> ModelChoice:
        return self._store.get(stage) or self._default(stage)

    def is_saved(self, stage: str) -> bool:
        return self._store.get(stage) is not None

    def _default(self, stage: str) -> ModelChoice:
        if stage == STAGE_ANALYSIS:
            return ModelChoice(OLLAMA.key, self._ollama_default().model)
        return ModelChoice(self._settings.coding_agent, self._settings.coding_model_name)

    def save(self, stage: str, value: str, custom_model: str = "") -> ModelChoice:
        """Store `<provider>|<model>`; `custom_model` replaces the model of the selected provider."""
        if stage not in STAGES:
            raise InputError("Unknown stage.")
        provider, separator, model = (value or "").partition("|")
        if not separator or provider not in CODING_AGENTS:
            raise InputError("Choose a provider and a model from the list.")
        model = (custom_model or "").strip() or model.strip()
        if model and not MODEL_NAME_RE.match(model):
            raise InputError("The model name can only have letters, digits and . _ : / -, up to 80 characters.")
        if not model and provider != COPILOT.key:
            raise InputError("Choose a model.")
        if provider == OLLAMA.key and is_ollama_cloud(model) and not self._settings.ollama_allow_remote:
            raise InputError(f"{model} runs on Ollama's servers, not on this PC. Set OLLAMA_ALLOW_REMOTE=true in .env "
                             "only if you accept that Issues and code are sent there.")
        choice = ModelChoice(provider, model or None)
        self._store.save(stage, choice)
        log.info("The %s stage now uses %s with %s", stage, provider, choice.model_text)
        return choice

    # ------------------------------------------------------------------ analysis

    def llm(self) -> LLMProvider:
        choice = self.choice(STAGE_ANALYSIS)
        return self._llm(choice.provider, choice.model)

    def llm_for_run(self, run: RunRecord) -> LLMProvider:
        key = next((agent.key for agent in (CLAUDE, COPILOT) if agent.provider == run.provider), OLLAMA.key)
        return self._llm(key, None if run.model == CLI_DEFAULT else run.model)

    def _ollama_default(self) -> LLMProvider:
        return self._injected_ollama or self._llm(OLLAMA.key, self._settings.ollama_model)

    def ollama(self) -> LLMProvider:
        """Ollama with the analysis model when Ollama is chosen, otherwise with OLLAMA_MODEL (for its own test)."""
        choice = self.choice(STAGE_ANALYSIS)
        return self._llm(OLLAMA.key, choice.model) if choice.provider == OLLAMA.key else self._ollama_default()

    def _llm(self, key: str, model: str | None) -> LLMProvider:
        injected = self._injected_ollama
        if key == OLLAMA.key and injected is not None and model in (None, injected.model):
            return injected
        with self._lock:
            if (key, model) not in self._llms:
                self._llms[key, model] = self._new_llm(key, model)
            return self._llms[key, model]

    def _new_llm(self, key: str, model: str | None) -> LLMProvider:
        settings = self._settings
        if key == OLLAMA.key:
            return OllamaProvider(base_url=settings.ollama_base_url, model=model or settings.ollama_model,
                                  timeout_s=settings.ollama_timeout_s, allow_remote=settings.ollama_allow_remote,
                                  options={"num_ctx": settings.ollama_num_ctx})
        return CliLLMProvider(self._runner, self._new_agent(key, model), model=model,
                              timeout_s=settings.analysis_timeout_s)

    # ------------------------------------------------------------------ development

    def agent(self) -> CodingAgentRunner:
        choice = self.choice(STAGE_DEVELOPMENT)
        return self._new_agent(choice.provider, choice.model)

    def agent_for_run(self, run: RunRecord) -> CodingAgentRunner:
        return self._new_agent(agent_for_provider(run.provider).key, None if run.model == CLI_DEFAULT else run.model)

    def _new_agent(self, key: str, model: str | None) -> CodingAgentRunner:
        settings = self._settings
        info = CODING_AGENTS[key]
        executable = (settings.coding_agent_executable
                      if settings.coding_agent_info.executable == info.executable else info.executable)
        if key == COPILOT.key:
            return CopilotCliRunner(self._runner, executable=executable,
                                    max_ai_credits=settings.coding_max_ai_credits, model=model)
        if key == OLLAMA.key:
            model = model or settings.ollama_model
            return OllamaCodeRunner(self._runner, executable=executable, model=model,
                                    base_url=settings.ollama_base_url, server=self._llm(OLLAMA.key, model))
        return ClaudeCodeRunner(self._runner, executable=executable, max_budget_usd=settings.coding_max_budget_usd,
                                model=model)

    # ------------------------------------------------------------------ what Settings offers

    def groups(self, stage: str) -> list[ModelGroup]:
        """The models to choose from: the ones installed in Ollama, Claude Code's aliases and the ones the installed
        Copilot CLI lists. The current choice is always included."""
        choice = self.choice(stage)
        models = {
            OLLAMA.key: [(name, name) for name in self._cached("ollama", self._ollama_models)],
            CLAUDE.key: list(CLAUDE_MODELS),
            COPILOT.key: [("", "default model"),
                          *((name, name) for name in self._cached("copilot", self._copilot_models))],
        }
        current = choice.model or ""
        if current not in {name for name, _ in models[choice.provider]}:
            models[choice.provider].append((current, current))
        env = scrubbed_environment()
        groups = []
        for agent, short, title in ((OLLAMA, "Ollama", "Ollama (this PC)"), (CLAUDE, "Claude", "Claude (Claude Code)"),
                                    (COPILOT, "Copilot", "GitHub Copilot (Copilot CLI)")):
            missing = ""
            if agent is not OLLAMA and self._runner.which(self._new_agent(agent.key, None).executable, env) is None:
                missing = ", not installed"
            elif agent is OLLAMA and not models[OLLAMA.key]:
                missing = ", no models found"
            groups.append(ModelGroup(title + missing, [ModelOption(f"{agent.key}|{name}", f"{short}: {label}")
                                                       for name, label in models[agent.key]]))
        return groups

    def _cached(self, name: str, load: Callable[[], list[str]]) -> list[str]:
        cached = self._cache.get(name)
        if cached and self._clock() - cached[0] < CACHE_TTL_S:
            return cached[1]
        try:
            models = load()
        except Exception as exc:  # the list only helps to choose; it must never break the page
            log.warning("The %s models could not be listed (%s)", name, exc.__class__.__name__)
            models = []
        self._cache[name] = (self._clock(), models)
        return models

    def _ollama_models(self) -> list[str]:
        return [name for name in self._ollama_default().check_health().available_models
                if self._settings.ollama_allow_remote or not is_ollama_cloud(name)]

    def _copilot_models(self) -> list[str]:
        agent = self._new_agent(COPILOT.key, None)
        env = agent.environment()
        if self._runner.which(agent.executable, env) is None:
            return []
        result = self._runner.run([agent.executable, "help", "config"], cwd=Path.home(), env=env, timeout_s=30)
        return parse_copilot_models(result.stdout) if result.ok else []

    def close(self) -> None:
        for llm in self._llms.values():
            close = getattr(llm, "close", None)
            if callable(close):
                close()
