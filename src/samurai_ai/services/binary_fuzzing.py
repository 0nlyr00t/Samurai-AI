"""Application service for build-scoped binary fuzz jobs and crash evidence."""

from __future__ import annotations

import json
import shutil
import threading
from datetime import UTC, datetime

from samurai_ai.domain.binary_fuzzing import (
    BinaryCoverageSummary,
    BinaryCrash,
    BinaryCrashStatus,
    BinaryFuzzEngine,
    BinaryFuzzJob,
    BinaryFuzzJobStatus,
    BinaryFuzzResult,
    binary_crash_group,
)
from samurai_ai.domain.execution import ExternalOutcome, FailureClass, ToolValidationError
from samurai_ai.services.binary_artifacts import BinaryFuzzArtifactStore, BinaryFuzzWorkspace
from samurai_ai.services.kernel import KernelService
from samurai_ai.storage.binary_fuzzing import BinaryFuzzRepository, BinaryFuzzRepositoryError
from samurai_ai.storage.execution import ToolRunRepository


class BinaryFuzzService:
    def __init__(
        self,
        kernel: KernelService,
        runs: ToolRunRepository,
        repository: BinaryFuzzRepository | None = None,
        artifacts: BinaryFuzzArtifactStore | None = None,
    ) -> None:
        self.kernel = kernel
        self.runs = runs
        self.repository = repository or BinaryFuzzRepository(kernel.kernel.database)
        self.artifacts = artifacts or BinaryFuzzArtifactStore(kernel, runs)
        self._active_jobs: set[str] = set()
        self._active_lock = threading.Lock()
        self._pending_cleanup: dict[str, BinaryFuzzWorkspace] = {}

    def schedule_cleanup(self, run_id: str, workspace: BinaryFuzzWorkspace) -> None:
        self._pending_cleanup[run_id] = workspace

    def commit_cleanup(self, run_id: str) -> str:
        """Reclaim staging only after the execution boundary committed its evidence."""
        workspace = self._pending_cleanup.pop(run_id, None)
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
        return "\n[binary fuzz workspace cleanup was incomplete]" if errors else ""

    def require_job(self, operation_id: str, job_id: str) -> BinaryFuzzJob:
        job = self.repository.get_job(operation_id, job_id)
        if job is None:
            raise ToolValidationError("binary fuzz job is missing or belongs to another operation")
        return job

    def require_crash(self, operation_id: str, crash_id: str) -> BinaryCrash:
        crash = self.repository.get_crash(operation_id, crash_id)
        if crash is None:
            raise ToolValidationError("binary crash is missing or belongs to another operation")
        return crash

    def create_job(
        self,
        *,
        operation_id: str,
        build_artifact_id: str,
        build_sha256: str,
        build_fingerprint: str,
        engine: BinaryFuzzEngine,
        seed_artifact_ids: tuple[str, ...],
        corpus_artifact_id: str | None = None,
    ) -> BinaryFuzzJob:
        job = BinaryFuzzJob(
            operation_id=operation_id,
            build_artifact_id=build_artifact_id,
            build_sha256=build_sha256,
            build_fingerprint=build_fingerprint,
            engine=engine,
            seed_artifact_ids=seed_artifact_ids,
            corpus_artifact_id=corpus_artifact_id,
        )
        self.repository.create_job(job)
        return job

    def resume_job(self, operation_id: str, job_id: str) -> BinaryFuzzJob:
        job = self.require_job(operation_id, job_id)
        if job.status is BinaryFuzzJobStatus.RUNNING:
            with self._active_lock:
                active = job_id in self._active_jobs
            if active:
                raise ToolValidationError("binary fuzz job is still owned by a live run")
            job = self.repository.recover_running(operation_id, job_id) or job
        if job.corpus_artifact_id is None:
            raise ToolValidationError("binary fuzz resume requires a persisted corpus snapshot")
        return job

    def start(self, job: BinaryFuzzJob, run_id: str) -> BinaryFuzzJob:
        with self._active_lock:
            if job.id in self._active_jobs:
                raise ToolValidationError("binary fuzz job is still owned by a live run")
            self._active_jobs.add(job.id)
        try:
            return self.repository.start_job(job, run_id)
        except Exception:
            with self._active_lock:
                self._active_jobs.discard(job.id)
            raise

    def abort(
        self,
        job: BinaryFuzzJob,
        run_id: str,
        *,
        failure_class: FailureClass = FailureClass.INTERNAL,
        external_outcome: ExternalOutcome = ExternalOutcome.UNOBSERVED,
    ) -> None:
        """Settle an adapter-side failure without leaving a false live owner."""
        try:
            self.finish(
                job,
                run_id=run_id,
                completed=False,
                corpus_artifact_id=None,
                coverage_artifact_id=None,
                coverage=BinaryCoverageSummary(),
                stop_reason="binary-fuzz-adapter-interrupted",
                failure_class=failure_class,
                external_outcome=external_outcome,
            )
        except BinaryFuzzRepositoryError:
            # Preserve the adapter exception; a fresh runtime can reconcile RUNNING.
            pass
        finally:
            with self._active_lock:
                self._active_jobs.discard(job.id)

    def finish(
        self,
        job: BinaryFuzzJob,
        *,
        run_id: str,
        completed: bool,
        corpus_artifact_id: str | None,
        coverage_artifact_id: str | None,
        coverage: BinaryCoverageSummary,
        stop_reason: str = "",
        failure_class: FailureClass | None = None,
        external_outcome: ExternalOutcome,
    ) -> BinaryFuzzJob:
        try:
            return self.repository.finish_job(
                job,
                status=(
                    BinaryFuzzJobStatus.COMPLETED if completed else BinaryFuzzJobStatus.INCONCLUSIVE
                ),
                run_id=run_id,
                corpus_artifact_id=corpus_artifact_id,
                coverage_artifact_id=coverage_artifact_id,
                coverage=coverage,
                stop_reason=stop_reason,
                failure_class=failure_class,
                external_outcome=external_outcome,
            )
        finally:
            with self._active_lock:
                self._active_jobs.discard(job.id)

    def record_crashes(self, crashes: tuple[BinaryCrash, ...]) -> tuple[BinaryCrash, ...]:
        self.repository.add_crashes(crashes)
        return crashes

    def mark_minimized(
        self,
        crash: BinaryCrash,
        *,
        run_id: str,
        minimized_artifact_id: str,
        minimized_sha256: str,
    ) -> BinaryCrash:
        group = binary_crash_group(
            build_sha256=crash.build_sha256,
            sanitizer=crash.sanitizer,
            signal=crash.signal,
            normalized_frames=crash.normalized_frames,
            minimized_sha256=minimized_sha256,
        )
        duplicate_of = self._primary_for_group(crash, group)
        return self.repository.save_crash(
            crash.model_copy(
                update={
                    "status": BinaryCrashStatus.MINIMIZED,
                    "minimize_run_id": run_id,
                    "minimized_artifact_id": minimized_artifact_id,
                    "minimized_sha256": minimized_sha256,
                    "group_fingerprint": group,
                    "duplicate_of": duplicate_of,
                }
            ),
            expected_version=crash.version,
        )

    def mark_inconclusive(
        self, crash: BinaryCrash, *, run_id: str, minimizing: bool
    ) -> BinaryCrash:
        return self.repository.save_crash(
            crash.model_copy(
                update={
                    "status": BinaryCrashStatus.INCONCLUSIVE,
                    "minimize_run_id": run_id if minimizing else crash.minimize_run_id,
                    "reproduction_run_id": None if minimizing else run_id,
                }
            ),
            expected_version=crash.version,
        )

    def mark_reproduction(
        self,
        crash: BinaryCrash,
        *,
        run_id: str,
        reproduced: bool,
        reproduction_artifact_id: str,
    ) -> BinaryCrash:
        if crash.minimized_artifact_id is None:
            raise ToolValidationError("binary crash reproduction requires a minimized artifact")
        return self.repository.save_crash(
            crash.model_copy(
                update={
                    "status": (
                        BinaryCrashStatus.REPRODUCED
                        if reproduced
                        else BinaryCrashStatus.NOT_REPRODUCED
                    ),
                    "reproduction_run_id": run_id,
                    "reproduction_artifact_id": reproduction_artifact_id,
                }
            ),
            expected_version=crash.version,
        )

    def status(self, operation_id: str, job_id: str) -> BinaryFuzzResult:
        job = self.require_job(operation_id, job_id)
        with self._active_lock:
            active = job_id in self._active_jobs
        if job.status is BinaryFuzzJobStatus.RUNNING and not active:
            job = self.repository.recover_running(operation_id, job_id) or job
        if job is None:
            raise ToolValidationError("binary fuzz job is missing or belongs to another operation")
        crashes = self.repository.crashes(operation_id, job_id)
        primary = next((crash.id for crash in crashes if crash.duplicate_of is None), None)
        return BinaryFuzzResult(
            action="status",
            status=job.status.value,
            job_id=job.id,
            build_artifact_id=job.build_artifact_id,
            primary_crash_id=primary,
            detail=(
                f"generation={job.generation} crashes={len(crashes)} "
                f"unique={sum(item.duplicate_of is None for item in crashes)} "
                f"stop={job.stop_reason}"
            ),
        )

    def _primary_for_group(self, crash: BinaryCrash, group: str) -> str | None:
        for candidate in self.repository.crashes(crash.operation_id, crash.job_id):
            if (
                candidate.id != crash.id
                and candidate.group_fingerprint == group
                and candidate.duplicate_of is None
                and candidate.minimized_artifact_id is not None
            ):
                return candidate.id
        return None


__all__ = ["BinaryFuzzService"]
