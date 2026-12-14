"""Atomic model budget reservations and journaled settlement."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from samurai_ai.agents.budgets import BudgetExceededError, ModelBudget
from samurai_ai.domain.execution import ExternalOutcome
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.reservations import BudgetReservation, ReservationStatus
from samurai_ai.storage.database import Database


class ReservationConflictError(RuntimeError):
    pass


class ModelReservationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def reserve(
        self,
        operation_id: str,
        model_id: str,
        *,
        reserved_tokens: int,
        reserved_cost_usd: float,
        budget: ModelBudget,
    ) -> BudgetReservation:
        reservation = BudgetReservation(
            operation_id=operation_id,
            model_id=model_id,
            reserved_tokens=reserved_tokens,
            reserved_cost_usd=reserved_cost_usd,
        )
        with self.database.transaction() as connection:
            calls, tokens, cost = self._recorded_usage(connection, operation_id)
            active = self._pending_usage(connection, operation_id)
            pending_calls, pending_tokens, pending_cost = active
            if budget.max_calls is not None and (calls + pending_calls + 1 > budget.max_calls):
                raise BudgetExceededError(
                    "model call budget exhausted: "
                    f"{calls + pending_calls + 1}/{budget.max_calls} calls reserved"
                )
            if budget.max_tokens_total is not None and (
                tokens + pending_tokens + reserved_tokens > budget.max_tokens_total
            ):
                raise BudgetExceededError(
                    "model token budget exhausted: "
                    f"{tokens + pending_tokens + reserved_tokens}/"
                    f"{budget.max_tokens_total} tokens reserved"
                )
            if budget.max_cost_usd is not None and (
                cost + pending_cost + reserved_cost_usd > budget.max_cost_usd
            ):
                raise BudgetExceededError(
                    "model cost budget exhausted: "
                    f"${cost + pending_cost + reserved_cost_usd}/${budget.max_cost_usd} reserved"
                )
            self._insert(connection, reservation)
            self._event(
                connection,
                operation_id,
                "model.budget.reserved",
                {
                    "reservation_id": reservation.id,
                    "model_id": model_id,
                    "reserved_calls": 1,
                    "reserved_tokens": reserved_tokens,
                    "reserved_cost_usd": reserved_cost_usd,
                },
            )
        return reservation

    def settle_success(
        self,
        reservation_id: str,
        *,
        actual_tokens: int,
        actual_cost_usd: float,
        model_call_event: OperationEvent,
    ) -> BudgetReservation:
        with self.database.transaction() as connection:
            current = self._get(connection, reservation_id)
            if current.status is ReservationStatus.SETTLED:
                return current
            if current.status is not ReservationStatus.ACTIVE:
                raise ReservationConflictError(
                    f"reservation {reservation_id} cannot settle from {current.status.value}"
                )
            now = datetime.now(UTC)
            cursor = connection.execute(
                """
                UPDATE model_budget_reservations
                SET status = ?, actual_calls = 1, actual_tokens = ?,
                    actual_cost_usd = ?, external_outcome = ?, version = version + 1,
                    updated_at = ?, finished_at = ?
                WHERE id = ? AND version = ? AND status = ?
                """,
                (
                    ReservationStatus.SETTLED.value,
                    actual_tokens,
                    actual_cost_usd,
                    ExternalOutcome.OBSERVED.value,
                    now.isoformat(),
                    now.isoformat(),
                    reservation_id,
                    current.version,
                    ReservationStatus.ACTIVE.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ReservationConflictError(f"reservation {reservation_id} changed concurrently")
            connection.execute(
                """
                INSERT INTO operation_events(operation_id, event_type, payload, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    model_call_event.operation_id,
                    model_call_event.event_type,
                    json.dumps(model_call_event.payload, ensure_ascii=False, separators=(",", ":")),
                    model_call_event.created_at.isoformat(),
                ),
            )
            self._event(
                connection,
                current.operation_id,
                "model.budget.settled",
                {
                    "reservation_id": reservation_id,
                    "model_id": current.model_id,
                    "actual_calls": 1,
                    "actual_tokens": actual_tokens,
                    "actual_cost_usd": actual_cost_usd,
                    "external_outcome": ExternalOutcome.OBSERVED.value,
                },
            )
            return self._get(connection, reservation_id)

    def finish_failure(
        self, reservation_id: str, external_outcome: ExternalOutcome
    ) -> BudgetReservation:
        with self.database.transaction() as connection:
            current = self._get(connection, reservation_id)
            if current.status in {ReservationStatus.RELEASED, ReservationStatus.UNKNOWN}:
                return current
            if current.status is not ReservationStatus.ACTIVE:
                raise ReservationConflictError(
                    f"reservation {reservation_id} cannot finish from {current.status.value}"
                )
            status = (
                ReservationStatus.RELEASED
                if external_outcome is ExternalOutcome.NOT_ATTEMPTED
                else ReservationStatus.UNKNOWN
            )
            now = datetime.now(UTC)
            cursor = connection.execute(
                """
                UPDATE model_budget_reservations
                SET status = ?, external_outcome = ?, version = version + 1,
                    updated_at = ?, finished_at = ?
                WHERE id = ? AND version = ? AND status = ?
                """,
                (
                    status.value,
                    external_outcome.value,
                    now.isoformat(),
                    now.isoformat(),
                    reservation_id,
                    current.version,
                    ReservationStatus.ACTIVE.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ReservationConflictError(f"reservation {reservation_id} changed concurrently")
            self._event(
                connection,
                current.operation_id,
                "model.budget.released"
                if status is ReservationStatus.RELEASED
                else "model.budget.unknown",
                {
                    "reservation_id": reservation_id,
                    "model_id": current.model_id,
                    "external_outcome": external_outcome.value,
                    "reserved_calls": current.reserved_calls,
                    "reserved_tokens": current.reserved_tokens,
                    "reserved_cost_usd": current.reserved_cost_usd,
                },
            )
            return self._get(connection, reservation_id)

    def recover_stale(self, operation_id: str, *, older_than_seconds: float = 300.0) -> list[str]:
        cutoff = datetime.now(UTC) - timedelta(seconds=older_than_seconds)
        recovered: list[str] = []
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT id FROM model_budget_reservations
                WHERE operation_id = ? AND status = ? AND created_at < ?
                ORDER BY created_at, id
                """,
                (operation_id, ReservationStatus.ACTIVE.value, cutoff.isoformat()),
            ).fetchall()
            for row in rows:
                current = self._get(connection, row["id"])
                now = datetime.now(UTC)
                connection.execute(
                    """
                    UPDATE model_budget_reservations
                    SET status = ?, external_outcome = ?, version = version + 1,
                        updated_at = ?, finished_at = ?
                    WHERE id = ? AND version = ?
                    """,
                    (
                        ReservationStatus.UNKNOWN.value,
                        ExternalOutcome.UNOBSERVED.value,
                        now.isoformat(),
                        now.isoformat(),
                        current.id,
                        current.version,
                    ),
                )
                recovered.append(current.id)
                self._event(
                    connection,
                    operation_id,
                    "model.budget.stale-unknown",
                    {
                        "reservation_id": current.id,
                        "model_id": current.model_id,
                        "external_outcome": ExternalOutcome.UNOBSERVED.value,
                    },
                )
        return recovered

    def get(self, reservation_id: str) -> BudgetReservation | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM model_budget_reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list(self, operation_id: str) -> list[BudgetReservation]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM model_budget_reservations
                WHERE operation_id = ? ORDER BY created_at, id
                """,
                (operation_id,),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    @staticmethod
    def _recorded_usage(
        connection: sqlite3.Connection, operation_id: str
    ) -> tuple[int, int, float]:
        calls = 0
        tokens = 0
        cost = 0.0
        rows = connection.execute(
            """
            SELECT payload FROM operation_events
            WHERE operation_id = ? AND event_type = 'model.call'
            """,
            (operation_id,),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"])
            calls += 1
            tokens += int(payload.get("prompt_tokens") or 0) + int(
                payload.get("completion_tokens") or 0
            )
            cost += float(payload.get("estimated_cost_usd") or 0.0)
        return calls, tokens, cost

    @staticmethod
    def _pending_usage(connection: sqlite3.Connection, operation_id: str) -> tuple[int, int, float]:
        row = connection.execute(
            """
            SELECT COALESCE(SUM(reserved_calls), 0) AS calls,
                COALESCE(SUM(reserved_tokens), 0) AS tokens,
                COALESCE(SUM(reserved_cost_usd), 0) AS cost
            FROM model_budget_reservations
            WHERE operation_id = ? AND status IN (?, ?)
            """,
            (
                operation_id,
                ReservationStatus.ACTIVE.value,
                ReservationStatus.UNKNOWN.value,
            ),
        ).fetchone()
        return int(row["calls"]), int(row["tokens"]), float(row["cost"])

    @staticmethod
    def _insert(connection: sqlite3.Connection, reservation: BudgetReservation) -> None:
        connection.execute(
            """
            INSERT INTO model_budget_reservations(
                id, operation_id, model_id, status, reserved_calls, reserved_tokens,
                reserved_cost_usd, actual_calls, actual_tokens, actual_cost_usd,
                external_outcome, version, created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reservation.id,
                reservation.operation_id,
                reservation.model_id,
                reservation.status.value,
                reservation.reserved_calls,
                reservation.reserved_tokens,
                reservation.reserved_cost_usd,
                reservation.actual_calls,
                reservation.actual_tokens,
                reservation.actual_cost_usd,
                reservation.external_outcome.value,
                reservation.version,
                reservation.created_at.isoformat(),
                reservation.updated_at.isoformat(),
                None,
            ),
        )

    @staticmethod
    def _get(connection: sqlite3.Connection, reservation_id: str) -> BudgetReservation:
        row = connection.execute(
            "SELECT * FROM model_budget_reservations WHERE id = ?", (reservation_id,)
        ).fetchone()
        if row is None:
            raise ReservationConflictError(f"reservation not found: {reservation_id}")
        return ModelReservationRepository._from_row(row)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> BudgetReservation:
        return BudgetReservation(
            id=row["id"],
            operation_id=row["operation_id"],
            model_id=row["model_id"],
            status=ReservationStatus(row["status"]),
            reserved_calls=row["reserved_calls"],
            reserved_tokens=row["reserved_tokens"],
            reserved_cost_usd=row["reserved_cost_usd"],
            actual_calls=row["actual_calls"],
            actual_tokens=row["actual_tokens"],
            actual_cost_usd=row["actual_cost_usd"],
            external_outcome=ExternalOutcome(row["external_outcome"]),
            version=row["version"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            finished_at=(
                datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None
            ),
        )

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        operation_id: str,
        event_type: str,
        payload: dict[str, object],
    ) -> None:
        event = OperationEvent(operation_id=operation_id, event_type=event_type, payload=payload)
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


__all__ = ["ModelReservationRepository", "ReservationConflictError"]
