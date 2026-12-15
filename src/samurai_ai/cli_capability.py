from __future__ import annotations

import argparse
import json
from typing import Any

from samurai_ai.domain.capability_graph import (
    HEALTH_REASON_CODES,
    AccessContext,
    SessionHealthState,
)
from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.killchain import CapabilityKind, CapabilityPredicate
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.operations import OperationService

_KINDS = {
    "credential-acquired": CapabilityKind.CREDENTIAL_ACQUIRED,
    "authenticated-session": CapabilityKind.AUTHENTICATED_SESSION,
    "command-execution": CapabilityKind.COMMAND_EXECUTION,
    "privilege-level": CapabilityKind.PRIVILEGE_LEVEL,
    "data-read": CapabilityKind.DATA_READ,
    "data-write": CapabilityKind.DATA_WRITE,
}
_PREDICATES = {
    CapabilityKind.CREDENTIAL_ACQUIRED: CapabilityPredicate.CREDENTIAL_OBSERVED,
    CapabilityKind.AUTHENTICATED_SESSION: CapabilityPredicate.SESSION_OPEN,
    CapabilityKind.COMMAND_EXECUTION: CapabilityPredicate.COMMAND_SUCCEEDED,
    CapabilityKind.PRIVILEGE_LEVEL: CapabilityPredicate.PRIVILEGE_PROVEN,
    CapabilityKind.DATA_READ: CapabilityPredicate.DATA_READ_OBSERVED,
    CapabilityKind.DATA_WRITE: CapabilityPredicate.DATA_WRITE_OBSERVED,
}


def register_capability_commands(
    subcommands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    capability = subcommands.add_parser(
        "capability", help="Evidence-backed access capabilities and follow-up drafts"
    )
    commands = capability.add_subparsers(dest="capability_command", required=True)

    achieve = commands.add_parser("achieve", help="Journal a typed proven access capability")
    achieve.add_argument("operation_id")
    achieve.add_argument("kind", choices=tuple(_KINDS))
    achieve.add_argument("phase")
    _evidence_arguments(achieve)
    achieve.add_argument("--actor", default="operator")
    achieve.add_argument("--credential-ref", default=None)
    achieve.add_argument("--identity-id", default=None)
    achieve.add_argument("--session-id", default=None)
    achieve.add_argument("--asset", default=None)
    achieve.add_argument("--before-identity-id", default=None)
    achieve.add_argument("--after-identity-id", default=None)
    achieve.add_argument("--before-privilege", default=None)
    achieve.add_argument("--after-privilege", default=None)

    observe = commands.add_parser(
        "observe",
        help="Journal an observed service response (the first chain step; no session yet)",
    )
    observe.add_argument("operation_id")
    observe.add_argument("phase", nargs="?", default="recon")
    observe.add_argument("--source-run", required=True)
    observe.add_argument("--source-artifact", default=None)
    observe.add_argument("--subject", default="")
    observe.add_argument("--actor", default="operator")

    health = commands.add_parser("health", help="Record evidence-backed session health")
    health.add_argument("operation_id")
    health.add_argument("session_id")
    health.add_argument(
        "state",
        choices=[
            state.value
            for state in SessionHealthState
            if state is not SessionHealthState.OPEN
        ],
    )
    _evidence_arguments(health)
    health.add_argument("--actor", default="operator")
    health.add_argument("--reason", required=True, choices=sorted(HEALTH_REASON_CODES))

    graph = commands.add_parser("graph", help="Show the redacted access graph")
    graph.add_argument("operation_id")
    drafts = commands.add_parser("drafts", help="List capability-derived hypotheses")
    drafts.add_argument("operation_id")
    open_draft = commands.add_parser("open", help="Explicitly open one in-scope draft")
    open_draft.add_argument("operation_id")
    open_draft.add_argument("task_id")
    open_draft.add_argument("draft_id")


def handle_capability_command(
    args: argparse.Namespace,
    operations: OperationService,
    kernel: KernelService,
) -> int | None:
    if args.command != "capability":
        return None
    service = KillchainService(operations, kernel)
    if args.capability_command == "achieve":
        kind = _KINDS[args.kind]
        access = AccessContext(
            credential_ref=args.credential_ref,
            identity_id=args.identity_id,
            session_id=args.session_id,
            asset=args.asset,
            before_identity_id=args.before_identity_id,
            after_identity_id=args.after_identity_id,
            before_privilege=args.before_privilege,
            after_privilege=args.after_privilege,
        )
        capability = service.achieve_access(
            args.operation_id,
            kind,
            args.phase,
            _refs(args),
            _PREDICATES[kind],
            access,
            actor=args.actor,
        )
        _emit(capability.model_dump(mode="json"), args.json_output)
        return 0
    if args.capability_command == "observe":
        # the typed kinds all need a session; a bare service response has none, so
        # this is the legacy service_observed capability the easy chain step proves
        refs = [EvidenceRef(kind=EvidenceKind.RUN, id=args.source_run, role=EvidenceRole.SOURCE)]
        if args.source_artifact:
            refs.append(
                EvidenceRef(
                    kind=EvidenceKind.ARTIFACT,
                    id=args.source_artifact,
                    role=EvidenceRole.REPRODUCTION,
                )
            )
        capability = service.achieve(
            args.operation_id,
            CapabilityKind.SERVICE_OBSERVED,
            args.phase,
            tuple(refs),
            CapabilityPredicate.SERVICE_RESPONSE,
            subject=args.subject,
            actor=args.actor,
        )
        _emit(capability.model_dump(mode="json"), args.json_output)
        return 0
    if args.capability_command == "health":
        transition = service.record_session_health(
            args.operation_id,
            args.session_id,
            SessionHealthState(args.state),
            _refs(args),
            actor=args.actor,
            reason=args.reason,
        )
        _emit(transition.model_dump(mode="json"), args.json_output)
        return 0
    if args.capability_command == "graph":
        snapshot = service.access_snapshot(args.operation_id)
        _emit(snapshot.model_dump(mode="json"), args.json_output)
        return 0
    if args.capability_command == "drafts":
        drafts = service.access_snapshot(args.operation_id).drafts
        _emit([draft.model_dump(mode="json") for draft in drafts], args.json_output)
        return 0
    intent = service.create_access_hypothesis(
        args.operation_id, args.task_id, args.draft_id
    )
    _emit(intent.model_dump(mode="json"), args.json_output)
    return 0


def _evidence_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source-run", required=True)
    parser.add_argument("--reproduction", required=True)
    parser.add_argument(
        "--reproduction-kind",
        choices=[EvidenceKind.ARTIFACT.value, EvidenceKind.TRAFFIC.value],
        default=EvidenceKind.ARTIFACT.value,
    )


def _refs(args: argparse.Namespace) -> tuple[EvidenceRef, ...]:
    return (
        EvidenceRef(
            kind=EvidenceKind.RUN, id=args.source_run, role=EvidenceRole.SOURCE
        ),
        EvidenceRef(
            kind=EvidenceKind(args.reproduction_kind),
            id=args.reproduction,
            role=EvidenceRole.REPRODUCTION,
        ),
    )


def _emit(payload: Any, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, dict):
        emitted = False
        for key in ("id", "kind", "phase", "state", "session_id"):
            if key in payload:
                print(f"{key}\t{payload[key]}")
                emitted = True
        if not emitted:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


__all__ = ["handle_capability_command", "register_capability_commands"]
