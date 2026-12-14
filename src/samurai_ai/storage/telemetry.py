"""Immutable telemetry plans, sanitized imports and detection outcomes."""

from __future__ import annotations

from samurai_ai.domain.telemetry import (
    DetectionOutcome,
    TelemetryImport,
    TelemetryQueryPlan,
    TelemetrySourceAlias,
)
from samurai_ai.storage.database import Database


class TelemetryRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add_plan(self, plan: TelemetryQueryPlan) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO telemetry_plans(" 
                "id, operation_id, step_id, attack_run_id, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                (
                    plan.id,
                    plan.operation_id,
                    plan.step_id,
                    plan.attack_run_id,
                    plan.model_dump_json(),
                    plan.created_at.isoformat(),
                ),
            )

    def get_plan(self, operation_id: str, plan_id: str) -> TelemetryQueryPlan | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM telemetry_plans WHERE operation_id = ? AND id = ?",
                (operation_id, plan_id),
            ).fetchone()
        return TelemetryQueryPlan.model_validate_json(row["data"]) if row else None

    def plans(self, operation_id: str) -> tuple[TelemetryQueryPlan, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM telemetry_plans WHERE operation_id = ? "
                "ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return tuple(TelemetryQueryPlan.model_validate_json(row["data"]) for row in rows)

    def add_alias(self, alias: TelemetrySourceAlias) -> bool:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO telemetry_source_aliases("
                "id, operation_id, plan_id, import_id, source_artifact_id, "
                "source_sha256, event_set_sha256, parser_version, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    alias.id,
                    alias.operation_id,
                    alias.plan_id,
                    alias.import_id,
                    alias.source_artifact_id,
                    alias.source_sha256,
                    alias.event_set_sha256,
                    alias.parser_version,
                    alias.model_dump_json(),
                    alias.created_at.isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def aliases(
        self, operation_id: str, import_id: str | None = None
    ) -> tuple[TelemetrySourceAlias, ...]:
        query = "SELECT data FROM telemetry_source_aliases WHERE operation_id = ?"
        parameters: tuple[object, ...] = (operation_id,)
        if import_id is not None:
            query += " AND import_id = ?"
            parameters = (*parameters, import_id)
        query += " ORDER BY created_at, id"
        with self.database.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(
            TelemetrySourceAlias.model_validate_json(row["data"]) for row in rows
        )

    def record(self, imported: TelemetryImport, outcome: DetectionOutcome) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO telemetry_imports(" 
                "id, operation_id, plan_id, source_artifact_id, source_sha256, "
                "event_set_sha256, parser_version, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    imported.id,
                    imported.operation_id,
                    imported.plan_id,
                    imported.source_artifact_id,
                    imported.source_sha256,
                    imported.event_set_sha256,
                    imported.parser_version,
                    imported.model_dump_json(),
                    imported.created_at.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO telemetry_outcomes(" 
                "id, operation_id, plan_id, import_id, step_id, attack_run_id, "
                "verdict, result_artifact_id, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    outcome.id,
                    outcome.operation_id,
                    outcome.plan_id,
                    outcome.import_id,
                    outcome.step_id,
                    outcome.attack_run_id,
                    outcome.verdict.value,
                    outcome.result_artifact_id,
                    outcome.model_dump_json(),
                    outcome.created_at.isoformat(),
                ),
            )

    def imports(self, operation_id: str) -> tuple[TelemetryImport, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM telemetry_imports WHERE operation_id = ? "
                "ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return tuple(TelemetryImport.model_validate_json(row["data"]) for row in rows)

    def get_import(self, operation_id: str, import_id: str) -> TelemetryImport | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM telemetry_imports WHERE operation_id = ? AND id = ?",
                (operation_id, import_id),
            ).fetchone()
        return TelemetryImport.model_validate_json(row["data"]) if row else None

    def get_outcome(self, operation_id: str, outcome_id: str) -> DetectionOutcome | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM telemetry_outcomes WHERE operation_id = ? AND id = ?",
                (operation_id, outcome_id),
            ).fetchone()
        return DetectionOutcome.model_validate_json(row["data"]) if row else None

    def outcome_for_import(
        self, operation_id: str, plan_id: str, import_id: str
    ) -> DetectionOutcome | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM telemetry_outcomes "
                "WHERE operation_id = ? AND plan_id = ? AND import_id = ?",
                (operation_id, plan_id, import_id),
            ).fetchone()
        return DetectionOutcome.model_validate_json(row["data"]) if row else None

    def outcomes(self, operation_id: str) -> tuple[DetectionOutcome, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM telemetry_outcomes WHERE operation_id = ? "
                "ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return tuple(DetectionOutcome.model_validate_json(row["data"]) for row in rows)

    def outcomes_for_step(
        self, operation_id: str, step_id: str
    ) -> tuple[DetectionOutcome, ...]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM telemetry_outcomes "
                "WHERE operation_id = ? AND step_id = ? ORDER BY created_at, id",
                (operation_id, step_id),
            ).fetchall()
        return tuple(DetectionOutcome.model_validate_json(row["data"]) for row in rows)


__all__ = ["TelemetryRepository"]
