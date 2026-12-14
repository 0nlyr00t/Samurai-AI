"""SQLite research queue and per-source response cache."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from samurai_ai.domain.research import (
    ResearchRequest,
    ResearchSource,
    ResearchSourceResponse,
    ResearchStatus,
)
from samurai_ai.storage.database import Database


class ResearchRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def enqueue(self, request: ResearchRequest) -> tuple[ResearchRequest, bool]:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO research_requests(
                    id, operation_id, observation_id, fingerprint, product, version,
                    confidence, asset_refs, status, reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.id,
                    request.operation_id,
                    request.observation_id,
                    request.fingerprint,
                    request.product,
                    request.version,
                    request.confidence,
                    json.dumps(request.asset_refs, ensure_ascii=False),
                    request.status.value,
                    request.reason,
                    request.created_at.isoformat(),
                    request.updated_at.isoformat(),
                ),
            )
            created = (cursor.rowcount or 0) > 0
        persisted = self.get_by_fingerprint(request.operation_id, request.fingerprint)
        if persisted is None:
            raise ValueError("research request was not persisted")
        return persisted, created

    def get(self, operation_id: str, request_id: str) -> ResearchRequest | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM research_requests WHERE operation_id = ? AND id = ?",
                (operation_id, request_id),
            ).fetchone()
        return _request(row) if row else None

    def get_by_fingerprint(self, operation_id: str, fingerprint: str) -> ResearchRequest | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM research_requests WHERE operation_id = ? AND fingerprint = ?",
                (operation_id, fingerprint),
            ).fetchone()
        return _request(row) if row else None

    def count(self, operation_id: str) -> int:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM research_requests WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return int(row["total"])

    def for_operation(self, operation_id: str) -> list[ResearchRequest]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM research_requests WHERE operation_id = ? ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return [_request(row) for row in rows]

    def set_status(
        self, operation_id: str, request_id: str, status: ResearchStatus, reason: str = ""
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE research_requests SET status = ?, reason = ?, updated_at = ? "
                "WHERE operation_id = ? AND id = ?",
                (
                    status.value,
                    reason[:500],
                    datetime.now(UTC).isoformat(),
                    operation_id,
                    request_id,
                ),
            )

    def cache_get(
        self, operation_id: str, fingerprint: str, source: ResearchSource
    ) -> ResearchSourceResponse | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT response_json FROM research_cache "
                "WHERE operation_id = ? AND fingerprint = ? AND source = ?",
                (operation_id, fingerprint, source.value),
            ).fetchone()
        if row is None:
            return None
        return ResearchSourceResponse.model_validate_json(row["response_json"])

    def cache_put(
        self,
        operation_id: str,
        fingerprint: str,
        response: ResearchSourceResponse,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO research_cache(
                    operation_id, fingerprint, source, response_json,
                    retrieved_at, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(operation_id, fingerprint, source) DO UPDATE SET
                    response_json = excluded.response_json,
                    retrieved_at = excluded.retrieved_at,
                    content_hash = excluded.content_hash
                """,
                (
                    operation_id,
                    fingerprint,
                    response.source.value,
                    response.model_dump_json(),
                    response.retrieved_at.isoformat(),
                    response.content_hash,
                ),
            )


def _request(row: sqlite3.Row) -> ResearchRequest:
    return ResearchRequest(
        id=row["id"],
        operation_id=row["operation_id"],
        observation_id=row["observation_id"],
        fingerprint=row["fingerprint"],
        product=row["product"],
        version=row["version"],
        confidence=row["confidence"],
        asset_refs=tuple(json.loads(row["asset_refs"])),
        status=ResearchStatus(row["status"]),
        reason=row["reason"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


__all__ = ["ResearchRepository"]
