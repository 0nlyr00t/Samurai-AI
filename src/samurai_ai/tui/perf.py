"""Performance counters for the operator TUI.

The first TUI workstream stage is measurement only: these counters wrap the
existing update seams without changing what the journal, tabs or runtime do.
They are intentionally cheap, thread-safe and JSON-serialisable so the same
metrics feed deterministic CI tests and the separate timing/memory benchmark.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

#: keep latency samples bounded while still giving a useful tail percentile
_MAX_LATENCY_SAMPLES = 200_000


@dataclass
class LatencySummary:
    count: int
    p50: float
    p95: float
    p99: float
    max: float

    def as_dict(self) -> dict[str, float | int]:
        return {
            "count": self.count,
            "p50": round(self.p50, 6),
            "p95": round(self.p95, 6),
            "p99": round(self.p99, 6),
            "max": round(self.max, 6),
        }


def classify_sql(statement: str) -> str | None:
    """Name the runtime query seams the TUI budget is written against.

    Only reads are classified: writes and migrations are not part of the tab
    chrome/switch/transcript budget. Matching on the normalized statement
    keeps the observer attached to the shared Database without changing any
    repository or service API.
    """
    sql = " ".join(statement.lower().split())
    if not sql.startswith("select"):
        return None
    if " from operations where id =" in sql:
        return "get"
    if " from agent_runs where operation_id =" in sql:
        return "list_runs"
    if " from tool_runs where operation_id =" in sql:
        return "list_runs"
    if " from app_settings " in sql:
        return "settings"
    if " from operation_events where operation_id =" in sql:
        return "events"
    if " from chat_messages " in sql:
        return "chat_tail"
    if " from planning_progress " in sql:
        return "engine_status"
    return None


@dataclass
class TuiPerfMetrics:
    """App-scoped TUI counters and latency samples.

    Recording methods never raise into the UI path: a performance counter must
    not be able to break a turn or a journal update.
    """

    counters: Counter[str] = field(default_factory=Counter)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _latencies: dict[str, deque[float]] = field(default_factory=dict)
    _flush_buckets: OrderedDict[int, int] = field(default_factory=OrderedDict)
    _max_flush_rate_seen: int = 0
    _live_flushes: int = 0
    _hidden_live_flushes: int = 0
    _token_callbacks: int = 0
    _token_resets: int = 0
    _sqlite: Counter[str] = field(default_factory=Counter)

    # -- generic counters -------------------------------------------------

    def inc(self, name: str, amount: int = 1) -> None:
        if amount:
            with self._lock:
                self.counters[name] += amount

    def count(self, name: str) -> int:
        with self._lock:
            return int(self.counters.get(name, 0))

    def record_journal(self, kind: str, *, hidden: bool = False) -> None:
        self.inc(f"journal.{kind}")
        if hidden:
            self.inc(f"journal.{kind}.hidden")

    def record_live_flush(self, *, hidden: bool = False, now: float | None = None) -> None:
        """One Rich update of a live answer block, with a 1-second rate bucket."""
        with self._lock:
            self._live_flushes += 1
            self.counters["live.flush"] += 1
            if hidden:
                self._hidden_live_flushes += 1
                self.counters["live.flush.hidden"] += 1
            second = int(time.monotonic() if now is None else now)
            bucket = self._flush_buckets.pop(second, 0) + 1
            self._flush_buckets[second] = bucket
            self._max_flush_rate_seen = max(self._max_flush_rate_seen, bucket)
            # Keep only the recent sliding window; the session maximum is
            # retained separately so a long-running stream stays bounded.
            while len(self._flush_buckets) > 120 or (
                self._flush_buckets and next(iter(self._flush_buckets)) < second - 120
            ):
                self._flush_buckets.popitem(last=False)

    def record_token(self, *, reset: bool = False) -> None:
        with self._lock:
            self._token_callbacks += 1
            self.counters["token.callback"] += 1
            if reset:
                self._token_resets += 1
                self.counters["token.reset"] += 1

    def record_operation_tab_created(self) -> None:
        self.inc("strip.tab.created")

    def record_operation_tab_mounted(self) -> None:
        self.inc("strip.tab.mounted")

    def record_operation_tab_updated(self) -> None:
        self.inc("strip.tab.updated")

    def record_strip_refresh(self) -> None:
        self.inc("strip.refresh")

    def record_strip_rebuild(self) -> None:
        self.inc("strip.rebuild")

    def record_runtime(self, event: str) -> None:
        self.inc(f"runtime.{event}")

    def record_worker_created(self) -> None:
        self.inc("runtime.worker.created")

    def record_timer_created(self) -> None:
        self.inc("runtime.timer.created")

    # -- SQLite seam counters --------------------------------------------

    def record_sqlite(self, category: str, amount: int = 1) -> None:
        if amount:
            with self._lock:
                self._sqlite[category] += amount
                self.counters[f"sqlite.{category}"] += amount

    def record_sql(self, statement: str) -> None:
        category = classify_sql(statement)
        if category is not None:
            self.record_sqlite(category)

    def sqlite_calls(self, category: str) -> int:
        with self._lock:
            return int(self._sqlite.get(category, 0))

    @property
    def sqlite_total(self) -> int:
        with self._lock:
            return int(sum(self._sqlite.values()))

    # -- latency samples --------------------------------------------------

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.record_latency(name, time.perf_counter() - started)

    def record_latency(self, name: str, seconds: float) -> None:
        with self._lock:
            samples = self._latencies.get(name)
            if samples is None:
                samples = deque(maxlen=_MAX_LATENCY_SAMPLES)
                self._latencies[name] = samples
            samples.append(max(0.0, float(seconds)))

    def latency(self, name: str) -> LatencySummary | None:
        with self._lock:
            samples = self._latencies.get(name)
            if not samples:
                return None
            copied = list(samples)
        ordered = sorted(copied)

        def pct(value: float) -> float:
            if not ordered:
                return 0.0
            index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * value)))
            return ordered[index]

        return LatencySummary(
            count=len(ordered),
            p50=pct(0.50),
            p95=pct(0.95),
            p99=pct(0.99),
            max=ordered[-1],
        )

    @property
    def max_flush_per_second(self) -> int:
        with self._lock:
            return self._max_flush_rate_seen

    @property
    def live_flushes(self) -> int:
        with self._lock:
            return self._live_flushes

    @property
    def hidden_live_flushes(self) -> int:
        with self._lock:
            return self._hidden_live_flushes

    @property
    def token_callbacks(self) -> int:
        with self._lock:
            return self._token_callbacks

    @property
    def token_resets(self) -> int:
        with self._lock:
            return self._token_resets

    def reset(self) -> None:
        with self._lock:
            self.counters.clear()
            self._latencies.clear()
            self._flush_buckets.clear()
            self._max_flush_rate_seen = 0
            self._live_flushes = 0
            self._hidden_live_flushes = 0
            self._token_callbacks = 0
            self._token_resets = 0
            self._sqlite.clear()

    # -- output -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            names = sorted(self._latencies)
        latencies = {
            name: summary.as_dict()
            for name in names
            if (summary := self.latency(name)) is not None
        }
        with self._lock:
            return {
                "counters": dict(sorted(self.counters.items())),
                "sqlite": dict(sorted(self._sqlite.items())),
                "sqlite_total": int(sum(self._sqlite.values())),
                "latencies": latencies,
                "max_flush_per_second": self._max_flush_rate_seen,
                "live_flushes": self._live_flushes,
                "hidden_live_flushes": self._hidden_live_flushes,
                "token_callbacks": self._token_callbacks,
                "token_resets": self._token_resets,
            }


def resource_snapshot(app: Any) -> dict[str, int]:
    """Observe runtime/worker/timer/task/widget handles without changing them."""
    workers = getattr(app, "workers", None)
    worker_set = getattr(workers, "_workers", ()) if workers is not None else ()
    running_workers = 0
    for worker in worker_set:
        state = getattr(worker, "state", None)
        if getattr(state, "name", "") in {"PENDING", "RUNNING"}:
            running_workers += 1
    timers = getattr(app, "_timers", ())
    active_timers = sum(
        1 for timer in timers if getattr(timer, "_task", None) is not None
    )
    try:
        tasks = sum(1 for task in asyncio.all_tasks() if not task.done())
    except RuntimeError:
        tasks = 0
    widgets = 0
    screen = getattr(app, "screen", None)
    if screen is not None:
        try:
            widgets = sum(1 for _ in screen.walk_children())
        except Exception:  # noqa: BLE001 - resource observation is best effort
            widgets = 0
    return {
        "runtimes": len(getattr(app, "_runtimes", {})),
        "workers": len(worker_set),
        "running_workers": running_workers,
        "timers": len(timers),
        "active_timers": active_timers,
        "tasks": tasks,
        "widgets": widgets,
    }


def tool_block_snapshot(app: Any) -> dict[str, int]:
    """How many tool blocks exist and how many lines they retain."""
    blocks: list[Any] = []
    journals = []
    seen: set[int] = set()
    for runtime in getattr(app, "_runtimes", {}).values():
        journal = getattr(runtime, "journal", None)
        if journal is not None and id(journal) not in seen:
            seen.add(id(journal))
            journals.append(journal)
    active = getattr(app, "_active_runtime", None)
    journal = getattr(active, "journal", None) if active is not None else None
    if journal is not None and id(journal) not in seen:
        journals.append(journal)
    for journal in journals:
        blocks.extend(getattr(journal, "tool_blocks", ()))
    line_counts = [len(getattr(block, "_body", ())) for block in blocks]
    total_counts = [
        int(getattr(block, "total_lines", len(getattr(block, "_body", ()))))
        for block in blocks
    ]
    return {
        "tool_blocks": len(blocks),
        "retained_lines": sum(line_counts),
        "max_block_lines": max(line_counts, default=0),
        "total_lines": sum(total_counts),
    }


__all__ = [
    "LatencySummary",
    "TuiPerfMetrics",
    "classify_sql",
    "resource_snapshot",
    "tool_block_snapshot",
]
