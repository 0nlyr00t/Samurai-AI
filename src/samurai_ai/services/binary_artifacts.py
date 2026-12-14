"""Controlled workspaces and immutable artifact validation for binary fuzzing."""

from __future__ import annotations

import io
import json
import os
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from samurai_ai.domain.binary_fuzzing import BinaryFuzzEngine, BinaryFuzzLanguage
from samurai_ai.domain.execution import ExternalOutcome, ToolRunStatus, ToolValidationError
from samurai_ai.domain.kernel import Artifact, ArtifactError, ArtifactKind
from samurai_ai.services.kernel import KernelService
from samurai_ai.storage.execution import ToolRunRepository

_WORKSPACE_ID = re.compile(r"bfw_[a-f0-9]{24}\Z")
_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_MAX_SEED_BYTES = 1024 * 1024
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_OUTPUT_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class BinaryFuzzWorkspace:
    operation_id: str
    id: str
    root: Path
    input_dir: Path
    output_dir: Path
    manifest_path: Path


class BinaryFuzzArtifactStore:
    def __init__(self, kernel: KernelService, runs: ToolRunRepository) -> None:
        self.kernel = kernel
        self.runs = runs
        self.database_root = kernel.kernel.database.path.parent

    def load_input(
        self, operation_id: str, artifact_id: str, *, seed: bool = False
    ) -> tuple[Artifact, bytes]:
        try:
            artifact, data = self.kernel.read_artifact(
                operation_id,
                artifact_id,
                max_bytes=_MAX_SEED_BYTES if seed else _MAX_SOURCE_BYTES,
            )
        except ArtifactError as exc:
            raise ToolValidationError(f"binary fuzz input artifact is invalid: {exc}") from exc
        if artifact.kind is not ArtifactKind.FILE:
            raise ToolValidationError("binary fuzz inputs must be FILE artifacts")
        return artifact, data

    def load_build(self, operation_id: str, artifact_id: str) -> tuple[Artifact, bytes]:
        artifact, data = self.load_input(operation_id, artifact_id)
        metadata = artifact.metadata
        run = self.runs.get_run(artifact.source_run_id or "")
        if (
            metadata.get("binary_fuzz_schema") != 1
            or metadata.get("stage") != "build"
            or metadata.get("output_sha256") != artifact.sha256
            or metadata.get("build_fingerprint") is None
            or metadata.get("engine") not in tuple(item.value for item in BinaryFuzzEngine)
            or metadata.get("language") not in tuple(item.value for item in BinaryFuzzLanguage)
            or run is None
            or run.operation_id != operation_id
            or run.tool_id != "binary.fuzz"
            or run.status is not ToolRunStatus.COMPLETED
            or run.exit_code != 0
            or run.external_outcome is not ExternalOutcome.OBSERVED
        ):
            raise ToolValidationError("artifact is not a successful governed binary fuzz build")
        return artifact, data

    def create_workspace(self, operation_id: str) -> BinaryFuzzWorkspace:
        workspace_id = f"bfw_{uuid4().hex[:24]}"
        root = self.database_root / "binary-fuzz-workspaces" / operation_id / workspace_id
        input_dir = root / "input"
        output_dir = root / "output"
        input_dir.mkdir(parents=True, mode=0o700)
        output_dir.mkdir(mode=0o700)
        root.chmod(0o700)
        if os.getuid() == 0:
            for path in (root, input_dir, output_dir):
                os.chown(path, 65534, 65534)
        workspace = BinaryFuzzWorkspace(
            operation_id=operation_id,
            id=workspace_id,
            root=root,
            input_dir=input_dir,
            output_dir=output_dir,
            manifest_path=root / "job.json",
        )
        self.write_manifest(
            workspace,
            {
                "binary_fuzz_schema": 1,
                "workspace_id": workspace_id,
                "operation_id": operation_id,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
        return workspace

    def stage(self, workspace: BinaryFuzzWorkspace, relative: str, data: bytes) -> Path:
        path = self._controlled_path(workspace.input_dir, relative)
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

    def stage_build(self, workspace: BinaryFuzzWorkspace, artifact: Artifact, data: bytes) -> Path:
        path = self._controlled_path(workspace.output_dir, "target")
        path.write_bytes(data)
        path.chmod(0o700)
        if os.getuid() == 0:
            os.chown(path, 65534, 65534)
        return path

    def read(self, path: Path, *, max_bytes: int = _MAX_OUTPUT_BYTES) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise ToolValidationError("binary fuzz output is missing or not a regular file")
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ToolValidationError("binary fuzz output exceeds its size limit")
        return data

    def write_manifest(self, workspace: BinaryFuzzWorkspace, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode()
        if len(encoded) > _MAX_MANIFEST_BYTES:
            raise ToolValidationError("binary fuzz manifest exceeds its size limit")
        temporary = workspace.root / ".job.json.tmp"
        temporary.write_bytes(encoded)
        os.replace(temporary, workspace.manifest_path)

    def corpus_snapshot(
        self,
        root: Path,
        *,
        max_files: int,
        max_bytes: int,
        max_input_bytes: int = _MAX_SEED_BYTES,
    ) -> bytes:
        files = self._regular_files(root, max_files=max_files, max_bytes=max_bytes)
        if any(path.stat().st_size > max_input_bytes for path in files):
            raise ToolValidationError("binary fuzz corpus entry exceeds max_input_bytes")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                relative = path.relative_to(root).as_posix()
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                archive.writestr(info, self.read(path, max_bytes=max_bytes))
        data = buffer.getvalue()
        if len(data) > max_bytes:
            raise ToolValidationError("binary fuzz corpus snapshot exceeds its size limit")
        return data

    def restore_corpus(
        self,
        workspace: BinaryFuzzWorkspace,
        data: bytes,
        *,
        max_files: int,
        max_bytes: int,
        max_input_bytes: int = _MAX_SEED_BYTES,
    ) -> None:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, ValueError) as exc:
            raise ToolValidationError("binary fuzz corpus snapshot is invalid") from exc
        with archive:
            entries = [item for item in archive.infolist() if not item.is_dir()]
            if len(entries) > max_files or sum(item.file_size for item in entries) > max_bytes:
                raise ToolValidationError("binary fuzz corpus snapshot exceeds its bounds")
            actual_bytes = 0
            for item in entries:
                if item.file_size > max_input_bytes:
                    raise ToolValidationError("binary fuzz corpus entry exceeds max_input_bytes")
                path = PurePosixPath(item.filename)
                if path.is_absolute() or ".." in path.parts or not path.parts:
                    raise ToolValidationError("binary fuzz corpus contains an unsafe path")
                content = archive.read(item)
                if len(content) > max_input_bytes:
                    raise ToolValidationError("binary fuzz corpus content exceeds max_input_bytes")
                actual_bytes += len(content)
                if actual_bytes > max_bytes:
                    raise ToolValidationError("binary fuzz corpus content exceeds its byte limit")
                self.stage(workspace, f"corpus/{path.as_posix()}", content)

    @staticmethod
    def _regular_files(root: Path, *, max_files: int, max_bytes: int) -> list[Path]:
        if not root.is_dir():
            return []
        files: list[Path] = []
        for directory, names, filenames in os.walk(root, followlinks=False):
            names[:] = sorted(name for name in names if not (Path(directory) / name).is_symlink())
            for name in sorted(filenames):
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    continue
                files.append(path)
                if len(files) > max_files:
                    raise ToolValidationError("binary fuzz output has too many files")
        total = 0
        for path in files:
            if not path.resolve().is_relative_to(root.resolve()):
                raise ToolValidationError("binary fuzz output escapes its controlled root")
            total += path.stat().st_size
        if total > max_bytes:
            raise ToolValidationError("binary fuzz output exceeds its corpus byte limit")
        return files

    @staticmethod
    def _controlled_path(root: Path, relative: str) -> Path:
        pure = PurePosixPath(relative)
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            raise ToolValidationError("binary fuzz workspace path is not controlled")
        path = root.joinpath(*pure.parts)
        if not path.resolve().is_relative_to(root.resolve()):
            raise ToolValidationError("binary fuzz workspace path escapes its root")
        return path


__all__ = ["BinaryFuzzArtifactStore", "BinaryFuzzWorkspace"]
