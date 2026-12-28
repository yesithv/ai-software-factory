"""Execution (run) states and their allowed transitions.

Run state describes the *execution*; it is independent from a proposal's analysis status
(current / superseded) and from its approval state (derived from the verified decision log).
Analyses and Evidence Checks use queued -> running -> end; development runs use
queued -> preparing_workspace -> agent_running -> checks_running (-> agent_running on a retry) -> end.
"""

from __future__ import annotations

from enum import StrEnum


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    # Development runs (Slice 8) move through these instead of RUNNING.
    PREPARING_WORKSPACE = "preparing_workspace"
    AGENT_RUNNING = "agent_running"
    CHECKS_RUNNING = "checks_running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


IN_PROGRESS_STATES = frozenset({RunState.RUNNING, RunState.PREPARING_WORKSPACE, RunState.AGENT_RUNNING,
                                RunState.CHECKS_RUNNING})
ACTIVE_STATES = frozenset({RunState.QUEUED}) | IN_PROGRESS_STATES
TERMINAL_STATES = frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.INTERRUPTED})
_ENDINGS = frozenset({RunState.FAILED, RunState.INTERRUPTED})

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.PREPARING_WORKSPACE}) | _ENDINGS,
    RunState.RUNNING: frozenset({RunState.SUCCEEDED}) | _ENDINGS,
    RunState.PREPARING_WORKSPACE: frozenset({RunState.AGENT_RUNNING}) | _ENDINGS,
    RunState.AGENT_RUNNING: frozenset({RunState.CHECKS_RUNNING}) | _ENDINGS,
    # After failed checks a new agent session may start (retry), otherwise the run ends.
    RunState.CHECKS_RUNNING: frozenset({RunState.AGENT_RUNNING, RunState.SUCCEEDED}) | _ENDINGS,
    RunState.SUCCEEDED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.INTERRUPTED: frozenset(),
}

STATE_LABELS = {
    RunState.QUEUED: "Queued",
    RunState.RUNNING: "Running",
    RunState.PREPARING_WORKSPACE: "Preparing workspace",
    RunState.AGENT_RUNNING: "Agent running",
    RunState.CHECKS_RUNNING: "Checks running",
    RunState.SUCCEEDED: "Succeeded",
    RunState.FAILED: "Failed",
    RunState.INTERRUPTED: "Interrupted",
}

# Run kinds: a full analysis (which includes an Evidence Check), an Evidence Check re-run on its own, and the
# development of an approved proposal by the coding agent (Slice 8).
KIND_ANALYSIS = "issue_analysis"
KIND_EVIDENCE = "evidence_check"
KIND_DEVELOPMENT = "development"
# Slice 9: pushing a development run's change as a branch and opening one pull request with the GitHub App.
KIND_PULL_REQUEST = "pull_request"
# Slice 10: opening one pull request from the development branch to the stable branch (not tied to one Issue; its
# runs use Issue number 0).
KIND_PROMOTION = "promotion"
KIND_LABELS = {KIND_ANALYSIS: "Issue analysis", KIND_EVIDENCE: "Evidence check", KIND_DEVELOPMENT: "Development",
               KIND_PULL_REQUEST: "Pull request", KIND_PROMOTION: "Promotion"}


class InvalidTransition(RuntimeError):
    pass


def ensure_transition(current: RunState | str, target: RunState | str) -> RunState:
    current, target = RunState(current), RunState(target)
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(f"A run cannot move from {current.value} to {target.value}.")
    return target
