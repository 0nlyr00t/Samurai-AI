"""Source-analysis artifact ownership and post-commit workspace cleanup."""

from __future__ import annotations

import json
import shutil
import threading
from datetime import UTC, datetime

from samurai_ai.services.kernel import KernelService
from samurai_ai.services.source_artifacts import (
    SourceAnalysisArtifactStore,
    SourceAnalysisWorkspace,
)


class SourceAnalysisService:
    def __init__(self, kernel: KernelService) -> None:
        self.artifacts = SourceAnalysisArtifactStore(kernel)
        self._lock = threading.Lock()
        self._pending: dict[str, SourceAnalysisWorkspace] = {}

    def schedule_cleanup(self, run_id: str, workspace: SourceAnalysisWorkspace) -> None:
        with self._lock:
            if run_id in self._pending:
                raise ValueError("source analysis cleanup is already scheduled")
            self._pending[run_id] = workspace

    def commit_cleanup(self, run_id: str) -> str:
        with self._lock:
            workspace = self._pending.pop(run_id, None)
        if workspace is None:
            return ""
        errors: list[str] = []
        for directory in (workspace.input_dir, workspace.output_dir):
            try:
                if directory.exists():
                    shutil.rmtree(directory)
            except OSError as exc:
                errors.append(type(exc).__name__)
        payload = {
            "run_id": run_id,
            "workspace_id": workspace.id,
            "cleaned_at": datetime.now(UTC).isoformat(),
            "inputs_removed": not workspace.input_dir.exists(),
            "outputs_removed": not workspace.output_dir.exists(),
            "errors": errors,
        }
        try:
            (workspace.root / "cleanup.json").write_text(json.dumps(payload, sort_keys=True))
        except OSError:
            errors.append("cleanup-record-unavailable")
        return "\n[source analysis workspace cleanup was incomplete]" if errors else ""


__all__ = ["SourceAnalysisService"]
