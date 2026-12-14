"""SQLite-backed fuzz campaigns with atomic, non-replaying queue transitions."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from samurai_ai.domain.execution import ExternalOutcome, FailureClass
from samurai_ai.domain.fuzzing import (
    CampaignStatus,
    FuzzCampaign,
    FuzzRequest,
    RequestStatus,
    ResponseCluster,
)
from samurai_ai.storage.database import Database


class FuzzRepositoryError(ValueError):
    pass


class FuzzRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def create(self, campaign: FuzzCampaign, requests: tuple[FuzzRequest, ...]) -> None:
        if len(requests) > campaign.limits.max_requests:
            raise FuzzRepositoryError("initial fuzz queue exceeds the campaign request budget")
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO fuzz_campaigns(
                    id, operation_id, session_id, status, data, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign.id,
                    campaign.operation_id,
                    campaign.session_id,
                    campaign.status.value,
                    campaign.model_dump_json(),
                    campaign.version,
                    campaign.created_at.isoformat(),
                    campaign.updated_at.isoformat(),
                ),
            )
            for request in requests:
                self._insert(connection, campaign, request)

    def get(self, operation_id: str, campaign_id: str) -> FuzzCampaign | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM fuzz_campaigns WHERE id = ? AND operation_id = ?",
                (campaign_id, operation_id),
            ).fetchone()
        return FuzzCampaign.model_validate_json(row["data"]) if row else None

    def requests(self, operation_id: str, campaign_id: str) -> list[FuzzRequest]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT data FROM fuzz_requests
                WHERE operation_id = ? AND campaign_id = ? ORDER BY ordinal, id
                """,
                (operation_id, campaign_id),
            ).fetchall()
        return [FuzzRequest.model_validate_json(row["data"]) for row in rows]

    def claim_next(self, operation_id: str, campaign_id: str) -> FuzzRequest | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT data FROM fuzz_requests
                WHERE operation_id = ? AND campaign_id = ? AND status = 'pending'
                ORDER BY ordinal, id LIMIT 1
                """,
                (operation_id, campaign_id),
            ).fetchone()
            if row is None:
                return None
            request = FuzzRequest.model_validate_json(row["data"])
            claimed = request.model_copy(
                update={
                    "status": RequestStatus.RUNNING,
                    "version": request.version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
            cursor = connection.execute(
                """
                UPDATE fuzz_requests SET status = 'running', data = ?, version = ?,
                    updated_at = ? WHERE id = ? AND version = ? AND status = 'pending'
                """,
                (
                    claimed.model_dump_json(),
                    claimed.version,
                    claimed.updated_at.isoformat(),
                    request.id,
                    request.version,
                ),
            )
            if cursor.rowcount != 1:
                raise FuzzRepositoryError("fuzz request claim raced with another transition")
            return claimed

    def finish(
        self,
        request: FuzzRequest,
        *,
        status: RequestStatus,
        run_id: str | None = None,
        traffic_id: str | None = None,
        request_template_id: str | None = None,
        request_template_version: int | None = None,
        response_status: int | None = None,
        response_cluster: ResponseCluster | None = None,
        candidate_reason: str = "",
        latency_ms: float = 0.0,
        failure_class: FailureClass | None = None,
        external_outcome: ExternalOutcome,
    ) -> FuzzRequest:
        if request.status is not RequestStatus.RUNNING:
            raise FuzzRepositoryError("only a claimed fuzz request can finish")
        if status not in (RequestStatus.SETTLED, RequestStatus.UNKNOWN, RequestStatus.BLOCKED):
            raise FuzzRepositoryError("invalid terminal fuzz request status")
        finished = request.model_copy(
            update={
                "status": status,
                "run_id": run_id,
                "traffic_id": traffic_id,
                "request_template_id": request_template_id,
                "request_template_version": request_template_version,
                "response_status": response_status,
                "response_cluster": response_cluster,
                "candidate_reason": candidate_reason,
                "latency_ms": latency_ms,
                "failure_class": failure_class,
                "external_outcome": external_outcome,
                "version": request.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE fuzz_requests SET status = ?, data = ?, version = ?, run_id = ?,
                    updated_at = ? WHERE id = ? AND version = ? AND status = 'running'
                """,
                (
                    status.value,
                    finished.model_dump_json(),
                    finished.version,
                    run_id,
                    finished.updated_at.isoformat(),
                    request.id,
                    request.version,
                ),
            )
            if cursor.rowcount != 1:
                raise FuzzRepositoryError("fuzz request terminal transition was lost")
        return finished

    def append(self, campaign: FuzzCampaign, additions: tuple[FuzzRequest, ...]) -> None:
        if not additions:
            return
        with self.database.transaction() as connection:
            for request in additions:
                self._insert(connection, campaign, request)

    def release(self, request: FuzzRequest) -> FuzzRequest:
        """Release a claim only when the governed boundary made no external attempt."""
        if request.status is not RequestStatus.RUNNING:
            raise FuzzRepositoryError("only a claimed fuzz request can be released")
        if request.external_outcome is not ExternalOutcome.NOT_ATTEMPTED:
            raise FuzzRepositoryError("an observed or unknown request cannot return to pending")
        released = request.model_copy(
            update={
                "status": RequestStatus.PENDING,
                "version": request.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE fuzz_requests SET status = 'pending', data = ?, version = ?, updated_at = ?
                WHERE id = ? AND version = ? AND status = 'running'
                """,
                (
                    released.model_dump_json(),
                    released.version,
                    released.updated_at.isoformat(),
                    request.id,
                    request.version,
                ),
            )
            if cursor.rowcount != 1:
                raise FuzzRepositoryError("fuzz request release was lost")
        return released

    def recover_running(self, operation_id: str, campaign_id: str) -> tuple[str, ...]:
        recovered: list[str] = []
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT data FROM fuzz_requests
                WHERE operation_id = ? AND campaign_id = ? AND status = 'running'
                ORDER BY ordinal, id
                """,
                (operation_id, campaign_id),
            ).fetchall()
            for row in rows:
                request = FuzzRequest.model_validate_json(row["data"])
                unknown = request.model_copy(
                    update={
                        "status": RequestStatus.UNKNOWN,
                        "failure_class": FailureClass.TRANSPORT_UNKNOWN,
                        "external_outcome": ExternalOutcome.UNOBSERVED,
                        "version": request.version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                connection.execute(
                    """
                    UPDATE fuzz_requests SET status = 'unknown', data = ?, version = ?,
                        updated_at = ? WHERE id = ? AND version = ? AND status = 'running'
                    """,
                    (
                        unknown.model_dump_json(),
                        unknown.version,
                        unknown.updated_at.isoformat(),
                        request.id,
                        request.version,
                    ),
                )
                recovered.append(request.id)
        return tuple(recovered)

    def save_campaign(
        self,
        campaign: FuzzCampaign,
        *,
        status: CampaignStatus,
        stop_reason: str = "",
        session_id: str | None = None,
        last_attempt_at: datetime | None = None,
    ) -> FuzzCampaign:
        saved = campaign.model_copy(
            update={
                "status": status,
                "stop_reason": stop_reason,
                "session_id": session_id or campaign.session_id,
                "last_attempt_at": last_attempt_at or campaign.last_attempt_at,
                "version": campaign.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE fuzz_campaigns SET session_id = ?, status = ?, data = ?,
                    version = ?, updated_at = ? WHERE id = ? AND version = ?
                """,
                (
                    saved.session_id,
                    status.value,
                    saved.model_dump_json(),
                    saved.version,
                    saved.updated_at.isoformat(),
                    campaign.id,
                    campaign.version,
                ),
            )
            if cursor.rowcount != 1:
                raise FuzzRepositoryError("fuzz campaign state raced with another transition")
        return saved

    @staticmethod
    def _insert(
        connection: sqlite3.Connection, campaign: FuzzCampaign, request: FuzzRequest
    ) -> None:
        if request.campaign_id != campaign.id or request.operation_id != campaign.operation_id:
            raise FuzzRepositoryError("fuzz request ownership does not match its campaign")
        connection.execute(
            """
            INSERT INTO fuzz_requests(
                id, campaign_id, operation_id, ordinal, fingerprint, status, data,
                version, run_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.id,
                request.campaign_id,
                request.operation_id,
                request.ordinal,
                request.fingerprint,
                request.status.value,
                request.model_dump_json(),
                request.version,
                request.run_id,
                request.created_at.isoformat(),
                request.updated_at.isoformat(),
            ),
        )


__all__ = ["FuzzRepository", "FuzzRepositoryError"]
