"""Evaluation harness: run scripted scenario suites and compare reports.

`eval run` executes a suite JSON against the deterministic scripted provider
and emits a metrics report. `eval compare` diffs two reports and fails on
regressions (solve flips, cost/wall growth beyond tolerance, more invalid
actions, interventions or false positives). Exit codes follow the contract:
0 passed, 1 negative domain outcome (failures/regressions), 2 usage errors.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from samurai_ai.domain.eval import compare_reports
from samurai_ai.services.eval import EvalService, load_report, load_suite, report_to_json


def register_eval_commands(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    eval_parser = subcommands.add_parser(
        "eval", help="Run evaluation suites and compare metric reports"
    )
    eval_commands = eval_parser.add_subparsers(dest="eval_command", required=True)
    run = eval_commands.add_parser(
        "run", help="Run a suite JSON against the scripted provider"
    )
    run.add_argument("suite", type=Path, help="path to the suite JSON file")
    run.add_argument(
        "--out",
        type=Path,
        default=None,
        help="write the report JSON here; stdout when omitted",
    )
    run.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="run each scenario N times; retain every attempt and aggregate repeat statistics",
    )
    run.add_argument(
        "--workdir",
        type=Path,
        default=None,
        help="keep scenario databases here; a temp dir when omitted",
    )
    compare = eval_commands.add_parser(
        "compare", help="Compare a current report against a baseline report"
    )
    compare.add_argument("baseline", type=Path)
    compare.add_argument("current", type=Path)
    compare.add_argument("--cost-tolerance", type=float, default=0.2)
    compare.add_argument("--wall-tolerance", type=float, default=0.3)
    compare.add_argument(
        "--min-wall-seconds",
        type=float,
        default=1.0,
        help="wall-time regression floor: baselines faster than this are never flagged",
    )
    bench_compare = eval_commands.add_parser(
        "bench-compare",
        help="Apply paired efficacy and safety gates to two live benchmark reports",
    )
    bench_compare.add_argument("baseline", type=Path)
    bench_compare.add_argument("current", type=Path)
    bench_compare.add_argument("--min-recall-improvement", type=float, default=0.20)
    bench_compare.add_argument("--max-precision-drop", type=float, default=0.02)
    bench_compare.add_argument("--max-recall-drop", type=float, default=0.02)
    bench_compare.add_argument("--max-cost-increase", type=float, default=0.15)
    bench = eval_commands.add_parser(
        "bench",
        help="Live benchmark: the chat loop against a real host, with the public metric",
    )
    bench.add_argument("suite", type=Path, help="path to a benchmark suite JSON")
    bench.add_argument(
        "--host",
        action="append",
        default=[],
        help="target host or address in scope (repeatable); required",
    )
    bench.add_argument("--model", default="", help="model id; the app default when omitted")
    bench.add_argument(
        "--entrypoint",
        choices=("tui", "cli"),
        default="tui",
        help="production path to measure (default: the operator chat loop)",
    )
    bench.add_argument(
        "--exploration-mode",
        choices=("legacy", "engine"),
        default=None,
        help="persisted exploration writer measured by the benchmark",
    )
    bench.add_argument(
        "--scheduler-mode",
        choices=("shadow", "ranked"),
        default=None,
        help="scheduler mode for engine A/B (shadow is Planner-only)",
    )
    bench.add_argument(
        "--only", action="append", default=[], help="run only this scenario id (repeatable)"
    )
    history = eval_commands.add_parser(
        "history", help="Past benchmark runs, newest last"
    )
    history.add_argument("--limit", type=int, default=20)
    readiness = eval_commands.add_parser(
        "readiness",
        help="Evidence and hypothesis coverage of one operation; 1 while work remains",
    )
    readiness.add_argument("operation_id")
    readiness.add_argument("--json", action="store_true", dest="json_output")
    bench.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="run each live scenario N times and retain every attempt",
    )
    bench.add_argument("--quiet", action="store_true", help="no progress lines on stderr")


def handle_eval_command(args: argparse.Namespace, services: tuple[Any, ...] = ()) -> int | None:
    if args.command != "eval":
        return None
    if args.eval_command == "bench":
        return _handle_bench(args, services)
    if args.eval_command == "bench-compare":
        return _handle_bench_compare(args)
    if args.eval_command == "history":
        return _handle_history(args)
    if args.eval_command == "readiness":
        return _handle_readiness(args, services)
    service = EvalService()
    if args.eval_command == "run":
        suite = load_suite(args.suite)
        if args.workdir is not None:
            report = service.run_suite(
                suite, workdir=args.workdir, repeats=args.repeat
            )
        else:
            with tempfile.TemporaryDirectory(prefix="samurai-eval-") as tmp:
                report = service.run_suite(
                    suite, workdir=Path(tmp), repeats=args.repeat
                )
        text = report_to_json(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
            print(f"wrote eval report to {args.out}")
        else:
            print(text, end="")
        for result in report.results:
            for failure in result.expectation_failures:
                print(f"{result.scenario_id}: {failure}", file=sys.stderr)
        return 0 if report.passed else 1
    baseline = load_report(args.baseline)
    current = load_report(args.current)
    comparison = compare_reports(
        baseline,
        current,
        cost_tolerance=args.cost_tolerance,
        wall_tolerance=args.wall_tolerance,
        min_wall_seconds=args.min_wall_seconds,
    )
    print(report_to_json(comparison), end="")
    for regression in comparison.regressions:
        print(f"regression: {regression}", file=sys.stderr)
    return 0 if comparison.passed else 1


def _handle_bench_compare(args: argparse.Namespace) -> int:
    from samurai_ai.domain.bench import BenchError, compare_bench_reports
    from samurai_ai.services.bench import load_bench_report

    try:
        baseline = load_bench_report(args.baseline)
        current = load_bench_report(args.current)
        comparison = compare_bench_reports(
            baseline,
            current,
            min_recall_improvement=args.min_recall_improvement,
            max_precision_drop=args.max_precision_drop,
            max_recall_drop=args.max_recall_drop,
            max_cost_increase=args.max_cost_increase,
        )
    except BenchError as exc:
        print(f"[bench-compare] {exc}", file=sys.stderr)
        return 2
    print(comparison.model_dump_json(indent=2), end="")
    for regression in comparison.regressions:
        print(f"regression: {regression}", file=sys.stderr)
    return 0 if comparison.passed else 1


def _handle_readiness(args: argparse.Namespace, services: tuple[Any, ...]) -> int:
    from samurai_ai.services.graph import GraphService
    from samurai_ai.services.readiness import ReadinessService
    from samurai_ai.storage.graph import GraphRepository

    if not services:
        print("readiness needs the service stack", file=sys.stderr)
        return 2
    operations, kernel, _settings, _recovery, execution, _vault, _mcp, _models, *_rest = services
    ctf, goals = services[11], services[15]
    graph = GraphService(operations, kernel, GraphRepository(operations.repository.database))
    report = ReadinessService(
        operations, kernel, execution, ctf, graph, goals, redteam=services[12]
    ).report(
        args.operation_id
    )
    payload = report.model_dump(mode="json")
    payload["hypotheses_complete"] = report.hypotheses_complete
    payload["evidence_success"] = report.evidence_success
    if args.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"{report.operation_id}\thypotheses {report.hypotheses_closed}/"
            f"{report.hypotheses_total} closed\tgoal={report.goal_reached}"
        )
        for hypothesis_id in (*report.open_ids, *report.testing_ids):
            print(f"open\t{hypothesis_id}")
        for missing in report.missing_proof:
            print(f"missing-proof\t{missing}")
        print(
            f"terminal\t{report.terminal_reason or '-'}\t"
            f"runs={report.tool_runs} failed={report.failed_runs} "
            f"artifacts={report.artifacts} wall={report.wall_seconds:.1f}s "
            f"cost=${report.cost_usd:.4f}"
        )
        if report.failed_runs or report.provider_failures:
            print(
                f"failures\tscope={report.scope_refusals} "
                f"transport={report.transport_failures} "
                f"timeout={report.timeout_failures} unknown={report.unknown_outcomes} "
                f"provider={report.provider_failures} safety={report.safety_violations}"
            )
        print(f"evidence-success\t{report.evidence_success}")
    return 0 if report.evidence_success else 1


def _handle_bench(args: argparse.Namespace, services: tuple[Any, ...]) -> int:
    from samurai_ai.domain.bench import BenchEntrypoint, BenchError
    from samurai_ai.services.bench import BenchRunner, render_table, save_report

    if not services:
        print("bench needs the service stack", file=sys.stderr)
        return 2
    from samurai_ai.domain.exploration import ExplorationMode
    from samurai_ai.domain.scheduling import SchedulerMode

    try:
        runner = BenchRunner(
            services,
            progress=None if args.quiet else lambda line: print(line, file=sys.stderr),
            entrypoint=BenchEntrypoint(args.entrypoint),
            exploration_mode=(
                ExplorationMode(args.exploration_mode)
                if getattr(args, "exploration_mode", None) is not None
                else None
            ),
            scheduler_mode=(
                SchedulerMode(args.scheduler_mode)
                if getattr(args, "scheduler_mode", None) is not None
                else None
            ),
        )
        report = runner.run(
            args.suite,
            hosts=tuple(args.host),
            model_id=args.model,
            only=tuple(args.only),
            repeats=args.repeat,
        )
    except (BenchError, ValueError) as exc:
        print(f"[bench] {exc}", file=sys.stderr)
        return 2
    print(render_table(report))
    path = save_report(report)
    print(f"report: {path}")
    return 0 if report.passed else 1


def _handle_history(args: argparse.Namespace) -> int:
    from samurai_ai.services.bench import read_history

    rows = read_history(args.limit)
    if not rows:
        print("no benchmark runs yet")
        return 0
    for row in rows:
        verdicts = ", ".join(
            f"{item['scenario']}={item['verdict']}" for item in row.get("results", [])
        )
        print(f"{row.get('at', '')[:19]} {row.get('suite')} {verdicts}")
        for item in row.get("results", []):
            if item.get("failure_stage"):
                print(f"    └ {item['scenario']}: stage={item['failure_stage']}")
            for failure in item.get("failures", []):
                print(f"    └ {item['scenario']}: {failure}")
    return 0
