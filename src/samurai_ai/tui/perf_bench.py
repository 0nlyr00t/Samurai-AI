"""Repeatable TUI tab performance benchmark.

The benchmark drives the real ``SamuraiApp`` with a small temporary service
stack.  It is deliberately separate from ``eval bench``: vulnerability efficacy
and UI rendering cost answer different questions.  CI owns deterministic
counters; this module records timing/memory against the machine it is run on.

Run with::

    uv run python -m samurai_ai.tui.perf_bench --markdown report.md
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import platform
import resource
import sys
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from rich.text import Text

from samurai_ai import __version__
from samurai_ai.agents.orchestrator import AgentOrchestrator
from samurai_ai.agents.provider import STREAM_RESET, Message, MessageRole
from samurai_ai.agents.registry import ModelRegistry
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.operations import OperationMode
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.services.chat import ChatHistoryService
from samurai_ai.services.ctf import CtfService
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.goals import GoalService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.memory import CampaignMemoryService
from samurai_ai.services.models import ModelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.planning import PlanningService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.recovery import RecoveryService
from samurai_ai.services.redteam import RedTeamService
from samurai_ai.services.reports import ReportService
from samurai_ai.services.settings import SettingsService
from samurai_ai.services.skills import SkillService
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.agents import AgentRunRepository
from samurai_ai.storage.chat import ChatHistoryRepository
from samurai_ai.storage.ctf import CtfRepository
from samurai_ai.storage.database import Database
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.goals import GoalRepository
from samurai_ai.storage.kernel import KernelRepository
from samurai_ai.storage.memory import MemoryRepository, MemorySearchRepository
from samurai_ai.storage.models import CustomModelRepository, ModelEndpointRepository
from samurai_ai.storage.operations import OperationRepository
from samurai_ai.storage.planning import PlanningRepository
from samurai_ai.storage.playbooks import PlaybookRepository
from samurai_ai.storage.recovery import RecoveryRepository
from samurai_ai.storage.redteam import RedTeamRepository
from samurai_ai.storage.reports import ReportRepository
from samurai_ai.storage.skill_gaps import SkillGapRepository
from samurai_ai.storage.skills import SkillRepository
from samurai_ai.storage.swarm import SwarmRunRepository
from samurai_ai.storage.vault import VaultRepository
from samurai_ai.tui.app import SamuraiApp
from samurai_ai.tui.journal import LiveAnswerBlock
from samurai_ai.tui.perf import resource_snapshot, tool_block_snapshot


@contextmanager
def _isolated_home(root: Path) -> Iterator[None]:
    """Keep the benchmark out of the operator's real config and loot dirs."""
    keys = ("SAMURAI_HOME", "SAMURAI_CONFIG_HOME", "SAMURAI_LOOT_DIR")
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["SAMURAI_HOME"] = str(root / "home")
    os.environ["SAMURAI_LOOT_DIR"] = str(root / "loot")
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _build_stack(root: Path) -> tuple[tuple[Any, ...], Database]:
    """The minimal production service tuple used by TUI tests and operators."""
    database = Database(root / "tui-perf.db")
    operation_repository = OperationRepository(database)
    service = OperationService(operation_repository)
    kernel = KernelService(service, KernelRepository(database))
    recovery_repository = RecoveryRepository(database)
    settings = SettingsService(recovery_repository)
    settings.set_locale("en")
    settings.set_value(
        "tui.trusted_dirs", json.dumps([str(Path.cwd().resolve())])
    )
    recovery = RecoveryService(service, kernel, recovery_repository)
    vault = VaultService(
        VaultRepository(database), operation_repository, root / "vault.key"
    )
    execution = ToolExecutionService(
        service, kernel, recovery, ToolRunRepository(database), vault=vault
    )
    endpoints = ModelEndpointRepository(database)
    custom_models = CustomModelRepository(database)
    models = ModelService(
        ModelRegistry(endpoints, custom_models=custom_models),
        vault,
        kernel,
        service,
        endpoints,
        recovery_repository,
        custom_models=custom_models,
    )
    playbooks = PlaybookService(service, kernel, PlaybookRepository(database))
    ctf = CtfService(service, kernel, CtfRepository(database))
    _ = ChatHistoryRepository(database)
    stack = (
        service,
        kernel,
        settings,
        recovery,
        execution,
        vault,
        AgentRunRepository(database),
        AgentOrchestrator(
            models, kernel, execution, service, AgentRunRepository(database), ctf=ctf
        ),
        playbooks,
        ReportService(service, kernel, playbooks, ReportRepository(database)),
        ctf,
        RedTeamService(service, kernel, RedTeamRepository(database)),
        PlanningService(service, kernel, PlanningRepository(database)),
        SwarmRunRepository(database),
        GoalService(OperationService(OperationRepository(database)), GoalRepository(database)),
        CampaignMemoryService(
            MemoryRepository(database), search=MemorySearchRepository(database)
        ),
        SkillService(SkillRepository(database), gaps=SkillGapRepository(database)),
        models,
    )
    return stack, database


