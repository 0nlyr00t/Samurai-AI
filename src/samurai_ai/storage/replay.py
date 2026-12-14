"""Immutable redacted replay provenance; records never restore execution authority."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from samurai_ai.domain.web import RequestTemplateRecord
from samurai_ai.storage.database import Database


class ReplayRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add_template(self, record: RequestTemplateRecord) -> None:
        payload = record.model_dump_json()
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT data FROM report_request_templates "
                "WHERE operation_id = ? AND source_run_id = ? AND template_id = ? AND version = ?",
                (
                    record.operation_id,
                    record.source_run_id,
                    record.template.id,
                    record.template.version,
                ),
            ).fetchone()
            if existing is not None:
                if existing["data"] != payload:
                    raise ValueError("immutable request template identity has different content")
                return
            connection.execute(
                "INSERT INTO report_request_templates("
                "operation_id, session_id, source_run_id, template_id, version, sha256, data, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.operation_id,
                    record.session_id,
                    record.source_run_id,
                    record.template.id,
                    record.template.version,
                    record.sha256,
                    payload,
                    record.created_at.isoformat(),
                ),
            )

    def template_for_run(
        self, operation_id: str, run_id: str
    ) -> RequestTemplateRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM report_request_templates "
                "WHERE operation_id = ? AND source_run_id = ? ORDER BY created_at DESC LIMIT 1",
                (operation_id, run_id),
            ).fetchone()
        return RequestTemplateRecord.model_validate_json(row["data"]) if row else None

    def templates(self, operation_id: str) -> list[RequestTemplateRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM report_request_templates WHERE operation_id = ? "
                "ORDER BY created_at, source_run_id, template_id, version",
                (operation_id,),
            ).fetchall()
        return [RequestTemplateRecord.model_validate_json(row["data"]) for row in rows]

    def add_plan(
        self, operation_id: str, plan_fingerprint: str, verification_id: str,
        redacted_plan: dict[str, Any],
    ) -> None:
        payload = json.dumps(
            redacted_plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        now = datetime.now(UTC).isoformat()
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT data FROM report_verification_plans "
                "WHERE operation_id = ? AND plan_fingerprint = ?",
                (operation_id, plan_fingerprint),
            ).fetchone()
            if existing is not None:
                return
            connection.execute(
                "INSERT INTO report_verification_plans("
                "operation_id, plan_fingerprint, verification_id, data, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (operation_id, plan_fingerprint, verification_id, payload, now),
            )

    def plan(self, operation_id: str, fingerprint: str) -> dict[str, Any] | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM report_verification_plans "
                "WHERE operation_id = ? AND plan_fingerprint = ?",
                (operation_id, fingerprint),
            ).fetchone()
        return dict(json.loads(row["data"])) if row else None


__all__ = ["ReplayRepository"]
