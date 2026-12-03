"""Render a looping README demo from real Samurai TUI screens.

    uv run python ops/demo_gif.py --lang en

The operation, models, evidence, finding and report are real service objects in a
throwaway directory. No model, network, Docker or live target is used. Every
frame comes from Textual's ``export_screenshot``; ffmpeg only assembles them.
Requires ``rsvg-convert`` and ``ffmpeg`` on PATH.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from screenshot import SIZE, build_app

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "samurai_ai" / "assets"
TASKS = {
    "en": ["Inspect the search page", "Validate the finding", "Export the report"],
    "ru": ["Проверить страницу поиска", "Подтвердить находку", "Экспортировать отчёт"],
}
COMMAND = {
    "en": "Check the search page and document one finding",
    "ru": "Проверь страницу поиска и задокументируй одну находку",
}
TOOL_OUTPUT = """GET http://juice-shop.local:3000/#/search?q=demo
200 OK · text/html
<h1>Search Results - <samurai_demo></h1>"""

Frame = tuple[Path, float]


def build_stack(database: Path, home: Path, language: str) -> tuple[tuple[Any, ...], Any]:
    """Create only the initial operation; later facts appear in their scenes."""
    os.environ["SAMURAI_HOME"] = str(home)
    from samurai_ai.cli import _make_services
    from samurai_ai.domain.kernel import PlanTask
    from samurai_ai.domain.operations import OperationMode
    from samurai_ai.domain.scope import ScopeContract

    services = _make_services(database)
    operations, kernel = services[0], services[1]
    operation = operations.create(
        "Juice Shop — local lab",
        OperationMode.BUG_BOUNTY,
        ScopeContract(includes=("juice-shop.local",)),
        objective="Validate one finding; no persistence or data export",
    )
    kernel.create_plan(
        operation.id,
        "Local web check",
        [
            PlanTask(id=f"step{index}", title=title)
            for index, title in enumerate(TASKS[language], start=1)
        ],
        [],
    )
    kernel.approve_plan(operation.id)
    kernel.start_task(operation.id, "step1")
    return services, operation


async def render_frames(language: str, directory: Path) -> list[Frame]:
    """Play the current interface, including Evidence Chain and keyboard paths."""
    from textual.widgets import Input

    from samurai_ai.domain.execution import ToolRun, ToolRunStatus
    from samurai_ai.domain.kernel import ArtifactKind, FindingSeverity, RiskClass
    from samurai_ai.domain.operations import OperationEvent, OperationStatus
    from samurai_ai.domain.reports import ReportFormat
    from samurai_ai.tui.journal import ToolHeader

    services, operation = build_stack(directory / "demo.db", directory / "home", language)
    operations, kernel, settings = services[0], services[1], services[2]
    reports = services[10]
    settings.set_locale(language)
    settings.set_value("tui.trusted_dirs", json.dumps([str(Path.cwd())]))
    settings.set_value("model.default", "openai/gpt-4o@v1")
    services[5].add("openai-api-key", "demo-not-a-secret")
    app = build_app(services, operation.id)
    app.theme = "samurai"
    app.title = "Samurai AI"
    app.sub_title = ""
    frames: list[Frame] = []
    sequence = 0

    async def capture(pilot: Any, name: str, duration: float) -> None:
        nonlocal sequence
        await pilot.pause()
        sequence += 1
        path = directory / f"frame-{sequence:02d}-{name}.svg"
        path.write_text(app.export_screenshot(), encoding="utf-8")
        frames.append((path, duration))

    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        app._write_line("[operation] Juice Shop · local lab")
        app._write_line("[scope] juice-shop.local:3000 · everything else denied")
        app._write_line("[plan] 3 tasks · approved")
        await capture(pilot, "setup", 1.0)

        app.models.discover_models = lambda _provider_id: []  # type: ignore[method-assign]
        app.run_worker(app._open_model_picker("openai"), exclusive=True)
        await app.workers.wait_for_complete()
        await capture(pilot, "model-metadata", 1.4)
        await pilot.press("enter")
        await pilot.pause()

        await app._open_connect()
        await capture(pilot, "provider-health", 1.2)
        await pilot.press("escape")
        await pilot.pause()

        app._switch_view("view-ops")
        await capture(pilot, "plan", 1.0)

        app._switch_view("view-scope")
        await pilot.press("enter")
        await capture(pilot, "scope-read-only", 1.3)
        await pilot.press("escape")
        await pilot.press("x")
        await pilot.pause()
        app._scope_edit(add=["juice-shop.local"])
        assert not app.operation or not app.operation.scope.excludes

        command_input = app.query_one("#command-input", Input)
        typing = (("typing-1", 14), ("typing-2", 31), ("typing-3", len(COMMAND[language])))
        for name, length in typing:
            command_input.value = COMMAND[language][:length]
            await capture(pilot, name, 0.18)
        command_input.value = ""
        app._write_user_message(COMMAND[language])
        app._write_line("[agent] I will fetch one in-scope page and preserve the response.")
        await capture(pilot, "proposal", 0.7)

        approval = kernel.request_approval(
            operation.id,
            "tool.run research.read http://juice-shop.local:3000/#/search?q=demo",
            RiskClass.R2,
            reason="Fetch one page inside the approved scope",
        )
        app._write_entity_line(
            "◆ Approval required · R2", "approval", approval.id, "research.read · review"
        )
        app._refresh_chrome()
        app._inspect_full("approval", approval.id)
        await capture(pilot, "approval-detail", 1.3)

        kernel.approve(approval.id, decided_by="operator")
        await pilot.press("escape")
        app._write_line("[approval] approved by operator · scope re-checked")
        run = ToolRun(
            operation_id=operation.id,
            tool_id="research.read",
            tool_version=1,
            status=ToolRunStatus.COMPLETED,
            exit_code=0,
            parameters={"url": "http://juice-shop.local:3000/#/search?q=demo"},
        )
        services[4].runs.add_run(
            run,
            OperationEvent(
                operation_id=operation.id,
                event_type="tool.run.completed",
                payload={"run_id": run.id},
            ),
        )
        app._write_tool_block(
            "⚙ research.read http://juice-shop.local:3000/#/search?q=demo — exit 0 · 3 lines",
            0,
            TOOL_OUTPUT,
            "",
            run_id=run.id,
            duration_s=0.8,
        )
        artifact = kernel.register_artifact(
            operation.id,
            ArtifactKind.COMMAND_OUTPUT,
            TOOL_OUTPUT,
            summary="Raw HTML from the in-scope search page",
            task_id="step1",
        )
        app._refresh_chrome()
        await capture(pilot, "evidence", 1.2)

        finding = kernel.create_finding(
            operation.id,
            "Reflected HTML injection in search",
            FindingSeverity.MEDIUM,
            summary="The q parameter is returned as raw HTML in the results heading.",
            remediation="Escape user-controlled text before inserting it into the response.",
        )
        kernel.attach_evidence(finding.id, artifact.id)
        app._write_notice(
            "◆ Candidate finding · medium · evidence attached",
            kind="finding",
            ref=finding.id,
            label="open finding",
        )
        await capture(pilot, "candidate", 1.0)
        app._switch_view("view-bounty")
        await capture(pilot, "evidence-view", 1.1)
        app._show_finding_detail(finding.id)
        await capture(pilot, "finding-detail", 1.4)

        kernel.validate_finding(finding.id)
        await pilot.press("escape")
        app._write_line(f"[finding] {finding.id} · validated · evidence={artifact.id[:12]}…")
        kernel.complete_task(operation.id, "step1")
        app._refresh_chrome()
        await capture(pilot, "validated-next-action", 1.0)

        await pilot.press("f2")
        await capture(pilot, "status-usage", 1.3)
        await pilot.press("escape")
        app._show_more_views()
        await capture(pilot, "more-views", 1.0)
        await pilot.press("escape")

        app._switch_view("journal")
        app.query_one(ToolHeader).focus()
        await pilot.press("c")
        await capture(pilot, "keyboard-copy", 0.9)

        app._handle_command("/ascii")
        await capture(pilot, "ascii-evidence-rail", 1.2)
        app._handle_command("/ascii")

        for status in (
            OperationStatus.PLANNING,
            OperationStatus.APPROVAL,
            OperationStatus.EXECUTION,
            OperationStatus.VERIFICATION,
        ):
            operations.transition(operation.id, status)
        for task_id in ("step2", "step3"):
            kernel.start_task(operation.id, task_id)
            kernel.complete_task(operation.id, task_id, force=True)
        report = reports.generate(operation.id, format=ReportFormat.MARKDOWN)
        app.operation = operations.get(operation.id)
        app._show_reports()
        app._write_notice(
            f"✓ Report ready · Markdown · 1 validated finding · sha256 {report.sha256[:12]}…"
        )
        app._refresh_chrome()
        await capture(pilot, "report", 2.4)
        await pilot.press("ctrl+c")

    report_path = Path(reports.reports.report_root) / operation.id / f"{report.id}.md"
    report_text = report_path.read_text(encoding="utf-8")
    assert "Reflected HTML injection in search" in report_text
    assert "q parameter is returned as raw HTML" in report_text
    return frames


def encode(frames: list[Frame], output: Path, width: int, fps: int) -> None:
    """Rasterize the SVG screens and encode a compact, infinitely looping GIF."""
    if shutil.which("rsvg-convert") is None:
        raise RuntimeError("rsvg-convert not found")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found")

    timeline: list[str] = []
    rasterized: list[Frame] = []
    for svg, duration in frames:
        png = svg.with_suffix(".png")
        subprocess.run(
            ["rsvg-convert", "-w", str(width), str(svg), "-o", str(png)],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        rasterized.append((png, duration))
        timeline.extend((f"file '{png.as_posix()}'", f"duration {duration:.2f}"))
    timeline.append(f"file '{rasterized[-1][0].as_posix()}'")
    concat = frames[0][0].parent / "timeline.txt"
    concat.write_text("\n".join(timeline) + "\n", encoding="utf-8")

    filters = (
        f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];"
        "[a]palettegen=max_colors=64:stats_mode=diff[p];"
        "[b][p]paletteuse=dither=none:diff_mode=rectangle"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat),
            "-filter_complex",
            filters,
            "-loop",
            "0",
            str(output),
        ],
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lang", choices=["en", "ru"], default="en")
    parser.add_argument("--width", type=int, default=1100)
    parser.add_argument("--fps", type=int, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or ASSETS / f"samurai-demo.{args.lang}.gif"
    try:
        with tempfile.TemporaryDirectory(prefix="samurai-demo-") as temporary:
            directory = Path(temporary)
            (directory / "home").mkdir()
            frames = asyncio.run(render_frames(args.lang, directory))
            encode(frames, output, args.width, args.fps)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    size = output.stat().st_size / (1024 * 1024)
    print(f"{output} · {len(frames)} scenes · {size:.2f} MiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
