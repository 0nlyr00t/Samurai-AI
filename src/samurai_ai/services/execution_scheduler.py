"""Bounded resource-aware execution with deterministic result ordering."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.scheduling import ScheduledJob, SchedulePlan, plan_jobs
from samurai_ai.services.operations import OperationService

_T = TypeVar("_T")


class ExecutionScheduler:
    def __init__(
        self,
        operations: OperationService | None = None,
        *,
        max_concurrent: int = 2,
        resource_limits: dict[str, int] | None = None,
        min_interval_seconds: dict[str, float] | None = None,
    ) -> None:
        self.operations = operations
        self.max_concurrent = max_concurrent
        self.resource_limits = {
            "target": 1,
            "session": 1,
            "provider": 1,
            "tool": 2,
            **(resource_limits or {}),
        }
        self.min_interval_seconds = min_interval_seconds or {}

    async def run_async(
        self,
        jobs: tuple[ScheduledJob, ...],
        invoke: Callable[[ScheduledJob], Awaitable[_T]],
        *,
        on_skipped: Callable[[ScheduledJob], _T],
        should_stop: Callable[[], bool] | None = None,
        max_concurrent: int | None = None,
    ) -> list[_T]:
        limit = max_concurrent or self.max_concurrent
        plan = plan_jobs(
            jobs,
            max_concurrent=limit,
            resource_limits=self.resource_limits,
        )
        self._record(plan, jobs)
        by_id = {job.id: job for job in jobs}
        results: dict[str, _T] = {}
        stopped = False
        global_gate = asyncio.Semaphore(limit)
        resource_gates = {
            key: asyncio.Semaphore(limit)
            for job in jobs
            for key in job.resource_keys
            for limit in [self.resource_limits.get(key.split(":", 1)[0], 1)]
        }
        rate_locks = {key: asyncio.Lock() for key in resource_gates}
        next_start = dict.fromkeys(resource_gates, 0.0)

        async def one(job: ScheduledJob) -> _T:
            nonlocal stopped
            if stopped or (should_stop is not None and should_stop()):
                stopped = True
                return on_skipped(job)
            keys = sorted(job.resource_keys)
            async with global_gate:
                acquired: list[str] = []
                try:
                    for key in keys:
                        await resource_gates[key].acquire()
                        acquired.append(key)
                    for key in keys:
                        interval = self.min_interval_seconds.get(key.split(":", 1)[0], 0.0)
                        if interval <= 0:
                            continue
                        async with rate_locks[key]:
                            delay = next_start[key] - time.monotonic()
                            if delay > 0:
                                await asyncio.sleep(delay)
                            next_start[key] = time.monotonic() + interval
                    return await invoke(job)
                finally:
                    for key in reversed(acquired):
                        resource_gates[key].release()

        for batch in plan.batches:
            if stopped or (should_stop is not None and should_stop()):
                stopped = True
                for job_id in batch.job_ids:
                    results[job_id] = on_skipped(by_id[job_id])
                continue
            values = await asyncio.gather(*(one(by_id[job_id]) for job_id in batch.job_ids))
            results.update(zip(batch.job_ids, values, strict=True))
        return [results[job.id] for job in jobs]

    def run_sync(
        self,
        jobs: tuple[ScheduledJob, ...],
        invoke: Callable[[ScheduledJob], _T],
        *,
        on_skipped: Callable[[ScheduledJob], _T],
        should_stop: Callable[[], bool] | None = None,
        max_concurrent: int | None = None,
    ) -> list[_T]:
        async def invoke_async(job: ScheduledJob) -> _T:
            return await asyncio.to_thread(invoke, job)

        return asyncio.run(
            self.run_async(
                jobs,
                invoke_async,
                on_skipped=on_skipped,
                should_stop=should_stop,
                max_concurrent=max_concurrent,
            )
        )

    def _record(self, plan: SchedulePlan, jobs: tuple[ScheduledJob, ...]) -> None:
        if self.operations is None or not jobs or not jobs[0].operation_id:
            return
        operation_id = jobs[0].operation_id
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="execution.scheduler.plan",
                payload={
                    "jobs": [
                        {
                            "id": job.id,
                            "read_only": job.read_only,
                            "execution_mode": job.execution_mode,
                            "risk": job.risk.value,
                            "resource_keys": list(job.resource_keys),
                            "dependencies": list(job.dependencies),
                        }
                        for job in jobs
                    ],
                    "batches": [batch.model_dump(mode="json") for batch in plan.batches],
                },
            )
        )


__all__ = ["ExecutionScheduler"]
