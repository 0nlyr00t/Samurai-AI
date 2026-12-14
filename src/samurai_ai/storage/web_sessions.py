"""Persist WebSession inspection metadata, never live authority or secrets."""

from __future__ import annotations

from datetime import UTC, datetime

from samurai_ai.domain.web import WebSessionRecord, WebSessionStatus
from samurai_ai.storage.database import Database


class WebSessionRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add(self, record: WebSessionRecord) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO web_sessions(
                    id, operation_id, name, status, data, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.operation_id,
                    record.name,
                    record.status.value,
                    record.model_dump_json(),
                    record.created_at.isoformat(),
                    record.updated_at.isoformat(),
                ),
            )

    def save_status(self, record: WebSessionRecord, status: WebSessionStatus) -> WebSessionRecord:
        updated = record.model_copy(
            update={"status": status, "updated_at": datetime.now(UTC)}
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE web_sessions SET status = ?, data = ?, updated_at = ? WHERE id = ?",
                (
                    status.value,
                    updated.model_dump_json(),
                    updated.updated_at.isoformat(),
                    record.id,
                ),
            )
        return updated

    def get(self, operation_id: str, session_id: str) -> WebSessionRecord | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM web_sessions WHERE operation_id = ? AND id = ?",
                (operation_id, session_id),
            ).fetchone()
        return WebSessionRecord.model_validate_json(row["data"]) if row else None

    def list(self, operation_id: str) -> list[WebSessionRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM web_sessions WHERE operation_id = ? ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return [WebSessionRecord.model_validate_json(row["data"]) for row in rows]

    def expire_open(self, operation_id: str) -> int:
        count = 0
        for record in self.list(operation_id):
            if record.status is WebSessionStatus.OPEN:
                self.save_status(record, WebSessionStatus.EXPIRED)
                count += 1
        return count


__all__ = ["WebSessionRepository"]
