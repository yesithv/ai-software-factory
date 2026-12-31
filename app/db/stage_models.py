"""Storage of the provider and model chosen for each stage in Settings."""

from __future__ import annotations

from ..domain.stages import ModelChoice
from .database import Database
from .models import StageModelRow


class SqlStageModelStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, stage: str) -> ModelChoice | None:
        with self._db.session() as session:
            row = session.get(StageModelRow, stage)
            return ModelChoice(row.provider, row.model) if row else None

    def save(self, stage: str, choice: ModelChoice) -> None:
        with self._db.session() as session:
            row = session.get(StageModelRow, stage)
            if row is None:
                session.add(StageModelRow(stage=stage, provider=choice.provider, model=choice.model))
            else:
                row.provider, row.model = choice.provider, choice.model
