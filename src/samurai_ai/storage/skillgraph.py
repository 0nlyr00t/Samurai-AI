from __future__ import annotations

import json
from datetime import UTC, datetime

from samurai_ai.domain.learned_skills import LearnedSkill, LearnedSkillStatus
from samurai_ai.domain.skillgraph import SkillEdge, SkillEdgeKind, SkillNode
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
