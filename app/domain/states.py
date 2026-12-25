"""Execution (run) states and their allowed transitions.

Run state describes the *execution*; it is independent from a proposal's analysis status
(current / superseded) and from its approval status (always pending in v0.1).
"""

from __future__ import annotations

from enum import StrEnum


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


ACTIVE_STATES = frozenset({RunState.QUEUED, RunState.RUNNING})
TERMINAL_STATES = frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.INTERRUPTED})

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.FAILED, RunState.INTERRUPTED}),
    RunState.RUNNING: frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.INTERRUPTED}),
    RunState.SUCCEEDED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.INTERRUPTED: frozenset(),
}

STATE_LABELS = {
    RunState.QUEUED: "Queued",
    RunState.RUNNING: "Running",
    RunState.SUCCEEDED: "Succeeded",
    RunState.FAILED: "Failed",
    RunState.INTERRUPTED: "Interrupted",
}

# Run kinds: a full analysis (which includes an Evidence Check) or an Evidence Check re-run on its own.
KIND_ANALYSIS = "issue_analysis"
KIND_EVIDENCE = "evidence_check"
KIND_LABELS = {KIND_ANALYSIS: "Issue analysis", KIND_EVIDENCE: "Evidence check"}


class InvalidTransition(RuntimeError):
    pass


def ensure_transition(current: RunState | str, target: RunState | str) -> RunState:
    current, target = RunState(current), RunState(target)
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(f"A run cannot move from {current.value} to {target.value}.")
    return target
