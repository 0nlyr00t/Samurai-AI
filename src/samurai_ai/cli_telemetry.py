from __future__ import annotations

import argparse
import json
from datetime import datetime
from typing import Any

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.telemetry import SiemBackend, SiemQueryContract
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.siem import SiemQueryService
from samurai_ai.services.telemetry import TelemetryService
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.redteam import RedTeamRepository
from samurai_ai.storage.telemetry import TelemetryRepository


def register_telemetry_commands(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    telemetry = subcommands.add_parser(
        "telemetry", help="Evidence-backed Red Team telemetry correlation"
    )
    commands = telemetry.add_subparsers(dest="telemetry_command", required=True)

    plan = commands.add_parser("plan", help="Create an immutable offline correlation plan")
    plan.add_argument("operation_id")
    plan.add_argument("step_id")
    plan.add_argument("attack_run_id")
    _window_arguments(plan)
    plan.add_argument("--attack-reproduction", action="append", default=[])
    plan.add_argument(
        "--attack-reproduction-kind",
        choices=[EvidenceKind.ARTIFACT.value, EvidenceKind.TRAFFIC.value],
        default=EvidenceKind.ARTIFACT.value,
    )
    plan.add_argument("--capability-id", default=None)

    correlate = commands.add_parser(
        "correlate", help="Correlate one operation-owned telemetry artifact"
    )
    correlate.add_argument("operation_id")
    correlate.add_argument("plan_id")
    correlate.add_argument("source_artifact_id")

    outcomes = commands.add_parser("outcomes", help="List persisted detection outcomes")
    outcomes.add_argument("operation_id")
    show = commands.add_parser("show", help="Show one detection outcome")
    show.add_argument("operation_id")
    show.add_argument("outcome_id")

    siem = commands.add_parser(
        "siem-render", help="Render a fixed read-only SIEM query without transport"
    )
    siem.add_argument("operation_id")
    siem.add_argument("--backend", required=True, choices=[item.value for item in SiemBackend])
    siem.add_argument("--credential-ref", required=True)
    siem.add_argument("--index", default="telemetry")
    _window_arguments(siem)


def handle_telemetry_command(
    args: argparse.Namespace,
    operations: OperationService,
    kernel: KernelService,
    vault: VaultService,
) -> int | None:
    if args.command != "telemetry":
        return None
    service = TelemetryService(
        operations,
        kernel,
        RedTeamRepository(operations.repository.database),
        TelemetryRepository(operations.repository.database),
        vault=vault,
    )
    if args.telemetry_command == "plan":
        refs = (
            EvidenceRef(
                kind=EvidenceKind.RUN,
                id=args.attack_run_id,
                role=EvidenceRole.SOURCE,
            ),
            *(
                EvidenceRef(
                    kind=EvidenceKind(args.attack_reproduction_kind),
                    id=artifact_id,
                    role=EvidenceRole.REPRODUCTION,
                )
                for artifact_id in args.attack_reproduction
            ),
        ) if args.attack_reproduction else ()
        plan = service.create_plan(
            args.operation_id,
            args.step_id,
            args.attack_run_id,
            technique_id=args.technique,
            expected_event_types=tuple(args.event_type),
            window_start=_timestamp(args.window_start),
            window_end=_timestamp(args.window_end),
            correlation=_correlation(args.correlation),
            attack_evidence_refs=refs,
            capability_id=args.capability_id,
        )
        _emit(plan.model_dump(mode="json"), args.json_output)
        return 0
    if args.telemetry_command == "correlate":
        outcome = service.correlate(
            args.operation_id, args.plan_id, args.source_artifact_id
        )
        _emit(outcome.model_dump(mode="json"), args.json_output)
        return 0
    if args.telemetry_command == "outcomes":
        outcomes = service.outcomes(args.operation_id)
        _emit(
            [outcome.model_dump(mode="json") for outcome in outcomes],
            args.json_output,
        )
        return 0
    if args.telemetry_command == "show":
        outcome = service.get_outcome(args.operation_id, args.outcome_id)
        _emit(outcome.model_dump(mode="json"), args.json_output)
        return 0
    contract = SiemQueryContract(
        operation_id=args.operation_id,
        backend=SiemBackend(args.backend),
        credential_ref=args.credential_ref,
        index=args.index,
        technique_id=args.technique,
        expected_event_types=tuple(args.event_type),
        window_start=_timestamp(args.window_start),
        window_end=_timestamp(args.window_end),
        correlation=_correlation(args.correlation),
    )
    rendered = SiemQueryService(operations, vault.repository).render(contract)
    _emit(rendered.model_dump(mode="json"), args.json_output)
    return 0


def _window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--technique", required=True)
    parser.add_argument("--event-type", action="append", default=[])
    parser.add_argument("--window-start", required=True)
    parser.add_argument("--window-end", required=True)
    parser.add_argument(
        "--correlation",
        action="append",
        default=[],
        metavar="FIELD=VALUE",
    )


def _correlation(items: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator or not key or not value:
            raise ValueError("correlation must use FIELD=VALUE")
        if key in result and result[key] != value:
            raise ValueError("conflicting repeated correlation field")
        result[key] = value
    return result


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _emit(payload: Any, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, dict):
        emitted = False
        for key in ("id", "verdict", "reason", "backend", "template"):
            if key in payload:
                print(f"{key}\t{payload[key]}")
                emitted = True
        if not emitted:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for item in payload:
        print(
            f"{item.get('id', '')}\t{item.get('verdict', '')}\t{item.get('reason', '')}"
        )


__all__ = ["handle_telemetry_command", "register_telemetry_commands"]
