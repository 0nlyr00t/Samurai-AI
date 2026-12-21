from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from samurai_ai.domain.exploration import (
    IntentCheckpoint,
    IntentClaim,
    IntentLease,
    NodePage,
)
from samurai_ai.domain.graph import (
    GraphConflictError,
    GraphNode,
    GraphNotFoundError,
    NodeKind,
    NodeState,
)
from samurai_ai.domain.scheduling import HypothesisBudget
from samurai_ai.storage.database import Database

_PROTECTED_PAYLOAD = (
    "dedup_key",
    "writer_epoch",
    "master_round_id",
    "lease_owner",
    "lease_token",
    "lease_expires_at",
    "attempt",
)
_TERMINAL_INTENTS = (
    NodeState.DONE.value,
    NodeState.BLOCKED.value,
    NodeState.EXHAUSTED.value,
    NodeState.DELETED.value,
)


class GraphRepository:
    """Exploration nodes with CAS transitions and atomic fenced intent leases."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def add(self, node: GraphNode) -> None:
        with self.database.transaction() as connection:
            self._add(connection, node)

    @staticmethod
    def _add(connection: sqlite3.Connection, node: GraphNode) -> None:
        connection.execute(
            """
            INSERT INTO exploration_nodes(
                id, operation_id, task_id, kind, state, payload, priority,
                blocked_reason, delete_reason, created_by, created_at, updated_at,
                completed_at, dedup_key, writer_epoch, master_round_id,
                lease_owner, lease_token, lease_expires_at, attempt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node.id,
                node.operation_id,
                node.task_id,
                node.kind.value,
                node.state.value,
                json.dumps(node.payload, ensure_ascii=False),
                node.priority,
                node.blocked_reason,
                node.delete_reason,
                node.created_by,
                node.created_at.isoformat(),
                node.updated_at.isoformat(),
                node.completed_at.isoformat() if node.completed_at else None,
                str(node.payload.get("dedup_key", "")),
                _payload_int(node.payload, "writer_epoch"),
                str(node.payload.get("master_round_id", "")),
                str(node.payload.get("lease_owner", "")),
                str(node.payload.get("lease_token", "")),
                node.payload.get("lease_expires_at"),
                _payload_int(node.payload, "attempt"),
            ),
        )

    def get(self, node_id: str) -> GraphNode | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM exploration_nodes WHERE id = ?", (node_id,)
            ).fetchone()
        return _node(row) if row else None

    def set_payload(self, node_id: str, payload: dict[str, object], *, now: str) -> None:
        """Update mutable annotations without overwriting queue/fencing fields."""
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM exploration_nodes WHERE id = ?", (node_id,)
            ).fetchone()
            if row is None:
                raise GraphConflictError(f"node {node_id} disappeared")
            safe = dict(payload)
            safe.update(_protected_payload(row))
            connection.execute(
                "UPDATE exploration_nodes SET payload = ?, updated_at = ? WHERE id = ?",
                (json.dumps(safe, ensure_ascii=False), now, node_id),
            )

    def transition(
        self,
        node_id: str,
        expected: NodeState,
        state: NodeState,
        *,
        reason: str | None = None,
        completed: bool = False,
        now: str,
        lease: IntentLease | None = None,
    ) -> GraphNode:
        """Move one node from ``expected`` to ``state`` or refuse.

        Engine callers pass the exact lease. The state CAS remains the final
        guard against a terminal operator decision or a recovered attempt.
        """
        with self.database.transaction() as connection:
            row = self._require_row(connection, node_id)
            self._require_expected(row, expected)
            if lease is not None:
                self._require_lease_row(
                    connection, row, lease, datetime.fromisoformat(now)
                )
            payload = json.loads(row["payload"] or "{}")
            payload["lease_owner"] = ""
            payload["lease_token"] = ""
            payload["lease_expires_at"] = None
            cursor = connection.execute(
                """
                UPDATE exploration_nodes
                SET state = ?, updated_at = ?, payload = ?,
                    blocked_reason = CASE
                        WHEN ? IN ('blocked', 'exhausted') THEN ? ELSE blocked_reason END,
                    delete_reason  = CASE WHEN ? = 'deleted' THEN ? ELSE delete_reason END,
                    completed_at   = CASE WHEN ? THEN ? ELSE completed_at END,
                    lease_owner = '', lease_token = '', lease_expires_at = NULL
                WHERE id = ? AND state = ?
                """,
                (
                    state.value,
                    now,
                    json.dumps(payload, ensure_ascii=False),
                    state.value,
                    reason,
                    state.value,
                    reason,
                    int(completed),
                    now,
                    node_id,
                    expected.value,
                ),
            )
            if (cursor.rowcount or 0) != 1:
                raise GraphConflictError(f"node {node_id} changed concurrently")
            return _node(self._require_row(connection, node_id))

    def reopen(
        self,
        node: GraphNode,
        *,
        evidence_ids: tuple[str, ...],
        reason: str,
        writer_epoch: int,
        round_id: str,
        now: datetime,
    ) -> GraphNode:
        with self.database.transaction() as connection:
            row = self._require_row(connection, node.id)
            if row["state"] not in _TERMINAL_INTENTS:
                raise GraphConflictError(f"node {node.id} is not terminal")
            payload = json.loads(row["payload"] or "{}")
            payload.pop("operator_decision", None)
            payload.pop("operator_reason", None)
            payload.update(
                {
                    "new_evidence": list(evidence_ids),
                    "reopen_reason": reason,
                    "reopened_at": now.isoformat(),
                    "recovery_required": False,
                    "writer_epoch": writer_epoch,
                    "master_round_id": round_id,
                    "lease_owner": "",
                    "lease_token": "",
                    "lease_expires_at": None,
                    "attempt": 0,
                }
            )
            cursor = connection.execute(
                """
                UPDATE exploration_nodes
                SET state = 'open', payload = ?, writer_epoch = ?, master_round_id = ?,
                    lease_owner = '', lease_token = '', lease_expires_at = NULL,
                    attempt = 0, blocked_reason = NULL, delete_reason = NULL,
                    completed_at = NULL, updated_at = ?
                WHERE id = ? AND state = ? AND attempt = ?
                """,
                (
                    json.dumps(payload, ensure_ascii=False),
                    writer_epoch,
                    round_id,
                    now.isoformat(),
                    node.id,
                    row["state"],
                    row["attempt"],
                ),
            )
            if (cursor.rowcount or 0) != 1:
                raise GraphConflictError(f"node {node.id} changed while reopening")
            return _node(self._require_row(connection, node.id))

    def dismiss(self, node_id: str, now: str) -> GraphNode | None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE exploration_nodes SET state = ?, updated_at = ?
                WHERE id = ? AND state IN (?, ?)
                """,
                (
                    NodeState.DISMISSED.value,
                    now,
                    node_id,
                    NodeState.CONFIRMED.value,
                    NodeState.CLAIMED.value,
                ),
            )
            if (cursor.rowcount or 0) == 0:
                return None
            row = self._require_row(connection, node_id)
        return _node(row)

    def add_edge(self, operation_id: str, src: str, dst: str, rel: str, now: str) -> None:
        with self.database.transaction() as connection:
            self._add_edge(connection, operation_id, src, dst, rel, now)

    @staticmethod
    def _add_edge(
        connection: sqlite3.Connection,
        operation_id: str,
        src: str,
        dst: str,
        rel: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO exploration_edges(
                operation_id, src_id, dst_id, rel, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (operation_id, src, dst, rel, now),
        )

    def sources(self, node_id: str, rel: str) -> list[GraphNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT n.* FROM exploration_edges e
                JOIN exploration_nodes n ON n.id = e.src_id
                WHERE e.dst_id = ? AND e.rel = ? ORDER BY n.created_at, n.id
                """,
                (node_id, rel),
            ).fetchall()
        return [_node(row) for row in rows]

    def targets(self, node_id: str, rel: str) -> list[GraphNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT n.* FROM exploration_edges e
                JOIN exploration_nodes n ON n.id = e.dst_id
                WHERE e.src_id = ? AND e.rel = ? ORDER BY n.created_at, n.id
                """,
                (node_id, rel),
            ).fetchall()
        return [_node(row) for row in rows]

    def for_task(self, task_id: str, operation_id: str | None = None) -> list[GraphNode]:
        query = "SELECT * FROM exploration_nodes WHERE task_id = ?"
        parameters: tuple[str, ...] = (task_id,)
        if operation_id is not None:
            query += " AND operation_id = ?"
            parameters = (task_id, operation_id)
        with self.database.connect() as connection:
            rows = connection.execute(query + " ORDER BY created_at, id", parameters).fetchall()
        return [_node(row) for row in rows]

    def for_operation(self, operation_id: str) -> list[GraphNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM exploration_nodes WHERE operation_id = ? ORDER BY created_at, id",
                (operation_id,),
            ).fetchall()
        return [_node(row) for row in rows]

    def count_intents(self, task_id: str, operation_id: str | None = None) -> int:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM exploration_nodes "
                "WHERE task_id = ? AND kind = ? AND (? IS NULL OR operation_id = ?)",
                (task_id, NodeKind.INTENT.value, operation_id, operation_id),
            ).fetchone()
        return int(row["total"]) if row else 0

    def count_open_intents(self, task_id: str, operation_id: str | None = None) -> int:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM exploration_nodes "
                "WHERE task_id = ? AND kind = ? AND (? IS NULL OR operation_id = ?) "
                "AND state IN ('open', 'running', 'paused')",
                (task_id, NodeKind.INTENT.value, operation_id, operation_id),
            ).fetchone()
        return int(row["total"]) if row else 0

    def active_hints(
        self, task_id: str, operation_id: str | None = None
    ) -> list[GraphNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM exploration_nodes WHERE task_id = ? AND kind = ? AND state = ? "
                "AND (? IS NULL OR operation_id = ?) ORDER BY created_at, id",
                (task_id, NodeKind.HINT.value, NodeState.ACTIVE.value, operation_id, operation_id),
            ).fetchall()
        return [_node(row) for row in rows]

    def consume_hints(
        self, task_id: str, now: str, operation_id: str | None = None
    ) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE exploration_nodes SET state = ?, updated_at = ? "
                "WHERE task_id = ? AND kind = ? AND state = ? "
                "AND (? IS NULL OR operation_id = ?)",
                (
                    NodeState.CONSUMED.value,
                    now,
                    task_id,
                    NodeKind.HINT.value,
                    NodeState.ACTIVE.value,
                    operation_id,
                    operation_id,
                ),
            )
            return int(cursor.rowcount or 0)

    # --- engine queue -----------------------------------------------------

    def ready_intents(
        self,
        operation_id: str,
        *,
        writer_epoch: int,
        now: datetime,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> list[GraphNode]:
        with self.database.connect() as connection:
            self._require_engine_writer(connection, operation_id, writer_epoch)
            return self._ready_intents(
                connection,
                operation_id,
                writer_epoch,
                now,
                available_capabilities,
                busy_resources,
            )

    def claim_next_intent(
        self,
        operation_id: str,
        *,
        worker_id: str,
        now: datetime,
        lease_seconds: int,
        writer_epoch: int,
        intent_id: str | None = None,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> IntentClaim | None:
        if not worker_id.strip():
            raise ValueError("a worker id is required")
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600")
        now = _utc(now)
        with self.database.transaction() as connection:
            self._require_engine_writer(connection, operation_id, writer_epoch)
            ready = self._ready_intents(
                connection,
                operation_id,
                writer_epoch,
                now,
                available_capabilities,
                busy_resources,
            )
            if intent_id is None:
                selected = ready[0] if ready else None
            else:
                # A targeted dispatch still passes through the complete ready
                # predicate in this transaction. An external claim, newly busy
                # resource, changed prerequisite, or exhausted budget is a
                # normal lost race, not permission to claim different work.
                selected = next((node for node in ready if node.id == intent_id), None)
            if selected is None:
                return None
            token = f"lease_{uuid4().hex}"
            expires = now + timedelta(seconds=lease_seconds)
            attempt = _payload_int(selected.payload, "attempt") + 1
            payload = dict(selected.payload)
            payload.update(
                {
                    "lease_owner": worker_id,
                    "lease_token": token,
                    "lease_expires_at": expires.isoformat(),
                    "attempt": attempt,
                    "recovery_required": False,
                    "budget_started_at": now.isoformat(),
                }
            )
            cursor = connection.execute(
                """
                UPDATE exploration_nodes
                SET state = 'running', lease_owner = ?, lease_token = ?,
                    lease_expires_at = ?, attempt = ?, payload = ?, updated_at = ?
                WHERE id = ? AND state = 'open' AND attempt = ? AND writer_epoch = ?
                """,
                (
                    worker_id,
                    token,
                    expires.isoformat(),
                    attempt,
                    json.dumps(payload, ensure_ascii=False),
                    now.isoformat(),
                    selected.id,
                    attempt - 1,
                    writer_epoch,
                ),
            )
            if (cursor.rowcount or 0) != 1:
                raise GraphConflictError(f"intent {selected.id} was claimed concurrently")
            node = _node(self._require_row(connection, selected.id))
            lease = IntentLease(
                operation_id=operation_id,
                intent_id=selected.id,
                worker_id=worker_id,
                token=token,
                attempt=attempt,
                writer_epoch=writer_epoch,
                expires_at=expires,
            )
            checkpoint = self._get_checkpoint(connection, selected.id)
            return IntentClaim(node=node, lease=lease, checkpoint=checkpoint)

    def heartbeat(
        self,
        lease: IntentLease,
        *,
        now: datetime,
        lease_seconds: int,
    ) -> IntentLease:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 1 and 3600")
        now = _utc(now)
        expires = now + timedelta(seconds=lease_seconds)
        with self.database.transaction() as connection:
            row = self._require_row(connection, lease.intent_id)
            self._require_lease_row(connection, row, lease, now)
            payload = json.loads(row["payload"] or "{}")
            payload["lease_expires_at"] = expires.isoformat()
            cursor = connection.execute(
                """
                UPDATE exploration_nodes
                SET lease_expires_at = ?, payload = ?, updated_at = ?
                WHERE id = ? AND state = 'running' AND lease_owner = ?
                  AND lease_token = ? AND attempt = ? AND writer_epoch = ?
                  AND lease_expires_at > ?
                """,
                (
                    expires.isoformat(),
                    json.dumps(payload, ensure_ascii=False),
                    now.isoformat(),
                    lease.intent_id,
                    lease.worker_id,
                    lease.token,
                    lease.attempt,
                    lease.writer_epoch,
                    now.isoformat(),
                ),
            )
            if (cursor.rowcount or 0) != 1:
                raise GraphConflictError(f"lease for {lease.intent_id} changed concurrently")
        return lease.model_copy(update={"expires_at": expires})

    def save_checkpoint(
        self,
        lease: IntentLease,
        *,
        checkpoint: str,
        completed_work: tuple[str, ...] = (),
        expected_version: int = 0,
        now: datetime | None = None,
    ) -> IntentCheckpoint:
        now = _utc(now or datetime.now(UTC))
        with self.database.transaction() as connection:
            row = self._require_row(connection, lease.intent_id)
            self._require_lease_row(connection, row, lease, now)
            value = IntentCheckpoint(
                operation_id=lease.operation_id,
                intent_id=lease.intent_id,
                attempt=lease.attempt,
                writer_epoch=lease.writer_epoch,
                version=expected_version + 1,
                checkpoint=checkpoint,
                completed_work=completed_work,
                updated_at=now,
            )
            if expected_version == 0:
                try:
                    connection.execute(
                        """
                        INSERT INTO intent_checkpoints(
                            intent_id, operation_id, attempt, writer_epoch, version,
                            data, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            value.intent_id,
                            value.operation_id,
                            value.attempt,
                            value.writer_epoch,
                            value.version,
                            value.model_dump_json(),
                            now.isoformat(),
                            now.isoformat(),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise GraphConflictError("checkpoint already exists") from exc
            else:
                cursor = connection.execute(
                    """
                    UPDATE intent_checkpoints
                    SET attempt = ?, writer_epoch = ?, version = ?, data = ?, updated_at = ?
                    WHERE intent_id = ? AND operation_id = ? AND version = ?
                    """,
                    (
                        value.attempt,
                        value.writer_epoch,
                        value.version,
                        value.model_dump_json(),
                        now.isoformat(),
                        value.intent_id,
                        value.operation_id,
                        expected_version,
                    ),
                )
                if (cursor.rowcount or 0) != 1:
                    raise GraphConflictError("checkpoint version or attempt is stale")
            payload = json.loads(row["payload"] or "{}")
            payload["checkpoint"] = value.checkpoint
            connection.execute(
                "UPDATE exploration_nodes SET payload = ?, updated_at = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), now.isoformat(), lease.intent_id),
            )
            return value

    def get_checkpoint(self, intent_id: str) -> IntentCheckpoint | None:
        with self.database.connect() as connection:
            return self._get_checkpoint(connection, intent_id)

    @staticmethod
    def _get_checkpoint(
        connection: sqlite3.Connection, intent_id: str
    ) -> IntentCheckpoint | None:
        row = connection.execute(
            "SELECT data FROM intent_checkpoints WHERE intent_id = ?", (intent_id,)
        ).fetchone()
        return IntentCheckpoint.model_validate_json(row["data"]) if row else None

    def recover_expired_leases(
        self, operation_id: str, *, now: datetime, writer_epoch: int
    ) -> list[GraphNode]:
        """Invalidate expired writers and reopen with their durable checkpoint."""
        now = _utc(now)
        recovered: list[GraphNode] = []
        with self.database.transaction() as connection:
            self._require_engine_writer(connection, operation_id, writer_epoch)
            rows = connection.execute(
                """
                SELECT * FROM exploration_nodes
                WHERE operation_id = ? AND writer_epoch = ? AND state = 'running'
                  AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                ORDER BY created_at, id
                """,
                (operation_id, writer_epoch, now.isoformat()),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload"] or "{}")
                budget = HypothesisBudget.from_payload(payload)
                exhausted = int(row["attempt"]) >= budget.max_attempts
                reason = (
                    "lease expired; attempt budget exhausted"
                    if exhausted
                    else "lease expired; resume from checkpoint"
                )
                payload.update(
                    {
                        "lease_owner": "",
                        "lease_token": "",
                        "lease_expires_at": None,
                        "recovery_required": True,
                        "recovery_reason": reason,
                    }
                )
                cursor = connection.execute(
                    """
                    UPDATE exploration_nodes
                    SET state = ?, lease_owner = '', lease_token = '',
                        lease_expires_at = NULL, payload = ?, updated_at = ?,
                        blocked_reason = CASE WHEN ? THEN ? ELSE blocked_reason END,
                        completed_at = CASE WHEN ? THEN ? ELSE completed_at END
                    WHERE id = ? AND state = 'running' AND lease_token = ? AND attempt = ?
                    """,
                    (
                        NodeState.EXHAUSTED.value if exhausted else NodeState.OPEN.value,
                        json.dumps(payload, ensure_ascii=False),
                        now.isoformat(),
                        int(exhausted),
                        reason,
                        int(exhausted),
                        now.isoformat(),
                        row["id"],
                        row["lease_token"],
                        row["attempt"],
                    ),
                )
                if (cursor.rowcount or 0) == 1:
                    recovered.append(_node(self._require_row(connection, row["id"])))
        return recovered

    def assert_lease(
        self, intent_id: str, lease: IntentLease, *, now: datetime | None = None
    ) -> GraphNode:
        with self.database.connect() as connection:
            row = self._require_row(connection, intent_id)
            self._require_lease_row(
                connection, row, lease, _utc(now or datetime.now(UTC))
            )
            return _node(row)

    # --- bounded continuation reads --------------------------------------

    def list_facts(
        self,
        operation_id: str,
        *,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        task_id: str | None = None,
        intent_id: str | None = None,
    ) -> NodePage:
        return self._page(
            operation_id,
            kind=NodeKind.FACT,
            before_id=before_id,
            limit=limit,
            query=query,
            task_id=task_id,
            intent_id=intent_id,
        )

    def list_findings(
        self,
        operation_id: str,
        *,
        status: NodeState | None = None,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        intent_id: str | None = None,
    ) -> NodePage:
        states = (status,) if status is not None else (NodeState.CONFIRMED, NodeState.DISMISSED)
        return self._page(
            operation_id,
            kind=NodeKind.FINDING,
            before_id=before_id,
            limit=limit,
            query=query,
            states=states,
            intent_id=intent_id,
        )

    def list_continuations(
        self,
        operation_id: str,
        *,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        task_id: str | None = None,
    ) -> NodePage:
        return self._page(
            operation_id,
            kind=NodeKind.INTENT,
            before_id=before_id,
            limit=limit,
            query=query,
            task_id=task_id,
            continuations=True,
        )

    def _page(
        self,
        operation_id: str,
        *,
        kind: NodeKind,
        before_id: str | None,
        limit: int,
        query: str,
        task_id: str | None = None,
        states: tuple[NodeState, ...] = (),
        continuations: bool = False,
        intent_id: str | None = None,
    ) -> NodePage:
        if not 1 <= limit <= 100:
            raise ValueError("page limit must be between 1 and 100")
        with self.database.connect() as connection:
            sql = "SELECT * FROM exploration_nodes WHERE operation_id = ? AND kind = ?"
            parameters: list[object] = [operation_id, kind.value]
            if before_id is not None:
                cursor = connection.execute(
                    "SELECT created_at, id FROM exploration_nodes "
                    "WHERE id = ? AND operation_id = ?",
                    (before_id, operation_id),
                ).fetchone()
                if cursor is None:
                    raise GraphNotFoundError(f"page cursor not found: {before_id}")
                sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
                parameters.extend((cursor["created_at"], cursor["created_at"], before_id))
            if task_id is not None:
                sql += " AND task_id = ?"
                parameters.append(task_id)
            if states:
                sql += f" AND state IN ({', '.join('?' for _ in states)})"
                parameters.extend(state.value for state in states)
            if continuations:
                sql += (
                    " AND (state IN ('open', 'running', 'paused') "
                    "OR (state = 'blocked' AND json_extract(payload, '$.revisit_condition') <> ''))"
                )
            if intent_id is not None and kind is NodeKind.FACT:
                sql += (
                    " AND id IN (SELECT dst_id FROM exploration_edges "
                    "WHERE src_id = ? AND rel = 'yields')"
                )
                parameters.append(intent_id)
            if intent_id is not None and kind is NodeKind.FINDING:
                sql += (
                    " AND id IN (SELECT p.dst_id FROM exploration_edges p "
                    "JOIN exploration_edges y ON y.dst_id = p.src_id "
                    "WHERE y.src_id = ? AND y.rel = 'yields' AND p.rel = 'proves')"
                )
                parameters.append(intent_id)
            if query.strip():
                sql += " AND instr(lower(payload), lower(?)) > 0"
                parameters.append(query.strip()[:200])
            sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
            parameters.append(limit + 1)
            rows = connection.execute(sql, parameters).fetchall()
        has_more = len(rows) > limit
        items = tuple(_node(row) for row in rows[:limit])
        return NodePage(
            items=items,
            next_before_id=items[-1].id if has_more and items else None,
        )

    # --- transaction helpers ---------------------------------------------

    def _ready_intents(
        self,
        connection: sqlite3.Connection,
        operation_id: str,
        writer_epoch: int,
        now: datetime,
        available_capabilities: frozenset[str],
        busy_resources: frozenset[str],
    ) -> list[GraphNode]:
        rows = connection.execute(
            """
            SELECT * FROM exploration_nodes
            WHERE operation_id = ? AND kind = 'intent' AND state = 'open' AND writer_epoch = ?
            ORDER BY priority DESC, created_at, id
            """,
            (operation_id, writer_epoch),
        ).fetchall()
        running_rows = connection.execute(
            """
            SELECT task_id, payload FROM exploration_nodes
            WHERE operation_id = ? AND kind = 'intent' AND state = 'running' AND writer_epoch = ?
            """,
            (operation_id, writer_epoch),
        ).fetchall()
        occupied = set(busy_resources)
        running_tasks: set[str] = set()
        running_mutating = False
        for running in running_rows:
            payload = json.loads(running["payload"] or "{}")
            running_tasks.add(str(running["task_id"]))
            running_mutating = running_mutating or payload.get("read_only") is not True
            occupied.update(str(key) for key in payload.get("resource_keys", ()))
        ready: list[GraphNode] = []
        for row in rows:
            node = _node(row)
            payload = node.payload
            # ExecutionScheduler's in-memory barriers are not enough across two
            # daemon/CLI processes. The durable queue owns the same implicit
            # task exclusion and mutating/unknown-work barrier at claim time.
            if running_mutating or (running_rows and payload.get("read_only") is not True):
                continue
            if node.task_id in running_tasks:
                continue
            not_before = payload.get("not_before")
            if isinstance(not_before, str) and not_before:
                if datetime.fromisoformat(not_before) > now:
                    continue
            if payload.get("coverage_blocked") or payload.get("budget_exhausted"):
                continue
            budget = HypothesisBudget.from_payload(payload)
            if _payload_int(payload, "attempt") >= budget.max_attempts:
                continue
            required = set(_string_tuple(payload.get("required_capabilities", ())))
            if not required.issubset(available_capabilities):
                continue
            resources = set(_string_tuple(payload.get("resource_keys", ())))
            if resources & occupied:
                continue
            prerequisites = _string_tuple(payload.get("prerequisite_ids", ()))
            if prerequisites and not all(
                self._prerequisite_met(connection, operation_id, item) for item in prerequisites
            ):
                continue
            ready.append(node)
        return ready

    @staticmethod
    def _prerequisite_met(
        connection: sqlite3.Connection, operation_id: str, prerequisite_id: str
    ) -> bool:
        row = connection.execute(
            "SELECT kind, state FROM exploration_nodes WHERE id = ? AND operation_id = ?",
            (prerequisite_id, operation_id),
        ).fetchone()
        if row is None:
            return False
        if row["kind"] == NodeKind.FACT.value:
            return bool(row["state"] == NodeState.CONFIRMED.value)
        if row["kind"] != NodeKind.INTENT.value or row["state"] not in {
            NodeState.DONE.value,
            NodeState.EXHAUSTED.value,
        }:
            return False
        # A terminal prerequisite without a confirmed yielded fact is a soft
        # dependency: waiting forever would deadlock every child of an
        # exhausted analysis intent. The graph still records whether a proof
        # fact existed; Master sees prerequisite_without_fact in the snapshot.
        return True

    @staticmethod
    def _require_engine_writer(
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
            raise GraphConflictError(f"operation {operation_id} has a different exploration writer")

    @staticmethod
    def _require_row(connection: sqlite3.Connection, node_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM exploration_nodes WHERE id = ?", (node_id,)
        ).fetchone()
        if row is None:
            raise GraphConflictError(f"node {node_id} disappeared")
        return row

    @staticmethod
    def _require_expected(row: sqlite3.Row, expected: NodeState) -> None:
        if row["state"] != expected.value:
            raise GraphConflictError(
                f"node {row['id']} is {row['state']}, not {expected.value}"
            )

    @staticmethod
    def _require_lease_row(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        lease: IntentLease,
        now: datetime,
    ) -> None:
        GraphRepository._require_engine_writer(
            connection, lease.operation_id, lease.writer_epoch
        )
        expires = row["lease_expires_at"]
        valid = (
            row["id"] == lease.intent_id
            and row["operation_id"] == lease.operation_id
            and row["state"] == NodeState.RUNNING.value
            and row["lease_owner"] == lease.worker_id
            and row["lease_token"] == lease.token
            and int(row["attempt"]) == lease.attempt
            and int(row["writer_epoch"]) == lease.writer_epoch
            and expires is not None
            and datetime.fromisoformat(expires) > now
        )
        if not valid:
            raise GraphConflictError(f"intent {lease.intent_id} lease is stale or expired")


def _protected_payload(row: sqlite3.Row) -> dict[str, object]:
    return {key: row[key] for key in _PROTECTED_PAYLOAD}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("lease timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _payload_int(payload: dict[str, object], key: str) -> int:
    value = payload.get(key, 0)
    return int(value) if isinstance(value, (str, int)) else 0


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


def _node(row: sqlite3.Row) -> GraphNode:
    data = dict(row)
    payload = json.loads(data["payload"] or "{}")
    kind = NodeKind(data["kind"])
    if kind is NodeKind.INTENT:
        payload.update(_protected_payload(row))
    return GraphNode(
        id=data["id"],
        operation_id=data["operation_id"],
        task_id=data["task_id"],
        kind=kind,
        state=NodeState(data["state"]),
        payload=payload,
        priority=int(data["priority"]),
        blocked_reason=data["blocked_reason"],
        delete_reason=data["delete_reason"],
        created_by=data["created_by"],
        created_at=data["created_at"],
        updated_at=data["updated_at"],
        completed_at=data["completed_at"],
    )
