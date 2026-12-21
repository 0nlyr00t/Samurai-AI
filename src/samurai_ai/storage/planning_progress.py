"""Durable optimistic planning progress and per-operation round fencing."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from samurai_ai.domain.exploration import (
    PlanningProgress,
    PlanningState,
    new_round_id,
)
from samurai_ai.storage.database import Database


class PlanningConflictError(RuntimeError):
    pass


class PlanningProgressRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def require_current_round(
        self,
        operation_id: str,
        *,
        writer_epoch: int,
        round_id: str,
        round_token: str,
        now: datetime | None = None,
    ) -> PlanningProgress:
        moment = _utc(now or datetime.now(UTC))
        with self.database.transaction() as connection:
            self._require_writer(connection, operation_id, writer_epoch)
            row = connection.execute(
                "SELECT data FROM planning_progress WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise PlanningConflictError("planning round does not exist")
            progress = PlanningProgress.model_validate_json(row["data"])
            if (
                progress.writer_epoch != writer_epoch
                or progress.round_id != round_id
                or progress.round_token != round_token
                or progress.round_lease_expires_at is None
                or progress.round_lease_expires_at <= moment
            ):
                raise PlanningConflictError("planning round is stale or expired")
            return progress

    def get(self, operation_id: str) -> PlanningProgress | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM planning_progress WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return PlanningProgress.model_validate_json(row["data"]) if row else None

    def get_or_create(
        self,
        operation_id: str,
        *,
        writer_epoch: int,
        now: datetime | None = None,
    ) -> PlanningProgress:
        moment = _utc(now or datetime.now(UTC))
        with self.database.transaction() as connection:
            self._require_writer(connection, operation_id, writer_epoch)
            row = connection.execute(
                "SELECT data FROM planning_progress WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is not None:
                progress = PlanningProgress.model_validate_json(row["data"])
                if progress.writer_epoch != writer_epoch:
                    raise PlanningConflictError("planning progress belongs to another writer")
                return progress
            progress = PlanningProgress(
                operation_id=operation_id,
                writer_epoch=writer_epoch,
                created_at=moment,
                updated_at=moment,
            )
            connection.execute(
                """
                INSERT INTO planning_progress(
                    operation_id, state, fingerprint, next_wake_at, writer_epoch,
                    round_number, round_id, round_owner, round_token,
                    round_lease_expires_at, data, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._parameters(progress),
            )
            return progress

    def compare_and_swap(
        self,
        progress: PlanningProgress,
        *,
        expected_version: int,
        writer_epoch: int,
        round_token: str | None = None,
        now: datetime | None = None,
    ) -> PlanningProgress:
        if progress.version != expected_version + 1:
            raise PlanningConflictError("a CAS update must increment version exactly once")
        if progress.writer_epoch != writer_epoch:
            raise PlanningConflictError("planning progress writer epoch mismatch")
        moment = _utc(now or datetime.now(UTC))
        with self.database.transaction() as connection:
            self._require_writer(connection, progress.operation_id, writer_epoch)
            stored_row = connection.execute(
                "SELECT data FROM planning_progress WHERE operation_id = ?",
                (progress.operation_id,),
            ).fetchone()
            if stored_row is None:
                raise PlanningConflictError("planning progress does not exist")
            stored = PlanningProgress.model_validate_json(stored_row["data"])
            if (stored.round_token or stored.round_lease_expires_at) and round_token is None:
                raise PlanningConflictError("an active planning round requires its lease token")
            sql = """
                UPDATE planning_progress
                SET state = ?, fingerprint = ?, next_wake_at = ?, writer_epoch = ?,
                    round_number = ?, round_id = ?, round_owner = ?, round_token = ?,
                    round_lease_expires_at = ?, data = ?, version = ?,
                    created_at = ?, updated_at = ?
                WHERE operation_id = ? AND version = ? AND writer_epoch = ?
            """
            parameters = [
                *self._parameters(progress)[1:],
                progress.operation_id,
                expected_version,
                writer_epoch,
            ]
            if round_token is not None:
                sql += " AND round_token = ? AND round_lease_expires_at > ?"
                parameters.extend((round_token, moment.isoformat()))
            cursor = connection.execute(sql, parameters)
            if (cursor.rowcount or 0) != 1:
                raise PlanningConflictError(
                    f"planning progress {progress.operation_id} changed or its round expired"
                )
        return progress

    def reopen_for_followup(
        self, operation_id: str, *, writer_epoch: int, now: datetime | None = None
    ) -> PlanningProgress | None:
        """Make a terminal/stalled planning state eligible for operator follow-up."""
        current = self.get(operation_id)
        if current is None or current.state not in {
            PlanningState.COMPLETED,
            PlanningState.STALLED,
            PlanningState.NEEDS_ATTENTION,
        }:
            return current
        if current.round_token or current.round_lease_expires_at:
            # A live round lease owns the row; the next settlement drains it.
            return current
        moment = _utc(now or datetime.now(UTC))
        updated = PlanningProgress.model_validate(
            {
                **current.model_dump(),
                "state": PlanningState.ACTIVE,
                "last_result": None,
                "reason": "operator follow-up",
                "fingerprint": "",
                "next_wake_at": None,
                "failure_count": 0,
                "round_owner": None,
                "round_token": None,
                "round_lease_expires_at": None,
                "version": current.version + 1,
                "updated_at": moment,
            }
        )
        return self.compare_and_swap(
            updated, expected_version=current.version, writer_epoch=writer_epoch, now=moment
        )

    def claim_round(
        self,
        operation_id: str,
        *,
        owner: str,
        writer_epoch: int,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> PlanningProgress:
        if not owner.strip():
            raise ValueError("a planning round needs an owner")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600")
        moment = _utc(now or datetime.now(UTC))
        with self.database.transaction() as connection:
            self._require_writer(connection, operation_id, writer_epoch)
            row = connection.execute(
                "SELECT data FROM planning_progress WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                current = PlanningProgress(
                    operation_id=operation_id,
                    writer_epoch=writer_epoch,
                    created_at=moment,
                    updated_at=moment,
                )
                connection.execute(
                    """
                    INSERT INTO planning_progress(
                        operation_id, state, fingerprint, next_wake_at, writer_epoch,
                        round_number, round_id, round_owner, round_token,
                        round_lease_expires_at, data, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    self._parameters(current),
                )
            else:
                current = PlanningProgress.model_validate_json(row["data"])
            if current.writer_epoch != writer_epoch:
                raise PlanningConflictError("planning round belongs to another writer")
            if current.state is PlanningState.COMPLETED:
                raise PlanningConflictError("completed planning progress cannot claim a round")
            if (
                current.round_token
                and current.round_lease_expires_at is not None
                and current.round_lease_expires_at > moment
            ):
                raise PlanningConflictError("an active planning round already owns the operation")
            claimed = PlanningProgress.model_validate(
                {
                    **current.model_dump(),
                    "version": current.version + 1,
                    "round_number": current.round_number + 1,
                    "round_id": new_round_id(),
                    "round_owner": owner.strip(),
                    "round_token": f"roundtoken_{uuid4().hex}",
                    "round_lease_expires_at": moment + timedelta(seconds=lease_seconds),
                    "updated_at": moment,
                }
            )
            self._update_claimed(connection, current, claimed)
            return claimed

    def heartbeat_round(
        self,
        current: PlanningProgress,
        *,
        round_token: str,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> PlanningProgress:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600")
        moment = _utc(now or datetime.now(UTC))
        renewed = current.model_copy(
            update={
                "version": current.version + 1,
                "round_lease_expires_at": moment + timedelta(seconds=lease_seconds),
                "updated_at": moment,
            }
        )
        return self.compare_and_swap(
            renewed,
            expected_version=current.version,
            writer_epoch=current.writer_epoch,
            round_token=round_token,
            now=moment,
        )

    def settle_round(
        self,
        progress: PlanningProgress,
        *,
        expected_version: int,
        round_token: str,
        now: datetime | None = None,
    ) -> PlanningProgress:
        if progress.round_token is not None or progress.round_lease_expires_at is not None:
            raise PlanningConflictError("settled progress must release its round lease")
        return self.compare_and_swap(
            progress,
            expected_version=expected_version,
            writer_epoch=progress.writer_epoch,
            round_token=round_token,
            now=now,
        )

    @staticmethod
    def _require_writer(
        connection: sqlite3.Connection, operation_id: str, writer_epoch: int
    ) -> None:
        row = connection.execute(
            "SELECT exploration_mode, writer_epoch FROM operation_exploration "
            "WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if (
            row is None
            or row["exploration_mode"] != "engine"
            or int(row["writer_epoch"]) != writer_epoch
        ):
            raise PlanningConflictError(f"operation {operation_id} has another writer")

    @staticmethod
    def _parameters(progress: PlanningProgress) -> tuple[object, ...]:
        return (
            progress.operation_id,
            progress.state.value,
            progress.fingerprint,
            progress.next_wake_at.isoformat() if progress.next_wake_at else None,
            progress.writer_epoch,
            progress.round_number,
            progress.round_id,
            progress.round_owner,
            progress.round_token,
            (
                progress.round_lease_expires_at.isoformat()
                if progress.round_lease_expires_at
                else None
            ),
            progress.model_dump_json(),
            progress.version,
            progress.created_at.isoformat(),
            progress.updated_at.isoformat(),
        )

    def _update_claimed(
        self,
        connection: sqlite3.Connection,
        current: PlanningProgress,
        claimed: PlanningProgress,
    ) -> None:
        parameters = self._parameters(claimed)[1:]
        cursor = connection.execute(
            """
            UPDATE planning_progress
            SET state = ?, fingerprint = ?, next_wake_at = ?, writer_epoch = ?,
                round_number = ?, round_id = ?, round_owner = ?, round_token = ?,
                round_lease_expires_at = ?, data = ?, version = ?,
                created_at = ?, updated_at = ?
            WHERE operation_id = ? AND version = ? AND writer_epoch = ?
            """,
            (*parameters, current.operation_id, current.version, current.writer_epoch),
        )
        if (cursor.rowcount or 0) != 1:
            raise PlanningConflictError("planning round claim lost a race")


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("planning timestamps must be timezone-aware")
    return value.astimezone(UTC)
