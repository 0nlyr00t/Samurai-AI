"""Current SurfaceGraph projections with immutable revision history."""

from __future__ import annotations

from samurai_ai.domain.surface import SurfaceEdge, SurfaceNode
from samurai_ai.storage.database import Database


class SurfaceConflictError(RuntimeError):
    pass


class SurfaceRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def get_node(self, operation_id: str, node_id: str) -> SurfaceNode | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM surface_nodes WHERE operation_id = ? AND id = ?",
                (operation_id, node_id),
            ).fetchone()
        return SurfaceNode.model_validate_json(row["data"]) if row else None

    def node_by_key(self, operation_id: str, key: str) -> SurfaceNode | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM surface_nodes WHERE operation_id = ? AND stable_key = ?",
                (operation_id, key),
            ).fetchone()
        return SurfaceNode.model_validate_json(row["data"]) if row else None

    def nodes(self, operation_id: str) -> list[SurfaceNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM surface_nodes WHERE operation_id = ? ORDER BY kind, id",
                (operation_id,),
            ).fetchall()
        return [SurfaceNode.model_validate_json(row["data"]) for row in rows]

    def node_revisions(self, operation_id: str, node_id: str) -> list[SurfaceNode]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT r.data FROM surface_node_revisions r
                JOIN surface_nodes n ON n.id = r.node_id
                WHERE n.operation_id = ? AND r.node_id = ?
                ORDER BY r.revision
                """,
                (operation_id, node_id),
            ).fetchall()
        return [SurfaceNode.model_validate_json(row["data"]) for row in rows]

    def save_node(self, node: SurfaceNode, *, expected_revision: int = 0) -> None:
        with self.database.transaction() as connection:
            if expected_revision == 0:
                connection.execute(
                    """
                    INSERT INTO surface_nodes(
                        id, operation_id, stable_key, kind, status, revision, data, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    self._node_values(node),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE surface_nodes
                    SET kind = ?, status = ?, revision = ?, data = ?, updated_at = ?
                    WHERE id = ? AND operation_id = ? AND stable_key = ? AND revision = ?
                    """,
                    (
                        node.kind.value,
                        node.status.value,
                        node.revision,
                        node.model_dump_json(),
                        node.updated_at.isoformat(),
                        node.id,
                        node.operation_id,
                        f"{node.kind.value}:{node.key}",
                        expected_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    raise SurfaceConflictError(f"surface node {node.id} changed concurrently")
            connection.execute(
                """
                INSERT INTO surface_node_revisions(node_id, revision, data, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    node.id,
                    node.revision,
                    node.model_dump_json(),
                    node.updated_at.isoformat(),
                ),
            )

    def get_edge(self, operation_id: str, edge_id: str) -> SurfaceEdge | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM surface_edges WHERE operation_id = ? AND id = ?",
                (operation_id, edge_id),
            ).fetchone()
        return SurfaceEdge.model_validate_json(row["data"]) if row else None

    def edge_by_key(self, operation_id: str, key: str) -> SurfaceEdge | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM surface_edges WHERE operation_id = ? AND stable_key = ?",
                (operation_id, key),
            ).fetchone()
        return SurfaceEdge.model_validate_json(row["data"]) if row else None

    def edges(self, operation_id: str) -> list[SurfaceEdge]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT data FROM surface_edges WHERE operation_id = ? ORDER BY kind, id",
                (operation_id,),
            ).fetchall()
        return [SurfaceEdge.model_validate_json(row["data"]) for row in rows]

    def edge_revisions(self, operation_id: str, edge_id: str) -> list[SurfaceEdge]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT r.data FROM surface_edge_revisions r
                JOIN surface_edges e ON e.id = r.edge_id
                WHERE e.operation_id = ? AND r.edge_id = ?
                ORDER BY r.revision
                """,
                (operation_id, edge_id),
            ).fetchall()
        return [SurfaceEdge.model_validate_json(row["data"]) for row in rows]

    def save_edge(self, edge: SurfaceEdge, *, expected_revision: int = 0) -> None:
        key = f"{edge.kind.value}:{edge.source_id}:{edge.target_id}"
        with self.database.transaction() as connection:
            if expected_revision == 0:
                connection.execute(
                    """
                    INSERT INTO surface_edges(
                        id, operation_id, stable_key, kind, status, revision, data, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edge.id,
                        edge.operation_id,
                        key,
                        edge.kind.value,
                        edge.status.value,
                        edge.revision,
                        edge.model_dump_json(),
                        edge.updated_at.isoformat(),
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE surface_edges
                    SET status = ?, revision = ?, data = ?, updated_at = ?
                    WHERE id = ? AND operation_id = ? AND stable_key = ? AND revision = ?
                    """,
                    (
                        edge.status.value,
                        edge.revision,
                        edge.model_dump_json(),
                        edge.updated_at.isoformat(),
                        edge.id,
                        edge.operation_id,
                        key,
                        expected_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    raise SurfaceConflictError(f"surface edge {edge.id} changed concurrently")
            connection.execute(
                """
                INSERT INTO surface_edge_revisions(edge_id, revision, data, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    edge.id,
                    edge.revision,
                    edge.model_dump_json(),
                    edge.updated_at.isoformat(),
                ),
            )

    def invalidate(self, operation_id: str, source_id: str, reason: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO surface_invalidations(operation_id, source_id, reason)
                VALUES (?, ?, ?)
                """,
                (operation_id, source_id, reason),
            )

    def invalidations(self, operation_id: str) -> frozenset[str]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT source_id FROM surface_invalidations WHERE operation_id = ?",
                (operation_id,),
            ).fetchall()
        return frozenset(row["source_id"] for row in rows)

    @staticmethod
    def _node_values(node: SurfaceNode) -> tuple[object, ...]:
        return (
            node.id,
            node.operation_id,
            f"{node.kind.value}:{node.key}",
            node.kind.value,
            node.status.value,
            node.revision,
            node.model_dump_json(),
            node.updated_at.isoformat(),
        )


__all__ = ["SurfaceConflictError", "SurfaceRepository"]
