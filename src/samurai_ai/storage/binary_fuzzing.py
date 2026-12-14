"""Persistent build-scoped binary fuzz jobs and append-only crash identities."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from samurai_ai.domain.binary_fuzzing import (
    BinaryCoverageSummary,
    BinaryCrash,
    BinaryCrashStatus,
    BinaryFuzzJob,
    BinaryFuzzJobStatus,
)
from samurai_ai.domain.execution import ExternalOutcome, FailureClass
from samurai_ai.storage.database import Database


class BinaryFuzzRepositoryError(ValueError):
    pass


class BinaryFuzzRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.database.initialize()

    def create_job(self, job: BinaryFuzzJob) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO binary_fuzz_jobs(
                    id, operation_id, build_artifact_id, build_sha256, engine, status,
                    data, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.id,
                    job.operation_id,
                    job.build_artifact_id,
                    job.build_sha256,
                    job.engine.value,
                    job.status.value,
                    job.model_dump_json(),
                    job.version,
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                ),
            )

    def get_job(self, operation_id: str, job_id: str) -> BinaryFuzzJob | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM binary_fuzz_jobs WHERE id = ? AND operation_id = ?",
                (job_id, operation_id),
            ).fetchone()
        return BinaryFuzzJob.model_validate_json(row["data"]) if row else None

    def start_job(self, job: BinaryFuzzJob, run_id: str) -> BinaryFuzzJob:
        if job.status is BinaryFuzzJobStatus.RUNNING:
            raise BinaryFuzzRepositoryError("binary fuzz job is already running")
        started = job.model_copy(
            update={
                "status": BinaryFuzzJobStatus.RUNNING,
                "generation": job.generation + 1,
                "last_run_id": run_id,
                "stop_reason": "",
                "failure_class": None,
                "external_outcome": ExternalOutcome.OBSERVED,
                "version": job.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        self.save_job(started, expected_version=job.version, allow_statuses=None)
        return started

    def finish_job(
        self,
        job: BinaryFuzzJob,
        *,
        status: BinaryFuzzJobStatus,
        run_id: str,
        corpus_artifact_id: str | None,
        coverage_artifact_id: str | None,
        coverage: BinaryCoverageSummary,
        stop_reason: str = "",
        failure_class: FailureClass | None = None,
        external_outcome: ExternalOutcome,
    ) -> BinaryFuzzJob:
        if job.status is not BinaryFuzzJobStatus.RUNNING or job.last_run_id != run_id:
            raise BinaryFuzzRepositoryError("binary fuzz job completion does not own its run")
        finished = job.model_copy(
            update={
                "status": status,
                "corpus_artifact_id": corpus_artifact_id or job.corpus_artifact_id,
                "coverage_artifact_id": coverage_artifact_id or job.coverage_artifact_id,
                "coverage": coverage,
                "stop_reason": stop_reason,
                "failure_class": failure_class,
                "external_outcome": external_outcome,
                "version": job.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        self.save_job(finished, expected_version=job.version, allow_statuses=("running",))
        return finished

    def recover_running(self, operation_id: str, job_id: str) -> BinaryFuzzJob | None:
        job = self.get_job(operation_id, job_id)
        if job is None or job.status is not BinaryFuzzJobStatus.RUNNING:
            return job
        recovered = job.model_copy(
            update={
                "status": BinaryFuzzJobStatus.INCONCLUSIVE,
                "stop_reason": "interrupted-run-unobserved",
                "failure_class": FailureClass.TRANSPORT_UNKNOWN,
                "external_outcome": ExternalOutcome.UNOBSERVED,
                "version": job.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        self.save_job(recovered, expected_version=job.version, allow_statuses=("running",))
        return recovered

    def add_crash(self, crash: BinaryCrash) -> None:
        with self.database.transaction() as connection:
            self._insert_crash(connection, crash)

    def add_crashes(self, crashes: tuple[BinaryCrash, ...]) -> None:
        with self.database.transaction() as connection:
            for crash in crashes:
                self._insert_crash(connection, crash)

    def get_crash(self, operation_id: str, crash_id: str) -> BinaryCrash | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT data FROM binary_fuzz_crashes WHERE id = ? AND operation_id = ?",
                (crash_id, operation_id),
            ).fetchone()
        return BinaryCrash.model_validate_json(row["data"]) if row else None

    def crashes(self, operation_id: str, job_id: str) -> list[BinaryCrash]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT data FROM binary_fuzz_crashes
                WHERE operation_id = ? AND job_id = ? ORDER BY created_at, id
                """,
                (operation_id, job_id),
            ).fetchall()
        return [BinaryCrash.model_validate_json(row["data"]) for row in rows]

    def save_crash(self, crash: BinaryCrash, *, expected_version: int) -> BinaryCrash:
        saved = crash.model_copy(
            update={"version": expected_version + 1, "updated_at": datetime.now(UTC)}
        )
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE binary_fuzz_crashes SET group_fingerprint = ?, status = ?,
                    duplicate_of = ?, data = ?, version = ?, updated_at = ?
                WHERE id = ? AND version = ?
                """,
                (
                    saved.group_fingerprint,
                    saved.status.value,
                    saved.duplicate_of,
                    saved.model_dump_json(),
                    saved.version,
                    saved.updated_at.isoformat(),
                    saved.id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise BinaryFuzzRepositoryError("binary crash update raced with another transition")
        return saved

    def save_job(
        self,
        job: BinaryFuzzJob,
        *,
        expected_version: int,
        allow_statuses: tuple[str, ...] | None,
    ) -> None:
        with self.database.transaction() as connection:
            condition = ""
            values: tuple[object, ...]
            if allow_statuses is None:
                condition = "AND status != 'running'"
                values = (
                    job.status.value,
                    job.model_dump_json(),
                    job.version,
                    job.updated_at.isoformat(),
                    job.id,
                    expected_version,
                )
            else:
                placeholders = ",".join("?" for _ in allow_statuses)
                condition = f"AND status IN ({placeholders})"
                values = (
                    job.status.value,
                    job.model_dump_json(),
                    job.version,
                    job.updated_at.isoformat(),
                    job.id,
                    expected_version,
                    *allow_statuses,
                )
            cursor = connection.execute(
                f"""
                UPDATE binary_fuzz_jobs SET status = ?, data = ?, version = ?, updated_at = ?
                WHERE id = ? AND version = ? {condition}
                """,  # noqa: S608 - placeholders only; allowlisted internal states
                values,
            )
            if cursor.rowcount != 1:
                raise BinaryFuzzRepositoryError(
                    "binary fuzz job update raced with another transition"
                )

    @staticmethod
    def _insert_crash(connection: sqlite3.Connection, crash: BinaryCrash) -> None:
        if crash.status is not BinaryCrashStatus.DISCOVERED:
            raise BinaryFuzzRepositoryError("new binary crashes must start as discovered")
        connection.execute(
            """
            INSERT INTO binary_fuzz_crashes(
                id, job_id, operation_id, build_sha256, raw_artifact_id,
                group_fingerprint, status, duplicate_of, data, version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                crash.id,
                crash.job_id,
                crash.operation_id,
                crash.build_sha256,
                crash.raw_artifact_id,
                crash.group_fingerprint,
                crash.status.value,
                crash.duplicate_of,
                crash.model_dump_json(),
                crash.version,
                crash.created_at.isoformat(),
                crash.updated_at.isoformat(),
            ),
        )


__all__ = ["BinaryFuzzRepository", "BinaryFuzzRepositoryError"]
