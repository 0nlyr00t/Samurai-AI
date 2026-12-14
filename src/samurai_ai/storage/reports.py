from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.reports import (
    BountyReport,
    ReportDocument,
    ReportExportRecord,
    ReportSignoff,
)
from samurai_ai.storage.database import Database


class ReportRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    @property
    def report_root(self) -> Path:
        return self.database.path.parent / "reports"

    def add_report(self, report: BountyReport, event: OperationEvent) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO reports(
                    id, operation_id, format, sha256, size_bytes, path, data, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.id,
                    report.operation_id,
                    report.format.value,
                    report.sha256,
                    report.size_bytes,
                    report.path,
                    report.model_dump_json(),
                    report.created_at.isoformat(),
                ),
            )
            self._append_event(connection, event)

    def get_report(self, report_id: str) -> BountyReport | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM reports WHERE id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            return None
        return BountyReport.model_validate_json(row["data"])

    def list_reports(self, operation_id: str) -> list[BountyReport]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM reports WHERE operation_id = ? ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return [BountyReport.model_validate_json(row["data"]) for row in rows]

    def add_document(self, document: ReportDocument, event: OperationEvent) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO report_documents("
                "id, operation_id, sha256, evidence_fingerprint, scope_fingerprint, "
                "redaction_fingerprint, data, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document.id,
                    document.operation_id,
                    document.sha256,
                    document.evidence_fingerprint,
                    document.scope_fingerprint,
                    document.redaction_fingerprint,
                    document.model_dump_json(),
                    document.created_at.isoformat(),
                ),
            )
            self._append_event(connection, event)

    def get_document(self, operation_id: str, document_id: str) -> ReportDocument | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM report_documents WHERE operation_id = ? AND id = ?",
                (operation_id, document_id),
            ).fetchone()
        return ReportDocument.model_validate_json(row["data"]) if row else None

    def add_signoff(self, signoff: ReportSignoff, event: OperationEvent) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO report_signoffs("
                "id, operation_id, document_id, document_sha256, evidence_fingerprint, "
                "scope_fingerprint, redaction_fingerprint, actor, data, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    signoff.id,
                    signoff.operation_id,
                    signoff.document_id,
                    signoff.document_sha256,
                    signoff.evidence_fingerprint,
                    signoff.scope_fingerprint,
                    signoff.redaction_fingerprint,
                    signoff.actor,
                    signoff.model_dump_json(),
                    signoff.created_at.isoformat(),
                ),
            )
            self._append_event(connection, event)

    def signoffs(self, operation_id: str, document_id: str) -> list[ReportSignoff]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM report_signoffs WHERE operation_id = ? AND document_id = ? "
                "ORDER BY created_at, id",
                (operation_id, document_id),
            ).fetchall()
        return [ReportSignoff.model_validate_json(row["data"]) for row in rows]

    def add_export(self, record: ReportExportRecord, event: OperationEvent) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO report_exports("
                "id, operation_id, document_id, manifest_sha256, actor, data, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    record.operation_id,
                    record.document_id,
                    record.manifest_sha256,
                    record.actor,
                    record.model_dump_json(),
                    record.created_at.isoformat(),
                ),
            )
            if (cursor.rowcount or 0) > 0:
                self._append_event(connection, event)

    def exports(self, operation_id: str, document_id: str) -> list[ReportExportRecord]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM report_exports WHERE operation_id = ? AND document_id = ? "
                "ORDER BY created_at, id",
                (operation_id, document_id),
            ).fetchall()
        return [ReportExportRecord.model_validate_json(row["data"]) for row in rows]

    @staticmethod
    def _append_event(connection: sqlite3.Connection, event: OperationEvent) -> None:
        connection.execute(
            """
            INSERT INTO operation_events(operation_id, event_type, payload, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                event.operation_id,
                event.event_type,
                json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")),
                event.created_at.isoformat(),
            ),
        )
