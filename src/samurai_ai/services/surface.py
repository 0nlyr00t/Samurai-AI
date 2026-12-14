"""Projection of typed observations into a revisioned SurfaceGraph."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.observations import Observation, ObservationKind
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.surface import (
    SurfaceEdge,
    SurfaceEdgeKind,
    SurfaceKind,
    SurfaceNode,
    SurfaceStatus,
    VersionConfidence,
    canonical_endpoint,
    surface_edge_id,
    surface_node_id,
)
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.surface import SurfaceRepository

_FIELD = r"(?:^|\s){name}=([^\s]+)"


class SurfaceError(ValueError):
    pass


class SurfaceService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        repository: SurfaceRepository,
        observations: ObservationRepository,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.repository = repository
        self.observations = observations
        self.evidence = EvidenceResolver(operations, kernel)

    def apply_observation(self, observation: Observation) -> tuple[SurfaceNode, ...]:
        self.operations.get(observation.operation_id)
        persisted = self.observations.get(observation.id, operation_id=observation.operation_id)
        if persisted != observation:
            raise SurfaceError("surface projection requires the persisted immutable observation")
        nodes: list[SurfaceNode] = []
        edges: list[SurfaceEdge] = []
        if observation.kind is ObservationKind.HOST:
            host = _field(observation.value, "host")
            if host:
                nodes.append(self._host(observation.operation_id, host, _sources(observation)))
        elif observation.kind is ObservationKind.SERVICE:
            nodes, edges = self._service_projection(observation)
        elif observation.kind is ObservationKind.ENDPOINT:
            url = _field(observation.value, "url")
            if url:
                nodes, edges = self._endpoint_projection(
                    observation.operation_id, url, _sources(observation)
                )
        elif observation.kind is ObservationKind.VERSION:
            nodes, edges = self._technology_projection(observation)
        else:
            return ()
        if not nodes:
            return ()
        with self.operations.repository.database.transaction():
            persisted_nodes = [self._upsert_node(node) for node in _unique_nodes(nodes)]
            for edge in _unique_edges(edges):
                self._upsert_edge(edge)
        return tuple(persisted_nodes)

    def ingest_node(self, node: SurfaceNode) -> SurfaceNode:
        """Explicit typed ingestion for identity/session/privilege and fixtures."""
        self.operations.get(node.operation_id)
        self._validate_sources(node.operation_id, node.observation_ids, node.evidence_refs)
        with self.operations.repository.database.transaction():
            return self._upsert_node(node)

    def connect(self, edge: SurfaceEdge) -> SurfaceEdge:
        self.operations.get(edge.operation_id)
        self._validate_sources(edge.operation_id, edge.observation_ids, edge.evidence_refs)
        with self.operations.repository.database.transaction():
            return self._upsert_edge(edge)

    def invalidate(self, operation_id: str, source_id: str, reason: str) -> int:
        self.operations.get(operation_id)
        if not source_id.strip() or not reason.strip():
            raise SurfaceError("surface invalidation requires a source and reason")
        changed = 0
        with self.operations.repository.database.transaction():
            pending = [source_id]
            seen: set[str] = set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                self.repository.invalidate(operation_id, current, reason.strip()[:500])
                observation = self.observations.get(current, operation_id=operation_id)
                if observation is not None:
                    pending.extend(observation.artifact_ids)
                for candidate in self.observations.for_operation(operation_id):
                    if current in candidate.artifact_ids:
                        pending.append(candidate.id)
            for node in self.repository.nodes(operation_id):
                if source_id in node.observation_ids or source_id in {
                    ref.id for ref in node.evidence_refs
                }:
                    self._upsert_node(node)
                    changed += 1
            for edge in self.repository.edges(operation_id):
                if source_id in edge.observation_ids or source_id in {
                    ref.id for ref in edge.evidence_refs
                }:
                    self._upsert_edge(edge)
                    changed += 1
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="surface.source-invalidated",
                    payload={"source_id": source_id, "reason": reason.strip()[:500]},
                )
            )
        return changed

    def rebuild(self, operation_id: str) -> int:
        self.operations.get(operation_id)
        count = 0
        for observation in self.observations.for_operation(operation_id):
            count += len(self.apply_observation(observation))
        return count

    def _validate_sources(
        self,
        operation_id: str,
        observation_ids: tuple[str, ...],
        evidence_refs: tuple[EvidenceRef, ...],
    ) -> None:
        for observation_id in observation_ids:
            if self.observations.get(observation_id, operation_id=operation_id) is None:
                raise SurfaceError("surface observation provenance is missing or foreign")
        for ref in evidence_refs:
            try:
                self.evidence.resolve(ref, operation_id=operation_id)
            except ValueError as exc:
                raise SurfaceError("surface evidence provenance is invalid") from exc

    def _upsert_node(self, draft: SurfaceNode) -> SurfaceNode:
        invalid = self.repository.invalidations(draft.operation_id)
        observations, refs = _valid_sources(draft, invalid)
        draft = draft.model_copy(
            update={
                "status": (SurfaceStatus.CURRENT if observations or refs else SurfaceStatus.STALE),
            }
        )
        existing = self.repository.node_by_key(
            draft.operation_id, f"{draft.kind.value}:{draft.key}"
        )
        if existing is not None:
            merged = existing.model_copy(
                update={
                    "label": draft.label,
                    "attributes": draft.attributes,
                    "version": draft.version,
                    "version_confidence": draft.version_confidence,
                    "observation_ids": tuple(
                        sorted(set(existing.observation_ids) | set(draft.observation_ids))
                    ),
                    "evidence_refs": _merge_refs(existing.evidence_refs, draft.evidence_refs),
                }
            )
            valid_observations, valid_refs = _valid_sources(merged, invalid)
            merged = merged.model_copy(
                update={
                    "status": (
                        SurfaceStatus.CURRENT
                        if valid_observations or valid_refs
                        else SurfaceStatus.STALE
                    )
                }
            )
            if _same_node(existing, merged):
                return existing
            draft = merged.model_copy(
                update={
                    "revision": existing.revision + 1,
                    "created_at": existing.created_at,
                    "updated_at": datetime.now(UTC),
                }
            )
            self.repository.save_node(draft, expected_revision=existing.revision)
        else:
            self.repository.save_node(draft)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=draft.operation_id,
                event_type="surface.node-upserted",
                payload={
                    "node_id": draft.id,
                    "kind": draft.kind.value,
                    "revision": draft.revision,
                    "status": draft.status.value,
                    "observation_ids": list(draft.observation_ids),
                    "evidence_refs": [ref.model_dump(mode="json") for ref in draft.evidence_refs],
                },
            )
        )
        return draft

    def _upsert_edge(self, draft: SurfaceEdge) -> SurfaceEdge:
        for node_id in (draft.source_id, draft.target_id):
            if self.repository.get_node(draft.operation_id, node_id) is None:
                raise SurfaceError("surface edge endpoint is missing or foreign")
        invalid = self.repository.invalidations(draft.operation_id)
        observations, refs = _valid_sources(draft, invalid)
        draft = draft.model_copy(
            update={
                "status": (SurfaceStatus.CURRENT if observations or refs else SurfaceStatus.STALE),
            }
        )
        key = f"{draft.kind.value}:{draft.source_id}:{draft.target_id}"
        existing = self.repository.edge_by_key(draft.operation_id, key)
        if existing is not None:
            merged = existing.model_copy(
                update={
                    "observation_ids": tuple(
                        sorted(set(existing.observation_ids) | set(draft.observation_ids))
                    ),
                    "evidence_refs": _merge_refs(existing.evidence_refs, draft.evidence_refs),
                }
            )
            valid_observations, valid_refs = _valid_sources(merged, invalid)
            merged = merged.model_copy(
                update={
                    "status": (
                        SurfaceStatus.CURRENT
                        if valid_observations or valid_refs
                        else SurfaceStatus.STALE
                    )
                }
            )
            if _same_edge(existing, merged):
                return existing
            draft = merged.model_copy(
                update={
                    "revision": existing.revision + 1,
                    "created_at": existing.created_at,
                    "updated_at": datetime.now(UTC),
                }
            )
            self.repository.save_edge(draft, expected_revision=existing.revision)
        else:
            self.repository.save_edge(draft)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=draft.operation_id,
                event_type="surface.edge-upserted",
                payload={
                    "edge_id": draft.id,
                    "kind": draft.kind.value,
                    "source_id": draft.source_id,
                    "target_id": draft.target_id,
                    "revision": draft.revision,
                    "status": draft.status.value,
                },
            )
        )
        return draft

    def _host(
        self,
        operation_id: str,
        host: str,
        sources: tuple[tuple[str, ...], tuple[EvidenceRef, ...]],
    ) -> SurfaceNode:
        normalized = host.strip().casefold()
        return SurfaceNode(
            id=surface_node_id(operation_id, SurfaceKind.HOST, normalized),
            operation_id=operation_id,
            kind=SurfaceKind.HOST,
            key=normalized,
            label=normalized,
            attributes={"host": normalized},
            observation_ids=sources[0],
            evidence_refs=sources[1],
        )

    def _service_projection(
        self, observation: Observation
    ) -> tuple[list[SurfaceNode], list[SurfaceEdge]]:
        scheme = _field(observation.value, "service") or "unknown"
        asset = next((item for item in observation.asset_refs if _host_of(item)), "")
        host = _host_of(asset)
        if not host:
            return [], []
        try:
            url_port = urlsplit(asset).port
        except ValueError:
            url_port = None
        raw_port = _field(observation.value, "port")
        port = int(raw_port) if raw_port and raw_port.isdigit() else url_port
        if port is None:
            port = 443 if scheme == "https" else 80 if scheme == "http" else 0
        return self._service(observation.operation_id, host, scheme, port, _sources(observation))

    def _service(
        self,
        operation_id: str,
        host: str,
        scheme: str,
        port: int,
        sources: tuple[tuple[str, ...], tuple[EvidenceRef, ...]],
    ) -> tuple[list[SurfaceNode], list[SurfaceEdge]]:
        host_node = self._host(operation_id, host, sources)
        key = f"{scheme.casefold()}://{host.casefold()}:{port}"
        service = SurfaceNode(
            id=surface_node_id(operation_id, SurfaceKind.SERVICE, key),
            operation_id=operation_id,
            kind=SurfaceKind.SERVICE,
            key=key,
            label=key,
            attributes={"host": host.casefold(), "scheme": scheme.casefold(), "port": port},
            observation_ids=sources[0],
            evidence_refs=sources[1],
        )
        edge = self._edge(operation_id, SurfaceEdgeKind.EXPOSES, host_node, service, sources)
        return [host_node, service], [edge]

    def _endpoint_projection(
        self,
        operation_id: str,
        url: str,
        sources: tuple[tuple[str, ...], tuple[EvidenceRef, ...]],
    ) -> tuple[list[SurfaceNode], list[SurfaceEdge]]:
        try:
            normalized = canonical_endpoint(url)
        except ValueError as exc:
            raise SurfaceError(str(exc)) from exc
        parsed = urlsplit(normalized)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = (parsed.hostname or "").casefold()
        service_nodes, edges = self._service(operation_id, host, parsed.scheme, port, sources)
        service = next(node for node in service_nodes if node.kind is SurfaceKind.SERVICE)
        endpoint = SurfaceNode(
            id=surface_node_id(operation_id, SurfaceKind.ENDPOINT, normalized),
            operation_id=operation_id,
            kind=SurfaceKind.ENDPOINT,
            key=normalized,
            label=normalized,
            attributes={"url": normalized, "host": host, "port": port},
            observation_ids=sources[0],
            evidence_refs=sources[1],
        )
        edges.append(self._edge(operation_id, SurfaceEdgeKind.CONTAINS, service, endpoint, sources))
        return [*service_nodes, endpoint], edges

    def _technology_projection(
        self, observation: Observation
    ) -> tuple[list[SurfaceNode], list[SurfaceEdge]]:
        raw = observation.value.partition("technology=")[2].strip()
        if not raw:
            return [], []
        explicit_version = _field(observation.value, "version")
        if explicit_version:
            raw = re.sub(r"\s+version=[^\s]+.*$", "", raw).strip()
        if not raw:
            return [], []
        confidence = VersionConfidence.UNKNOWN
        if explicit_version:
            confidence = (
                VersionConfidence.EXACT
                if observation.confidence >= 0.99
                else VersionConfidence.INFERRED
            )
        key = f"{raw.casefold()}@{explicit_version or 'unknown'}"
        nodes: list[SurfaceNode] = []
        edges: list[SurfaceEdge] = []
        parent_url = next(
            (
                item
                for item in observation.asset_refs
                if urlsplit(item).scheme in ("http", "https") and urlsplit(item).hostname
            ),
            "",
        )
        sources = _sources(observation)
        if parent_url:
            nodes, edges = self._endpoint_projection(observation.operation_id, parent_url, sources)
        technology = SurfaceNode(
            id=surface_node_id(observation.operation_id, SurfaceKind.TECHNOLOGY, key),
            operation_id=observation.operation_id,
            kind=SurfaceKind.TECHNOLOGY,
            key=key,
            label=raw if not explicit_version else f"{raw}@{explicit_version}",
            attributes={"technology": raw, "asset": parent_url},
            observation_ids=sources[0],
            evidence_refs=sources[1],
            version=explicit_version,
            version_confidence=confidence,
        )
        nodes.append(technology)
        endpoint = next((node for node in nodes if node.kind is SurfaceKind.ENDPOINT), None)
        if endpoint is not None:
            edges.append(
                self._edge(
                    observation.operation_id,
                    SurfaceEdgeKind.CONTAINS,
                    endpoint,
                    technology,
                    sources,
                )
            )
        return nodes, edges

    @staticmethod
    def _edge(
        operation_id: str,
        kind: SurfaceEdgeKind,
        source: SurfaceNode,
        target: SurfaceNode,
        sources: tuple[tuple[str, ...], tuple[EvidenceRef, ...]],
    ) -> SurfaceEdge:
        return SurfaceEdge(
            id=surface_edge_id(operation_id, kind, source.id, target.id),
            operation_id=operation_id,
            kind=kind,
            source_id=source.id,
            target_id=target.id,
            observation_ids=sources[0],
            evidence_refs=sources[1],
        )


def _field(value: str, name: str) -> str:
    match = re.search(_FIELD.format(name=re.escape(name)), value)
    return match.group(1).strip() if match else ""


def _host_of(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme and parsed.hostname:
            return parsed.hostname.casefold()
    except ValueError:
        return ""
    return value.strip().casefold() if value and "/" not in value and " " not in value else ""


def _sources(
    observation: Observation,
) -> tuple[tuple[str, ...], tuple[EvidenceRef, ...]]:
    refs = tuple(
        EvidenceRef(kind=EvidenceKind.ARTIFACT, id=artifact_id, role=EvidenceRole.SUPPORTING)
        for artifact_id in observation.artifact_ids
    )
    return (observation.id,), refs


def _valid_sources(
    item: SurfaceNode | SurfaceEdge, invalid: frozenset[str]
) -> tuple[tuple[str, ...], tuple[EvidenceRef, ...]]:
    observations = tuple(source for source in item.observation_ids if source not in invalid)
    refs = tuple(ref for ref in item.evidence_refs if ref.id not in invalid)
    return observations, refs


def _merge_refs(
    existing: tuple[EvidenceRef, ...], new: tuple[EvidenceRef, ...]
) -> tuple[EvidenceRef, ...]:
    return tuple(sorted(set(existing) | set(new), key=lambda ref: ref.model_dump_json()))


def _same_node(existing: SurfaceNode, merged: SurfaceNode) -> bool:
    ignored = {"revision", "created_at", "updated_at"}
    return existing.model_dump(exclude=ignored) == merged.model_dump(exclude=ignored)


def _same_edge(existing: SurfaceEdge, merged: SurfaceEdge) -> bool:
    ignored = {"revision", "created_at", "updated_at"}
    return existing.model_dump(exclude=ignored) == merged.model_dump(exclude=ignored)


def _unique_nodes(nodes: list[SurfaceNode]) -> list[SurfaceNode]:
    return list({node.id: node for node in nodes}.values())


def _unique_edges(edges: list[SurfaceEdge]) -> list[SurfaceEdge]:
    return list({edge.id: edge for edge in edges}.values())


__all__ = ["SurfaceError", "SurfaceService"]
