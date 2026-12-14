"""Operation-owned source staging for networkless Clang analysis."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import uuid4

from samurai_ai.domain.execution import ToolValidationError
from samurai_ai.domain.kernel import Artifact, ArtifactError, ArtifactKind
from samurai_ai.domain.source_analysis import SourceLanguage
from samurai_ai.services.kernel import KernelService

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_SOURCE_BYTES = 8 * 1024 * 1024
MAX_RESULT_BYTES = 2 * 1024 * 1024
_C_SUFFIXES = frozenset({".c", ".h"})
_CPP_SUFFIXES = frozenset({".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"})


@dataclass(frozen=True)
class SourceAnalysisWorkspace:
    operation_id: str
    id: str
    root: Path
    input_dir: Path
    output_dir: Path
    manifest_path: Path


class SourceAnalysisArtifactStore:
    def __init__(self, kernel: KernelService) -> None:
        self.kernel = kernel
        self.database_root = kernel.kernel.database.path.parent

    def load(
        self, operation_id: str, artifact_id: str, language: SourceLanguage, path: str
    ) -> tuple[Artifact, bytes]:
        logical = self.logical_path(path, language)
        try:
            artifact, data = self.kernel.read_artifact(
                operation_id, artifact_id, max_bytes=MAX_SOURCE_BYTES
            )
        except ArtifactError as exc:
            raise ToolValidationError(f"source analysis input is invalid: {exc}") from exc
        if artifact.kind is not ArtifactKind.FILE:
            raise ToolValidationError("source analysis inputs must be FILE artifacts")
        if not data:
            raise ToolValidationError("source analysis input cannot be empty")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolValidationError("source analysis requires UTF-8 source") from exc
        if PurePosixPath(logical).suffix.lower() not in (
            _CPP_SUFFIXES if language is SourceLanguage.CPP else _C_SUFFIXES
        ):
            raise ToolValidationError("source path suffix does not match the language")
        return artifact, data

    def load_patch(self, operation_id: str, artifact_id: str) -> tuple[Artifact, bytes]:
        try:
            artifact, data = self.kernel.read_artifact(
                operation_id, artifact_id, max_bytes=MAX_SOURCE_BYTES
            )
        except ArtifactError as exc:
            raise ToolValidationError(f"patch artifact is invalid: {exc}") from exc
        if artifact.kind is not ArtifactKind.FILE or not data:
            raise ToolValidationError("patch must be a non-empty FILE artifact")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolValidationError("patch analysis requires UTF-8 input") from exc
        return artifact, data

    @staticmethod
    def logical_path(path: str, language: SourceLanguage | None = None) -> str:
        pure = PurePosixPath(path)
        if (
            pure.is_absolute()
            or ".." in pure.parts
            or not pure.parts
            or any(not part or part == "." for part in pure.parts)
            or len(path) > 200
            or "\\" in path
            or "//" in path
            or "\x00" in path
        ):
            raise ToolValidationError("source logical path is not controlled")
        if language is not None and pure.suffix.lower() not in (
            _CPP_SUFFIXES if language is SourceLanguage.CPP else _C_SUFFIXES
        ):
            raise ToolValidationError("source path suffix does not match the language")
        return pure.as_posix()

    def create_workspace(self, operation_id: str) -> SourceAnalysisWorkspace:
        workspace_id = f"saw_{uuid4().hex[:24]}"
        root = self.database_root / "source-analysis-workspaces" / operation_id / workspace_id
        input_dir = root / "input"
        output_dir = root / "output"
        input_dir.mkdir(parents=True, mode=0o700)
        output_dir.mkdir(mode=0o700)
        root.chmod(0o700)
        if os.getuid() == 0:
            for path in (root, input_dir, output_dir):
                os.chown(path, 65534, 65534)
        workspace = SourceAnalysisWorkspace(
            operation_id=operation_id,
            id=workspace_id,
            root=root,
            input_dir=input_dir,
            output_dir=output_dir,
            manifest_path=root / "analysis.json",
        )
        self.write_manifest(
            workspace,
            {
                "source_analysis_schema": 1,
                "workspace_id": workspace_id,
                "operation_id": operation_id,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
        return workspace

    def stage(self, workspace: SourceAnalysisWorkspace, relative: str, data: bytes) -> Path:
        pure = PurePosixPath(relative)
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            raise ToolValidationError("source workspace path is not controlled")
        path = workspace.input_dir.joinpath(*pure.parts)
        if not path.resolve().is_relative_to(workspace.input_dir.resolve()):
            raise ToolValidationError("source workspace path escapes its root")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.getuid() == 0:
            owner = path.parent
            while owner != workspace.input_dir and owner.is_relative_to(workspace.input_dir):
                os.chown(owner, 65534, 65534)
                owner = owner.parent
        path.write_bytes(data)
        path.chmod(0o600)
        if os.getuid() == 0:
            os.chown(path, 65534, 65534)
        return path

    @staticmethod
    def read(path: Path, *, max_bytes: int = MAX_RESULT_BYTES) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise ToolValidationError("source analysis output is missing or not regular")
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ToolValidationError("source analysis output exceeds its size limit")
        return data

    @staticmethod
    def write_manifest(workspace: SourceAnalysisWorkspace, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode()
        if len(encoded) > MAX_RESULT_BYTES:
            raise ToolValidationError("source analysis manifest exceeds its size limit")
        temporary = workspace.root / ".analysis.json.tmp"
        temporary.write_bytes(encoded)
        os.replace(temporary, workspace.manifest_path)

    @staticmethod
    def cleanup(workspace: SourceAnalysisWorkspace) -> None:
        import shutil

        for path in (workspace.input_dir, workspace.output_dir):
            if path.is_dir():
                shutil.rmtree(path)


__all__ = [
    "MAX_RESULT_BYTES",
    "MAX_SOURCE_BYTES",
    "MAX_TOTAL_SOURCE_BYTES",
    "SourceAnalysisArtifactStore",
    "SourceAnalysisWorkspace",
]
