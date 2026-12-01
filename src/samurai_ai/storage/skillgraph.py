from __future__ import annotations

import json
from datetime import UTC, datetime

from samurai_ai.domain.learned_skills import LearnedSkill, LearnedSkillStatus
from samurai_ai.domain.skillgraph import SkillEdge, SkillEdgeKind, SkillNode, SkillOutcome
from samurai_ai.storage.database import Database


class SkillGraphRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def upsert_node(self, skill: LearnedSkill) -> SkillNode:
        now = datetime.now(UTC).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO skill_nodes(id, workspace, status, evidence, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    evidence = excluded.evidence,
                    updated_at = excluded.updated_at
                """,
                (
                    skill.id,
                    skill.workspace,
                    skill.status.value,
                    json.dumps(list(skill.evidence)),
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM skill_nodes WHERE id = ?", (skill.id,)
            ).fetchone()
        assert row is not None
        return _node(row)

    def get_node(self, skill_id: str) -> SkillNode | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM skill_nodes WHERE id = ?", (skill_id,)
            ).fetchone()
        return _node(row) if row else None

    def list_nodes(
        self, workspace: str, status: LearnedSkillStatus | None = None
    ) -> list[SkillNode]:
        query = "SELECT * FROM skill_nodes WHERE workspace = ?"
        params: list[str] = [workspace]
        if status is not None:
            query += " AND status = ?"
            params.append(status.value)
        query += " ORDER BY id"
        with self.database.connect() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [_node(row) for row in rows]

    def link(
        self,
        workspace: str,
        source_id: str,
        target_id: str,
        kind: SkillEdgeKind,
        *,
        weight: float = 0.25,
    ) -> SkillEdge:
        candidate = SkillEdge(
            workspace=workspace,
            source_id=source_id,
            target_id=target_id,
            kind=kind,
            weight=weight,
        )
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO skill_edges(
                    id, workspace, source_id, target_id, kind, weight,
                    success_count, failure_count, last_used_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, NULL, ?)
                ON CONFLICT(workspace, source_id, target_id, kind) DO NOTHING
                """,
                (
                    candidate.id,
                    workspace,
                    source_id,
                    target_id,
                    kind.value,
                    candidate.weight,
                    candidate.updated_at.isoformat(),
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM skill_edges
                WHERE workspace = ? AND source_id = ? AND target_id = ? AND kind = ?
                """,
                (workspace, source_id, target_id, kind.value),
            ).fetchone()
        assert row is not None
        return _edge(row)

    def neighbors(self, workspace: str, node_ids: list[str]) -> list[SkillEdge]:
        if not node_ids:
            return []
        placeholders = ",".join("?" for _ in node_ids)
        params: list[str] = [workspace, *node_ids, *node_ids]
        with self.database.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM skill_edges
                WHERE workspace = ?
                  AND (source_id IN ({placeholders}) OR target_id IN ({placeholders}))
                ORDER BY weight DESC, id
                """,
                tuple(params),
            ).fetchall()
        return [_edge(row) for row in rows]


    def record_outcome(self, outcome: SkillOutcome) -> bool:
        """Apply one observed run outcome atomically, exactly once."""
        now = datetime.now(UTC).isoformat()
        delta = 0.10 if outcome.success else -0.15
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO skill_outcomes(id, workspace, run_id, skill_id, success, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace, run_id, skill_id) DO NOTHING
                """,
                (
                    outcome.id,
                    outcome.workspace,
                    outcome.run_id,
                    outcome.skill_id,
                    int(outcome.success),
                    now,
                ),
            )
            if (cursor.rowcount or 0) == 0:
                return False
            edges = connection.execute(
                """
                SELECT id, weight, success_count, failure_count FROM skill_edges
                WHERE workspace = ? AND (source_id = ? OR target_id = ?)
                """,
                (outcome.workspace, outcome.skill_id, outcome.skill_id),
            ).fetchall()
            for edge in edges:
                weight = min(1.0, max(0.0, float(edge["weight"]) + delta))
                connection.execute(
                    """
                    UPDATE skill_edges
                    SET weight = ?, success_count = ?, failure_count = ?,
                        last_used_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        weight,
                        int(edge["success_count"]) + int(outcome.success),
                        int(edge["failure_count"]) + int(not outcome.success),
                        now,
                        now,
                        edge["id"],
                    ),
                )
        return True


def _node(row: object) -> SkillNode:
    data = dict(row)  # type: ignore[call-overload]
    return SkillNode(
        id=data["id"],
        workspace=data["workspace"],
        status=LearnedSkillStatus(data["status"]),
        evidence=tuple(json.loads(data["evidence"])),
        updated_at=datetime.fromisoformat(data["updated_at"]),
    )


def _edge(row: object) -> SkillEdge:
    data = dict(row)  # type: ignore[call-overload]
    return SkillEdge(
        id=data["id"],
        workspace=data["workspace"],
        source_id=data["source_id"],
        target_id=data["target_id"],
        kind=SkillEdgeKind(data["kind"]),
        weight=float(data["weight"]),
        success_count=int(data["success_count"]),
        failure_count=int(data["failure_count"]),
        last_used_at=(
            datetime.fromisoformat(data["last_used_at"]) if data["last_used_at"] else None
        ),
        updated_at=datetime.fromisoformat(data["updated_at"]),
    )
