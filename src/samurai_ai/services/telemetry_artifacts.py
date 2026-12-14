"""Bounded operation-owned artifact input for offline telemetry correlation."""

from __future__ import annotations

from dataclasses import dataclass

from samurai_ai.domain.evidence import artifact_is_bound
from samurai_ai.domain.kernel import Artifact, ArtifactError, ArtifactKind
from samurai_ai.services.kernel import KernelService

MAX_TELEMETRY_ARTIFACT_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class TelemetryDocument:
    artifact: Artifact
    data: bytes | None
    oversized: bool


class TelemetryArtifactStore:
    def __init__(self, kernel: KernelService) -> None:
        self.kernel = kernel

    def read(self, operation_id: str, artifact_id: str) -> TelemetryDocument:
        artifact = self.kernel.kernel.get_artifact(artifact_id)
        if (
            artifact is None
            or artifact.operation_id != operation_id
            or artifact.kind is not ArtifactKind.FILE
            or not artifact_is_bound(artifact)
        ):
            raise ArtifactError("telemetry input must be a bound operation-owned FILE artifact")
        if artifact.size_bytes > MAX_TELEMETRY_ARTIFACT_BYTES:
            return TelemetryDocument(artifact=artifact, data=None, oversized=True)
        artifact, data = self.kernel.read_artifact(
            operation_id,
            artifact_id,
            max_bytes=MAX_TELEMETRY_ARTIFACT_BYTES,
        )
        return TelemetryDocument(artifact=artifact, data=data, oversized=False)


__all__ = ["MAX_TELEMETRY_ARTIFACT_BYTES", "TelemetryArtifactStore", "TelemetryDocument"]
