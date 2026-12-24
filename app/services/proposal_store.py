"""Proposal storage interface.

Slice 2 keeps proposals in memory; the SQLite implementation (Slice 3) offers the same methods.
"""

from __future__ import annotations

import threading
from typing import Protocol

from ..schemas.analysis import AnalysisProposal


class ProposalStore(Protocol):
    def save(self, project_slug: str, proposal: AnalysisProposal, *, raw_output: str | None = None) -> None: ...

    def latest(self, project_slug: str, issue_number: int) -> AnalysisProposal | None: ...

    def history(self, project_slug: str, issue_number: int) -> list[AnalysisProposal]: ...

    def latest_by_issue(self, project_slug: str) -> dict[int, AnalysisProposal]: ...


class InMemoryProposalStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[tuple[str, int], list[AnalysisProposal]] = {}

    def save(self, project_slug: str, proposal: AnalysisProposal, *, raw_output: str | None = None) -> None:
        with self._lock:
            self._items.setdefault((project_slug, proposal.issue_number), []).append(proposal)

    def latest(self, project_slug: str, issue_number: int) -> AnalysisProposal | None:
        with self._lock:
            items = self._items.get((project_slug, issue_number))
            return items[-1] if items else None

    def history(self, project_slug: str, issue_number: int) -> list[AnalysisProposal]:
        with self._lock:
            return list(reversed(self._items.get((project_slug, issue_number), [])))

    def latest_by_issue(self, project_slug: str) -> dict[int, AnalysisProposal]:
        with self._lock:
            return {number: items[-1] for (slug, number), items in self._items.items() if slug == project_slug and items}
