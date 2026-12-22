from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from samurai_ai.domain.exploration import ExplorationMode, ExplorationWriter
from samurai_ai.domain.operations import (
    Operation,
    OperationEvent,
    OperationStatus,
)
from samurai_ai.domain.scheduling import SchedulerMode
from samurai_ai.storage.database import Database

_log = logging.getLogger(__name__)


class OperationConflictError(RuntimeError):
    pass


class OperationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add(
        self,
        operation: Operation,
        event: OperationEvent,
        *,
        exploration_mode: ExplorationMode = ExplorationMode.LEGACY,
        scheduler_mode: SchedulerMode = SchedulerMode.SHADOW,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO operations(
                    id, name, mode, status, data, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    operation.id,
                    operation.name,
                    operation.mode.value,
                    operation.status.value,
                    operation.model_dump_json(),
                    operation.version,
                    operation.created_at.isoformat(),
                    operation.updated_at.isoformat(),
                ),
            )
            writer_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'operation_exploration'"
            ).fetchone()
            if writer_table is None and exploration_mode is not ExplorationMode.LEGACY:
                raise OperationConflictError("engine writer storage is not migrated")
            if writer_table is not None:
                connection.execute(
                    """
                    INSERT INTO operation_exploration(
                        operation_id, exploration_mode, scheduler_mode, writer_epoch,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (
                        operation.id,
                        exploration_mode.value,
                        scheduler_mode.value,
                        operation.created_at.isoformat(),
                        operation.updated_at.isoformat(),
                    ),
                )
            self._append_event(connection, event)

    def get_exploration_writer(self, operation_id: str) -> ExplorationWriter | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM operation_exploration WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        if row is None:
            return None
        return ExplorationWriter(
            operation_id=row["operation_id"],
            exploration_mode=ExplorationMode(row["exploration_mode"]),
            scheduler_mode=SchedulerMode(row["scheduler_mode"]),
            writer_epoch=row["writer_epoch"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def require_exploration_writer(
        self,
        operation_id: str,
        *,
        mode: ExplorationMode,
        writer_epoch: int,
    ) -> ExplorationWriter:
        writer = self.get_exploration_writer(operation_id)
        if writer is None:
            raise OperationConflictError(f"operation not found: {operation_id}")
        if writer.exploration_mode is not mode or writer.writer_epoch != writer_epoch:
            raise OperationConflictError(
                f"operation {operation_id} writer is "
                f"{writer.exploration_mode.value}/{writer.writer_epoch}, not "
                f"{mode.value}/{writer_epoch}"
            )
        return writer

    def change_exploration_writer(
        self,
        operation_id: str,
        target: ExplorationMode,
        *,
        expected_epoch: int,
    ) -> ExplorationWriter:
        """Atomically fence a drained operation onto another exploration writer."""
        if expected_epoch < 1:
            raise OperationConflictError("expected writer epoch must be positive")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM operation_exploration WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise OperationConflictError(f"operation not found: {operation_id}")
            current = ExplorationWriter(
                operation_id=row["operation_id"],
                exploration_mode=ExplorationMode(row["exploration_mode"]),
                scheduler_mode=SchedulerMode(row["scheduler_mode"]),
                writer_epoch=row["writer_epoch"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            if current.writer_epoch != expected_epoch:
                raise OperationConflictError(
                    f"operation {operation_id} writer epoch is {current.writer_epoch}, "
                    f"not {expected_epoch}"
                )
            if current.exploration_mode is target:
                raise OperationConflictError(
                    f"operation {operation_id} already uses {target.value} exploration"
                )
            active: list[str] = []
            if connection.execute(
                "SELECT 1 FROM agent_runs WHERE operation_id = ? AND status = 'running' LIMIT 1",
                (operation_id,),
            ).fetchone():
                active.append("a running agent run")
            if connection.execute(
                "SELECT 1 FROM tool_runs WHERE operation_id = ? "
                "AND status IN ('queued', 'running', 'unknown') LIMIT 1",
                (operation_id,),
            ).fetchone():
                active.append("a queued, running or unknown tool run")
            if connection.execute(
                "SELECT 1 FROM exploration_nodes WHERE operation_id = ? AND kind = 'intent' "
                "AND state IN ('open', 'running', 'paused') LIMIT 1",
                (operation_id,),
            ).fetchone():
                active.append("an open, running or paused exploration intent")
            if connection.execute(
                "SELECT 1 FROM swarm_runs WHERE operation_id = ? AND status = 'running' LIMIT 1",
                (operation_id,),
            ).fetchone():
                active.append("a running swarm")
            if connection.execute(
                "SELECT 1 FROM planning_progress WHERE operation_id = ? "
                "AND round_token IS NOT NULL LIMIT 1",
                (operation_id,),
            ).fetchone():
                active.append("an active planning round")
            plan_rows = connection.execute(
                "SELECT data FROM plans WHERE operation_id = ?", (operation_id,)
            ).fetchall()
            if any(
                task.get("status") == "in-progress"
                for plan_row in plan_rows
                for task in json.loads(plan_row["data"]).get("tasks", ())
            ):
                active.append("an in-progress plan task")
            if active:
                raise OperationConflictError(
                    f"operation {operation_id} must be stopped, drained and reconciled "
                    f"before changing exploration writer: {', '.join(active)}"
                )
            now = datetime.now(UTC)
            cursor = connection.execute(
                """
                UPDATE operation_exploration
                SET exploration_mode = ?, writer_epoch = writer_epoch + 1, updated_at = ?
                WHERE operation_id = ? AND writer_epoch = ?
                """,
                (target.value, now.isoformat(), operation_id, expected_epoch),
            )
            if cursor.rowcount != 1:
                raise OperationConflictError(
                    f"operation {operation_id} writer changed concurrently"
                )
            # Progress is generation-scoped. A drained old round/terminal
            # verdict must never fence or short-circuit the next writer epoch.
            connection.execute(
                "DELETE FROM planning_progress WHERE operation_id = ?", (operation_id,)
            )
            event = OperationEvent(
                operation_id=operation_id,
                event_type="operation.exploration.changed",
                payload={
                    "from": current.exploration_mode.value,
                    "to": target.value,
                    "from_epoch": expected_epoch,
                    "writer_epoch": expected_epoch + 1,
                },
            )
            self._append_event(connection, event)
            return ExplorationWriter(
                operation_id=operation_id,
                exploration_mode=target,
                scheduler_mode=current.scheduler_mode,
                writer_epoch=expected_epoch + 1,
                created_at=current.created_at,
                updated_at=now,
            )

    def complete_with_terminal_goals(
        self, operation_id: str, *, expected_version: int
    ) -> Operation:
        """Complete an operation while atomically excluding active/future goals."""
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT data, version FROM operations WHERE id = ?", (operation_id,)
            ).fetchone()
            if row is None or int(row["version"]) != expected_version:
                raise OperationConflictError(
                    f"operation {operation_id} changed concurrently or does not exist"
                )
            if connection.execute(
                "SELECT 1 FROM goals WHERE operation_id = ? "
                "AND state NOT IN ('complete', 'cancelled') LIMIT 1",
                (operation_id,),
            ).fetchone():
                raise OperationConflictError(
                    f"operation {operation_id} still has a nonterminal goal"
                )
            operation = Operation.model_validate_json(row["data"])
            previous = operation.transition_to(OperationStatus.COMPLETE)
            cursor = connection.execute(
                "UPDATE operations SET status = ?, data = ?, version = ?, updated_at = ? "
                "WHERE id = ? AND version = ?",
                (
                    operation.status.value,
                    operation.model_dump_json(),
                    operation.version,
                    operation.updated_at.isoformat(),
                    operation_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise OperationConflictError(
                    f"operation {operation_id} changed concurrently"
                )
            self._append_event(
                connection,
                OperationEvent(
                    operation_id=operation_id,
                    event_type="operation.status.changed",
                    payload={"from": previous.value, "to": operation.status.value},
                ),
            )
            return operation

    def get(self, operation_id: str) -> Operation | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM operations WHERE id = ?",
                (operation_id,),
            ).fetchone()
        if row is None:
            return None
        return Operation.model_validate_json(row["data"])

    def latest(self) -> Operation | None:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, data FROM operations ORDER BY created_at DESC, id DESC"
            ).fetchall()
        # a single unreadable row must not brick startup: the welcome screen and
        # the operations strip both call this on mount, so skip past a corrupt
        # record to the newest one that still parses
        for row in rows:
            operation = self._parse_row(row)
            if operation is not None:
                return operation
        return None

    def list_all(self) -> list[Operation]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, data FROM operations ORDER BY created_at, id"
            ).fetchall()
        parsed = [self._parse_row(row) for row in rows]
        return [operation for operation in parsed if operation is not None]

    @staticmethod
    def _parse_row(row: sqlite3.Row) -> Operation | None:
        """Validate a stored operation, tolerating a corrupt ``data`` blob.

        A row whose JSON no longer matches the schema (a half-written record, a
        value clobbered by an older build or outside tampering) is logged and
        skipped rather than raised, so one bad operation cannot take the whole
        app down on load.
        """
        try:
            return Operation.model_validate_json(row["data"])
        except ValidationError as error:
            _log.warning("skipping unreadable operation %s: %s", row["id"], error)
            return None

    def update(self, operation: Operation, expected_version: int, event: OperationEvent) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE operations
                SET name = ?, mode = ?, status = ?, data = ?, version = ?, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    operation.name,
                    operation.mode.value,
                    operation.status.value,
                    operation.model_dump_json(),
                    operation.version,
                    operation.updated_at.isoformat(),
                    operation.id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise OperationConflictError(
                    f"operation {operation.id} changed concurrently or does not exist"
                )
            self._append_event(connection, event)

    def append_event(self, event: OperationEvent) -> None:
        self.append_events((event,))

    def append_events(self, events: tuple[OperationEvent, ...]) -> None:
        """Append a related journal group atomically."""
        if not events:
            return
        operation_ids = {event.operation_id for event in events}
        if len(operation_ids) != 1:
            raise ValueError("an atomic event group must belong to one operation")
        with self.database.transaction() as connection:
            for event in events:
                self._append_event(connection, event)

    def events(self, operation_id: str) -> list[OperationEvent]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, operation_id, event_type, payload, created_at
                FROM operation_events
                WHERE operation_id = ?
                ORDER BY id
                """,
                (operation_id,),
            ).fetchall()
        return [
            OperationEvent(
                id=row["id"],
                operation_id=row["operation_id"],
                event_type=row["event_type"],
                payload=json.loads(row["payload"]),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]

    def events_of_type(
        self, operation_id: str, event_type: str
    ) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT payload
                FROM operation_events
                WHERE operation_id = ? AND event_type = ?
                ORDER BY id
                """,
                (operation_id, event_type),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def latest_event_id(self, operation_id: str) -> int:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(id), 0) AS id FROM operation_events WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return int(row["id"])

    def events_since(
        self,
        operation_id: str,
        after_id: int,
        limit: int,
        event_types: Collection[str] | None = None,
    ) -> list[tuple[int, str, dict[str, Any]]]:
        """Forward page of the journal; filters run in SQLite before JSON decode."""
        parameters: list[object] = [operation_id, after_id]
        filter_sql = ""
        if event_types is not None:
            types = tuple(event_types)
            if not types:
                return []
            placeholders = ",".join("?" for _ in types)
            filter_sql = f"AND event_type IN ({placeholders})"
            parameters.extend(types)
        parameters.append(limit)
        with self.database.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, event_type, payload
                FROM operation_events
                WHERE operation_id = ? AND id > ?
                {filter_sql}
                ORDER BY id
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [(row["id"], row["event_type"], json.loads(row["payload"])) for row in rows]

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
    def delete(self, operation_id: str) -> bool:
        """Drop the operation and everything hanging off it.

        Every owned table carries ON DELETE CASCADE, so the operation row takes
        its events, runs, artifacts and findings with it. Two holdsouts: vault
        entries scoped to the operation (no FK, and meaningless once the
        operation is gone) are removed by hand, and the row itself last, so a
        failure leaves an operation that is still readable.

        The append-only tables (events, artifacts, snapshots, reports, the
        ledgers, …) each guard themselves with a ``BEFORE DELETE`` trigger that
        raises, so the cascade would abort on the first one. Every such guard
        steps aside for the delete and is rebuilt from its own stored DDL inside
        the one transaction — SQLite rolls the trigger DDL back with the rest if
        anything fails, so a half-delete cannot leave the guards down.
        """
        with self.database.transaction() as connection:
            guards = connection.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND sql LIKE '%RAISE%'"
            ).fetchall()
            for guard in guards:
                connection.execute(f"DROP TRIGGER IF EXISTS {guard['name']}")
            connection.execute(
                "DELETE FROM secret_entries WHERE operation_id = ?", (operation_id,)
            )
            cursor = connection.execute(
                "DELETE FROM operations WHERE id = ?", (operation_id,)
            )
            for guard in guards:
                if guard["sql"]:
                    connection.execute(guard["sql"])
        return cursor.rowcount > 0
