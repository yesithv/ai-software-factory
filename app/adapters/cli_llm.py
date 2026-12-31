"""Issue analysis with Claude Code or the GitHub Copilot CLI, using the owner's own sign-in.

One call is one non-interactive session without any tool, in an empty temporary folder: it can only answer. The
prompt (with the JSON schema) goes through stdin. Unlike Ollama, these CLIs are not forced to follow the schema, so
the answer is validated by the caller, which asks for a correction when it is invalid.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Sequence

from ..domain.coding_agents import CLAUDE
from ..domain.errors import LLMError
from ..logging_setup import get_logger
from ..ports.coding_agent import CodingAgentRunner
from ..ports.llm import ChatMessage, LLMHealth, LLMResponse
from ..services.development.process import ProcessResult, ProcessRunner

log = get_logger("cli_llm")

MAX_BUDGET_USD = 1  # per answer; Claude Code's own estimate
MIN_AI_CREDITS = 30  # the lowest cap the Copilot CLI accepts
CONTEXT_TOKENS = 64_000
CLAUDE_FLAGS = ("-p", "--restricted", "--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--no-chrome",
                "--output-format", "json", "--permission-mode", "dontAsk", "--tools", "", "--disallowedTools", "mcp__*",
                "--max-budget-usd", str(MAX_BUDGET_USD))
COPILOT_FLAGS = ("--deny-tool", "shell", "--deny-tool", "write", "--deny-tool", "read", "--deny-tool", "url",
                 "--no-ask-user", "--disable-builtin-mcps", "--no-custom-instructions", "--no-auto-update",
                 "--disallow-temp-dir", "--max-ai-credits", str(MIN_AI_CREDITS), "--silent", "--no-color")


def build_prompt(messages: Sequence[ChatMessage], schema: dict[str, Any]) -> str:
    """The conversation as one text. The system message goes first; earlier answers are quoted for a correction."""
    parts = []
    for message in messages:
        if message.role == "assistant":
            parts.append(f"Your previous answer was:\n\n{message.content}")
        else:
            parts.append(message.content)
    parts.append("Answer with one JSON object that follows this JSON schema, and nothing else: no explanation and no "
                 f"Markdown fence.\n\n{json.dumps(schema, ensure_ascii=False)}")
    return "\n\n".join(parts) + "\n"


def extract_json(text: str) -> str:
    """The JSON object in an answer, without a Markdown fence or text around it. Unchanged when there is none."""
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if 0 <= start < end else text.strip()


class CliLLMProvider:
    context_tokens = CONTEXT_TOKENS

    def __init__(self, runner: ProcessRunner, agent: CodingAgentRunner, *, model: str | None,
                 timeout_s: float) -> None:
        self._runner = runner
        self._agent = agent
        self._model = model
        self._timeout_s = timeout_s
        self.provider_name = agent.info.provider

    @property
    def model(self) -> str:
        return self._model or "CLI default"

    def check_health(self) -> LLMHealth:
        info = self._agent.info
        base = {"provider": self.provider_name, "base_url": "", "model": self.model}
        if self._runner.which(self._agent.executable, self._agent.environment()) is None:
            return LLMHealth(ok=False, error_code="LLM_UNAVAILABLE", **base,
                             message=f"{self._agent.executable} was not found on PATH. Install {info.label}, then "
                                     f"{info.sign_in}.")
        version = self._agent.version(Path.home())
        problem = self._agent.problem(Path.home(), version) if version else f"{info.executable} --version failed."
        if problem:
            return LLMHealth(ok=False, version=version, error_code="LLM_UNAVAILABLE",
                             message=f"{info.label}: {problem}", **base)
        signed_in = " and signed in" if info is CLAUDE else ""
        return LLMHealth(ok=True, version=version, **base,
                         message=f"{info.label} {version} is installed{signed_in}. Model: {self.model}.")

    def complete_json(self, messages: Sequence[ChatMessage], schema: dict[str, Any]) -> LLMResponse:
        claude = self._agent.info is CLAUDE
        args = [self._agent.executable, *(CLAUDE_FLAGS if claude else COPILOT_FLAGS)]
        if self._model:
            args += ["--model", self._model]
        with tempfile.TemporaryDirectory(prefix="factory-analysis-", ignore_cleanup_errors=True) as folder:
            process = self._runner.run(args, cwd=Path(folder), env=self._agent.environment(),
                                       timeout_s=self._timeout_s, stdin_text=build_prompt(messages, schema))
        label = self._agent.info.label
        if process.error:
            raise LLMError(f"{label} could not be started: {process.error}", code="LLM_UNAVAILABLE")
        if process.timed_out:
            raise LLMError(f"{label} did not answer within {self._timeout_s:g} seconds.", code="LLM_TIMEOUT")
        answer, model = self._claude_answer(process) if claude else self._copilot_answer(process)
        log.info("%s completed in %d ms", label, process.duration_ms,
                 extra={"provider": self.provider_name, "model": model, "duration_ms": process.duration_ms})
        return LLMResponse(content=extract_json(answer), model=model, duration_ms=process.duration_ms,
                           finish_reason="stop")

    def _failed(self, reason: str) -> LLMError:
        reason = " ".join(reason.split())[:300] or "no answer"
        return LLMError(f"{self._agent.info.label} reported an error: {reason}", code="LLM_UNAVAILABLE")

    def _claude_answer(self, process: ProcessResult) -> tuple[str, str]:
        try:
            data = json.loads(process.stdout)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise self._failed(process.stderr or f"exit code {process.exit_code}")
        answer = data.get("result")
        if data.get("is_error") or process.exit_code != 0 or not isinstance(answer, str) or not answer.strip():
            raise self._failed(str(answer or data.get("subtype") or process.stderr))
        return answer, self.model

    def _copilot_answer(self, process: ProcessResult) -> tuple[str, str]:
        if process.exit_code != 0 or not process.stdout.strip():
            raise self._failed(process.stderr or process.stdout or f"exit code {process.exit_code}")
        return process.stdout, self.model
