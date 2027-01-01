"""The coding agents the Factory can use, and how the UI names them.

The owner chooses one per stage in Settings (see `services/stage_models.py`); `runs.provider` keeps the one that each
run used.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CodingAgentInfo:
    key: str  # value of FACTORY_CODING_AGENT, and of the choice stored per stage
    provider: str  # stored in runs.provider
    label: str
    tool_name: str  # name in the readiness checks
    executable: str
    sign_in: str  # how the owner signs in, once, in a terminal
    cost_note: str
    default_model: str | None = None  # None: the CLI's own default


COPILOT = CodingAgentInfo(
    key="copilot", provider="copilot-cli", label="GitHub Copilot CLI", tool_name="Copilot CLI", executable="copilot",
    sign_in="run copilot in a terminal and sign in with /login",
    cost_note="Costs AI credits from your Copilot plan",
)
CLAUDE = CodingAgentInfo(
    key="claude", provider="claude-code", label="Claude Code", tool_name="Claude Code", executable="claude",
    sign_in="run claude in a terminal and sign in with /login",
    cost_note="Counts against your Claude plan's usage limits; amounts are Claude Code's estimates at API prices, "
              "not a bill",
    default_model="opus",
)
# Development with a local model: Claude Code talks to Ollama's Anthropic-compatible API instead of Anthropic.
OLLAMA = CodingAgentInfo(
    key="ollama", provider="claude-code-ollama", label="Claude Code with Ollama", tool_name="Claude Code",
    executable="claude", sign_in="start Ollama",
    cost_note="Runs on this PC with Ollama and costs nothing. It needs a model that can use tools and a context window "
              "of at least 64k tokens; small models rarely finish a change",
)
CODING_AGENTS = {agent.key: agent for agent in (COPILOT, CLAUDE, OLLAMA)}
ANALYSIS_LABELS = {COPILOT.provider: COPILOT.label, CLAUDE.provider: CLAUDE.label}


def analysis_label(provider: str | None) -> str:
    """The name of an analysis provider."""
    return ANALYSIS_LABELS.get(provider or "", "Ollama")


def agent_for_provider(provider: str | None) -> CodingAgentInfo:
    """The agent of a stored run (older runs all used the Copilot CLI)."""
    return next((agent for agent in CODING_AGENTS.values() if agent.provider == provider), COPILOT)


def cost_text(ai_credits: float | None, estimated_cost_usd: float | None) -> str | None:
    """What a run or an Issue cost, for the UI and pull requests. The two units are never converted or added."""
    parts = []
    if ai_credits is not None:
        parts.append(f"{round(ai_credits, 2)} AI credits")
    if estimated_cost_usd is not None:
        parts.append(f"${estimated_cost_usd:.2f} (estimated)")
    return " + ".join(parts) or None