def _new_operations(
    service: OperationService, count: int, prefix: str
) -> list[Any]:
    return [
        service.create(
            f"{prefix} {index}",
            OperationMode.BUG_BOUNTY,
            ScopeContract(includes=("*.example.test",)),
        )
        for index in range(count)
    ]


def _seed_history(database: Database, operation_id: str, messages: int = 4) -> None:
    service = ChatHistoryService(ChatHistoryRepository(database), SecretRedactor())
    for index in range(messages):
        role: MessageRole = "user" if index % 2 == 0 else "assistant"
        service.remember(operation_id, Message(role=role, content=f"history {index}"))


def _reference_profile(size: tuple[int, int]) -> dict[str, Any]:
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "textual": _textual_version(),
        "samurai_ai": __version__,
        "terminal_size": list(size),
    }


def _textual_version() -> str:
    try:
        from importlib.metadata import version

        return version("textual")
    except Exception:  # noqa: BLE001 - profile metadata is best effort
        return "unknown"


def _peak_rss_bytes() -> int:
    """Process peak RSS watermark (ru_maxrss), not current resident size."""
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports kilobytes
    return int(value if sys.platform == "darwin" else value * 1024)


async def _hidden_streams(
    root: Path, size: tuple[int, int], *, streams: int, tokens: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operations = _new_operations(service, streams + 1, "hidden")
    app = SamuraiApp(*stack, operations[0].id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        for operation in operations:
            if operation.id not in app._open_tabs:
                app._open_tabs.append(operation.id)
            if operation.id != operations[0].id:
                app._open_operation(operation.id)
                await pilot.pause()
        app._open_operation(operations[0].id)
        await pilot.pause()
        runtimes = [app._runtimes[operation.id] for operation in operations[1:]]
        blocks: list[LiveAnswerBlock] = []
        for runtime in runtimes:
            runtime._begin_live_answer()
            block = runtime._live_answer
            assert isinstance(block, LiveAnswerBlock)
            blocks.append(block)
        await pilot.pause()
        app.perf.reset()
        started = time.perf_counter()
        errors: list[BaseException] = []

        def drive(runtime: Any) -> None:
            try:
                for _ in range(tokens):
                    runtime._stream_token("x")
            except BaseException as exc:  # noqa: BLE001 - re-raised on app thread
                errors.append(exc)

        remaining = len(runtimes)
        remaining_lock = threading.Lock()
        done = threading.Event()

        def drive_and_signal(runtime: Any) -> None:
            nonlocal remaining
            try:
                drive(runtime)
            finally:
                with remaining_lock:
                    remaining -= 1
                    if remaining == 0:
                        done.set()

        threads = [
            threading.Thread(target=drive_and_signal, args=(runtime,), daemon=True)
            for runtime in runtimes
        ]
        for thread in threads:
            thread.start()
        await asyncio.to_thread(done.wait)
        for thread in threads:
            thread.join()
        await pilot.pause()
        elapsed = time.perf_counter() - started
        if errors:
            raise errors[0]
        hidden_metrics = app.perf.snapshot()
        expected = "x" * tokens
        assert all(runtime._live_projection.snapshot().text == expected for runtime in runtimes)
        drain_started = time.perf_counter()
        for operation in operations[1:]:
            app._open_operation(operation.id)
            await pilot.pause()
            await pilot.pause()
        drain_elapsed = time.perf_counter() - drain_started
        texts = [block.plain_text() for block in blocks]
        drained_once = all(
            runtime.journal is not None
            and runtime.journal.text().count(expected) == 1
            for runtime in runtimes
        )
        drain_metrics = app.perf.snapshot()
        assert all(text == expected for text in texts), "hidden stream lost or duplicated text"
        assert drained_once, "drained journal duplicated or lost the hidden stream"
        return {
            "duration_s": round(elapsed, 4),
            "drain_duration_s": round(drain_elapsed, 4),
            "streams": streams,
            "tokens_per_stream": tokens,
            "total_tokens": streams * tokens,
            "text_exact": all(text == expected for text in texts),
            "drained_once": drained_once,
            "hidden_resyncs": drain_metrics["counters"].get("journal.resync", 0),
            "metrics": hidden_metrics,
            "drain_metrics": drain_metrics,
        }


async def _strip_and_ticks(
    root: Path, size: tuple[int, int], *, tabs: int, refreshes: int, ticks: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operations = _new_operations(service, tabs, "tab")
    app = SamuraiApp(*stack, operations[0].id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        app._open_tabs = [operation.id for operation in operations]
        app._refresh_operations_strip()
        await pilot.pause()
        app.perf.reset()
        started = time.perf_counter()
        for _ in range(refreshes):
            app._refresh_operations_strip()
        await pilot.pause()
        refresh_elapsed = time.perf_counter() - started
        refresh = app.perf.snapshot()
        app.perf.reset()
        for _ in range(ticks):
            app._status_tick()
        tick_elapsed = time.perf_counter() - started - refresh_elapsed
        ticks_snapshot = app.perf.snapshot()
        # An active turn exercises the lightweight status tick plus the keyed
        # active-tab summary refresh; this is the non-vacuous 60-tick gate.
        app._turn_started = time.monotonic()
        app._chat_busy = True
        app._current_tool = "scan.nmap -sT 10.0.0.1"
        app.perf.reset()
        active_started = time.perf_counter()
        for _ in range(ticks):
            app._status_tick()
        active_elapsed = time.perf_counter() - active_started
        active_ticks_snapshot = app.perf.snapshot()
        return {
            "tabs": tabs,
            "refresh_count": refreshes,
            "refresh_duration_s": round(refresh_elapsed, 4),
            "metrics": refresh,
            "ticks": ticks,
            "tick_duration_s": round(tick_elapsed, 4),
            "tick_metrics": ticks_snapshot,
            "active_tick_duration_s": round(active_elapsed, 4),
            "active_tick_metrics": active_ticks_snapshot,
        }


async def _switches(
    root: Path,
    size: tuple[int, int],
    *,
    switches: int,
) -> dict[str, Any]:
    stack, database = _build_stack(root)
    service: OperationService = stack[0]
    operations = _new_operations(service, 2, "switch")
    for operation in operations:
        _seed_history(database, operation.id)
    app = SamuraiApp(*stack, operations[0].id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        app._open_operation(operations[1].id)
        await pilot.pause()
        app._open_operation(operations[0].id)
        await pilot.pause()
        # cold open: unload the runtime so the next open reads its transcript again
        app._unload_operation_by_id(operations[1].id, delete=False)
        await pilot.pause()
        app.perf.reset()
        app._open_operation(operations[1].id)
        await pilot.pause()
        cold = app.perf.snapshot()
        cold_latency = app.perf.latency("switch.cold")
        app.perf.reset()
        started = time.perf_counter()
        for index in range(switches):
            target = operations[index % 2]
            if app.operation is not None and app.operation.id == target.id:
                target = operations[(index + 1) % 2]
            app._open_operation(target.id)
            if index % 10 == 0:
                await pilot.pause()
        await pilot.pause()
        elapsed = time.perf_counter() - started
        warm = app.perf.snapshot()
        warm_latency = app.perf.latency("switch.warm")
        return {
            "switches": switches,
            "duration_s": round(elapsed, 4),
            "warm_metrics": warm,
            "warm_switch_p95_s": (
                round(warm_latency.p95, 6) if warm_latency is not None else None
            ),
            "cold_metrics": cold,
            "cold_switch_p95_s": (
                round(cold_latency.p95, 6) if cold_latency is not None else None
            ),
        }


def _runtime_handles(app: Any) -> dict[str, int]:
    """Aggregate runtime-owned workers/tasks/timers across open tabs."""
    totals = {"workers": 0, "tasks": 0, "timers": 0, "disposed": 0}
    for runtime in getattr(app, "_runtimes", {}).values():
        snapshot = runtime.handle_snapshot()
        for key in totals:
            totals[key] += snapshot[key]
    return totals


async def _open_close(
    root: Path, size: tuple[int, int], *, cycles: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operations = _new_operations(service, 2, "cycle")
    active, toggled = operations
    app = SamuraiApp(*stack, active.id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        app._open_operation(toggled.id)
        await pilot.pause()
        app._open_operation(active.id)
        await pilot.pause()
        # Warm Textual's lazy journal scrollbar pump before the baseline so the
        # task count compares like-for-like after the cycles append close notes.
        active_journal = app._runtimes[active.id].journal
        if active_journal is not None:
            for index in range(30):
                active_journal.write(Text(f"baseline warm {index}"))
        await pilot.pause()
        app.perf.reset()
        before = resource_snapshot(app)
        runtime_handles_before = _runtime_handles(app)
        blocks_before = tool_block_snapshot(app)
        tracemalloc.start()
        mem_before = tracemalloc.get_traced_memory()[0]
        peak_rss_before = _peak_rss_bytes()
        started = time.perf_counter()
        last_closed_handles: dict[str, int] | None = None
        for _ in range(cycles):
            closing = app._runtimes.get(toggled.id)
            app._unload_operation_by_id(toggled.id, delete=False)
            await pilot.pause()
            if closing is not None:
                last_closed_handles = closing.handle_snapshot()
            app._open_operation(toggled.id)
            await pilot.pause()
            app._open_operation(active.id)
            await pilot.pause()
        elapsed = time.perf_counter() - started
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        after = resource_snapshot(app)
        runtime_handles_after = _runtime_handles(app)
        blocks_after = tool_block_snapshot(app)
        return {
            "cycles": cycles,
            "duration_s": round(elapsed, 4),
            "before": before,
            "after": after,
            "runtime_handles_before": runtime_handles_before,
            "runtime_handles_after": runtime_handles_after,
            "last_closed_runtime_handles": last_closed_handles,
            "metrics": app.perf.snapshot(),
            "blocks_before": blocks_before,
            "blocks_after": blocks_after,
            "peak_rss_before_bytes": peak_rss_before,
            "peak_rss_after_bytes": _peak_rss_bytes(),
            "tracemalloc_current_bytes": current,
            "tracemalloc_peak_bytes": peak,
            "tracemalloc_delta_bytes": current - mem_before,
        }


async def _stream_reset_tool_finalize(
    root: Path, size: tuple[int, int], *, tokens: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operation = _new_operations(service, 1, "stream")[0]
    app = SamuraiApp(*stack, operation.id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        runtime = app._runtimes[operation.id]
        runtime._begin_live_answer()
        block = runtime._live_answer
        assert isinstance(block, LiveAnswerBlock)
        await pilot.pause()
        app.perf.reset()
        token_count = min(tokens, 256)

        def stream_on_worker() -> None:
            for _ in range(token_count):
                runtime._stream_token("a")
            runtime._stream_token("partial")
            runtime._stream_token(STREAM_RESET)
            runtime._stream_token("final")

        await asyncio.to_thread(stream_on_worker)
        await asyncio.sleep(0.08)
        await pilot.pause()
        journal = runtime.journal
        assert journal is not None
        tool = journal.add_tool_block(
            Text("probe"), ["line-1", "line-2"], block_id="tool:edge", run_id="run-edge"
        )
        await pilot.pause()
        runtime.update_live_tool_state(
            "tool:edge", "probe updated", ["state-1", "state-2"], run_id="run-edge"
        )
        runtime._drain_live_projection(force=True)
        runtime._end_live_answer()
        await pilot.pause()
        return {
            "tokens": token_count,
            "live_text": block.plain_text(),
            "tool_title": tool._title.plain,
            "journal_text": journal.text(),
            "metrics": app.perf.snapshot(),
        }


async def _active_stream(
    root: Path, size: tuple[int, int], *, tokens: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operation = _new_operations(service, 1, "active-stream")[0]
    app = SamuraiApp(*stack, operation.id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        runtime = app._runtimes[operation.id]
        runtime._begin_live_answer()
        block = runtime._live_answer
        assert isinstance(block, LiveAnswerBlock)
        await pilot.pause()
        app.perf.reset()
        count = min(tokens, 200)

        def stream_on_worker() -> None:
            for index in range(count):
                runtime._stream_token("b")
                if index % 2 == 0:
                    time.sleep(0.012)

        started = time.perf_counter()
        await asyncio.to_thread(stream_on_worker)
        runtime._end_live_answer()
        await pilot.pause()
        elapsed = time.perf_counter() - started
        snapshot = app.perf.snapshot()
        latency = snapshot["latencies"].get("token.visible")
        return {
            "tokens": count,
            "duration_s": round(elapsed, 4),
            "text_exact": block.plain_text() == "b" * count,
            "max_flush_per_second": snapshot["max_flush_per_second"],
            "flush_limit_ok": snapshot["max_flush_per_second"] <= 20,
            "visible_token_latency_p95_s": (
                latency["p95"] if latency is not None else None
            ),
            "metrics": snapshot,
        }


async def _tool_blocks(
    root: Path, size: tuple[int, int], *, blocks: int, lines: int
) -> dict[str, Any]:
    stack, _database = _build_stack(root)
    service: OperationService = stack[0]
    operation = _new_operations(service, 1, "blocks")[0]
    app = SamuraiApp(*stack, operation.id)  # type: ignore[call-arg]
    async with app.run_test(size=size) as pilot:
        await pilot.pause()
        runtime = app._runtimes[operation.id]
        assert runtime.journal is not None
        app.perf.reset()
        for index in range(blocks):
            runtime.journal.add_tool_block(
                Text(f"tool {index}"), [f"line-{line}" for line in range(lines)]
            )
        await pilot.pause()
        return {
            "blocks": blocks,
            "lines_per_block": lines,
            "retention": tool_block_snapshot(app),
            "metrics": app.perf.snapshot(),
        }


async def run_benchmarks(
    *,
    label: str = "T1",
    size: tuple[int, int] = (120, 30),
    tabs: int = 8,
    streams: int = 4,
    tokens: int = 10_000,
    switches: int = 100,
    cycles: int = 100,
    refreshes: int = 100,
    ticks: int = 60,
    active_tokens: int = 200,
) -> dict[str, Any]:
    """Run every TUI performance scenario against real SamuraiApp instances."""
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="samurai-tui-perf-") as temp:
        root = Path(temp)
        with _isolated_home(root):
            scenarios = {
                "hidden_streams": await _hidden_streams(
                    root / "hidden", size, streams=streams, tokens=tokens
                ),
                "strip_and_ticks": await _strip_and_ticks(
                    root / "strip",
                    size,
                    tabs=tabs,
                    refreshes=refreshes,
                    ticks=ticks,
                ),
                "switches": await _switches(root / "switch", size, switches=switches),
                "open_close": await _open_close(root / "cycle", size, cycles=cycles),
                "stream_reset_tool_finalize": await _stream_reset_tool_finalize(
                    root / "edge", size, tokens=tokens
                ),
                "active_stream": await _active_stream(
                    root / "active", size, tokens=active_tokens
                ),
                "tool_blocks": await _tool_blocks(
                    root / "blocks", size, blocks=20, lines=1_000
                ),
            }
    return {
        "tool": "samurai-tui-perf",
        "label": label,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "duration_s": round(time.perf_counter() - started, 4),
        "reference_profile": _reference_profile(size),
        "options": {
            "size": list(size),
            "tabs": tabs,
            "streams": streams,
            "tokens": tokens,
            "switches": switches,
            "cycles": cycles,
            "refreshes": refreshes,
            "ticks": ticks,
            "active_tokens": active_tokens,
        },
        "scenarios": scenarios,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """A compact human-readable report; the JSON remains the source of truth."""
    profile = report["reference_profile"]
    label = report.get("label", "T1")
    lines = [
        f"# TUI tab performance report ({label})",
        "",
        f"Generated: `{report['generated_at']}` · duration `{report['duration_s']}s`",
        "",
        "## Reference profile",
        "",
        f"`{profile['platform']}` · `{profile['machine']}` · "
        f"Python `{profile['python']}` · Textual `{profile['textual']}` · "
        f"Samurai AI `{profile['samurai_ai']}` · terminal `{profile['terminal_size']}`",
        "",
        "## Scenario summary",
        "",
    ]
    scenarios = report["scenarios"]
    hidden = scenarios["hidden_streams"]
    hidden_metrics = hidden["metrics"]
    lines.extend(
        [
            "### Hidden streams",
            "",
            f"- streams: **{hidden['streams']}** × **{hidden['tokens_per_stream']}** tokens "
            f"(total **{hidden['total_tokens']}**), duration `{hidden['duration_s']}s`, "
            f"text exact: `{hidden['text_exact']}`",
            f"- token callbacks: `{hidden_metrics['token_callbacks']}`; "
            f"live flushes: `{hidden_metrics['live_flushes']}`; "
            f"hidden live flushes: `{hidden_metrics['hidden_live_flushes']}`; "
            f"drained once: `{hidden['drained_once']}`; "
            f"drain `{hidden['drain_duration_s']}s`; resyncs `{hidden['hidden_resyncs']}`",
            f"- hidden journal updates/mounts/scrolled: "
            f"`{hidden_metrics['counters'].get('journal.update.hidden', 0)}` / "
            f"`{hidden_metrics['counters'].get('journal.mount.hidden', 0)}` / "
            f"`{hidden_metrics['counters'].get('journal.scroll.hidden', 0)}`; "
            f"drain SQLite `{hidden['drain_metrics']['sqlite']}`",
            "",
        ]
    )
    strip = scenarios["strip_and_ticks"]
    strip_metrics = strip["metrics"]
    tick_metrics = strip["tick_metrics"]
    active_tick_metrics = strip["active_tick_metrics"]
    lines.extend(
        [
            "### Strip refresh and tick paths",
            "",
            f"- `{strip['tabs']}` tabs, `{strip['refresh_count']}` strip refreshes in "
            f"`{strip['refresh_duration_s']}s`: "
            f"tab creates `{strip_metrics['counters'].get('strip.tab.created', 0)}`, "
            f"mounts `{strip_metrics['counters'].get('strip.tab.mounted', 0)}`, "
            f"full rebuilds `{strip_metrics['counters'].get('strip.rebuild', 0)}`, "
            f"SQLite `{strip_metrics['sqlite']}`",
            f"- `{strip['ticks']}` status ticks over idle tabs: "
            f"SQLite `{tick_metrics['sqlite']}` "
            f"(duration `{strip['tick_duration_s']}s`)",
            f"- `{strip['ticks']}` active-turn ticks: SQLite `{active_tick_metrics['sqlite']}`, "
            f"tab updates `{active_tick_metrics['counters'].get('strip.tab.updated', 0)}` "
            f"(duration `{strip['active_tick_duration_s']}s`)",
            "",
        ]
    )
    switches = scenarios["switches"]
    warm = switches["warm_metrics"]
    cold = switches["cold_metrics"]
    lines.extend(
        [
            "### Warm and cold switches",
            "",
            f"- `{switches['switches']}` warm switches: duration `{switches['duration_s']}s`, "
            f"p95 `{switches['warm_switch_p95_s']}s`, "
            f"chat tail reads `{warm['sqlite'].get('chat_tail', 0)}`, "
            f"runtime creates `{warm['counters'].get('runtime.created', 0)}`, "
            f"SQLite `{warm['sqlite']}`",
            f"- cold open: chat tail reads `{cold['sqlite'].get('chat_tail', 0)}`, "
            f"p95 `{switches['cold_switch_p95_s']}s`",
            "",
        ]
    )
    edge = scenarios["stream_reset_tool_finalize"]
    edge_metrics = edge["metrics"]
    active = scenarios["active_stream"]
    cycle = scenarios["open_close"]
    lines.extend(
        [
            "### Open/close cycles and memory",
            "",
            f"- `{cycle['cycles']}` cycles in `{cycle['duration_s']}s`",
            f"- handles before: `{cycle['before']}`",
            f"- handles after: `{cycle['after']}`",
            f"- runtime handles before: `{cycle['runtime_handles_before']}`",
            f"- runtime handles after: `{cycle['runtime_handles_after']}`",
            f"- last closed runtime handles: `{cycle['last_closed_runtime_handles']}`",
            f"- blocks before/after: `{cycle['blocks_before']}` → `{cycle['blocks_after']}`",
            f"- peak RSS watermark before/after: `{cycle['peak_rss_before_bytes']}` → "
            f"`{cycle['peak_rss_after_bytes']}`; tracemalloc delta "
            f"`{cycle['tracemalloc_delta_bytes']}` bytes",
            "",
            "### Active stream coalescing",
            "",
            f"- `{active['tokens']}` tokens in `{active['duration_s']}s`, "
            f"text exact: `{active['text_exact']}`, "
            f"max flush/s: `{active['max_flush_per_second']}` "
            f"(limit ok: `{active['flush_limit_ok']}`), "
            f"visible latency p95: `{active['visible_token_latency_p95_s']}`",
            "",
            "### Stream reset, tool-state, finalize",
            "",
            f"- live text: `{edge['live_text']}`; tool title: `{edge['tool_title']}`",
            f"- counters: `{edge_metrics['counters']}`",
            f"- max flush/s: `{edge_metrics['max_flush_per_second']}`",
            "",
            "### ToolBlock retention",
            "",
            f"- `{scenarios['tool_blocks']['blocks']}` blocks × "
            f"`{scenarios['tool_blocks']['lines_per_block']}` lines: "
            f"`{scenarios['tool_blocks']['retention']}`",
            "",
            "## Notes",
            "",
            f"{label} measured counters for the labelled TUI stage. "
            "Deterministic counters are asserted in `tests/tui/test_perf_metrics.py` "
            "and `tests/tui/test_tab_invalidation.py`; latency/RSS thresholds belong to "
            "the repeatable benchmark and its reference profile, not to timing-sensitive "
            "CI assertions. T3 adds canonical live projection text/tool state, 20 Hz draining, "
            "suspended journals and overflow resync. Active-turn ticks redraw the "
            "status bar and keyed active tab busy state only; other HUD fields stay "
            "event-driven.",
            "",
        ]
    )
    return "\n".join(lines)


def _parse_size(value: str) -> tuple[int, int]:
    try:
        width, height = value.lower().split("x", 1)
        return int(width), int(height)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("size must look like 120x30") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="T1", help="stage label shown in the report")
    parser.add_argument("--size", type=_parse_size, default=(120, 30))
    parser.add_argument("--tabs", type=int, default=8)
    parser.add_argument("--streams", type=int, default=4)
    parser.add_argument("--tokens", type=int, default=10_000)
    parser.add_argument("--switches", type=int, default=100)
    parser.add_argument("--cycles", type=int, default=100)
    parser.add_argument("--refreshes", type=int, default=100)
    parser.add_argument("--ticks", type=int, default=60)
    parser.add_argument("--quick", action="store_true", help="small CI-friendly scenario sizes")
    parser.add_argument("--json", type=Path, help="write the full report JSON")
    parser.add_argument("--markdown", type=Path, help="write a readable report")
    args = parser.parse_args(argv)
    if args.size[0] <= 0 or args.size[1] <= 0:
        parser.error("size must be positive")
    values = {
        "label": args.label,
        "size": args.size,
        "tabs": args.tabs,
        "streams": args.streams,
        "tokens": 100 if args.quick else args.tokens,
        "switches": 20 if args.quick else args.switches,
        "cycles": 20 if args.quick else args.cycles,
        "refreshes": 20 if args.quick else args.refreshes,
        "ticks": 10 if args.quick else args.ticks,
        "active_tokens": 20 if args.quick else 200,
    }
    report = asyncio.run(run_benchmarks(**values))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    if args.markdown is not None:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(render_markdown(report) + "\n")
    if args.json is None and args.markdown is None:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
