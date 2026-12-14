"""Append-only observation persistence."""

from __future__ import annotations

import json
import sqlite3

from samurai_ai.domain.observations import Observation
from samurai_ai.storage.database import Database


class ObservationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add(self, observation: Observation) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO observations(
                    id, operation_id, task_id, intent_id, run_id, tool_id,
                    tool_version, asset_refs, kind, value, confidence,
                    raw_artifact_id, artifact_ids, fingerprint, duplicate_of,
                    created_at, parser_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    observation.id,
                    observation.operation_id,
                    observation.task_id,
                    observation.intent_id,
                    observation.run_id,
                    observation.tool_id,
                    observation.tool_version,
                    json.dumps(observation.asset_refs, ensure_ascii=False),
                    observation.kind.value,
                    observation.value,
                    observation.confidence,
                    observation.raw_artifact_id,
                    json.dumps(observation.artifact_ids, ensure_ascii=False),
                    observation.fingerprint,
                    observation.duplicate_of,
                    observation.created_at.isoformat(),
                    observation.parser_version,
                ),
            )

    def get(self, observation_id: str, *, operation_id: str) -> Observation | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM observations WHERE id = ? AND operation_id = ?",
                (observation_id, operation_id),
            ).fetchone()
        return _observation(row) if row else None

    def for_operation(self, operation_id: str) -> list[Observation]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM observations WHERE operation_id = ? "
                "ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return [_observation(row) for row in rows]

    def for_run(self, operation_id: str, run_id: str) -> list[Observation]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM observations WHERE operation_id = ? AND run_id = ? "
                "ORDER BY created_at, id",
                (operation_id, run_id),
            ).fetchall()
        return [_observation(row) for row in rows]

    def fingerprint_matches(
        self, operation_id: str, fingerprint: str
    ) -> list[Observation]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM observations WHERE operation_id = ? AND fingerprint = ? "
                "ORDER BY created_at, id",
                (operation_id, fingerprint),
            ).fetchall()
        return [_observation(row) for row in rows]


def _observation(row: sqlite3.Row) -> Observation:
    return Observation(
        id=row["id"],
        operation_id=row["operation_id"],
        task_id=row["task_id"],
        intent_id=row["intent_id"],
        run_id=row["run_id"],
        tool_id=row["tool_id"],
        tool_version=row["tool_version"],
        asset_refs=tuple(json.loads(row["asset_refs"])),
        kind=row["kind"],
        value=row["value"],
        confidence=row["confidence"],
        raw_artifact_id=row["raw_artifact_id"],
        artifact_ids=tuple(json.loads(row["artifact_ids"])),
        fingerprint=row["fingerprint"],
        duplicate_of=row["duplicate_of"],
        created_at=row["created_at"],
        parser_version=row["parser_version"],
    )


__all__ = ["ObservationRepository"]
