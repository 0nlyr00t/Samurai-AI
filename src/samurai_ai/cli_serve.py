"""`samurai serve` and the clients that attach to it.

The daemon owns the session; a client is a viewer or a writer, never the owner.
Losing a client is losing a window, not losing the work.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from samurai_ai.config import serve_pidfile_path, serve_socket_path
from samurai_ai.services.rpc.server import RpcServer
from samurai_ai.services.ssh_tunnel import DEFAULT_REMOTE_SOCKET

Command = Callable[[argparse.Namespace], int]


def add_serve_commands(subcommands: Any, add_parser: Callable[..., Any]) -> None:
    serve = add_parser("serve", help="Run the session daemon on a unix socket")
    serve.add_argument("--socket", default=argparse.SUPPRESS, help="socket path override")
    serve.add_argument("--ready-file", default=None, help="print the socket path here")
    serve.set_defaults(handler=_serve)

    attach = add_parser("attach", help="Follow an operation's event stream")
    attach.add_argument("operation_id")
    attach.add_argument("--from", dest="from_seq", type=int, default=0)
    attach.add_argument("--socket", default=argparse.SUPPRESS)
    attach.add_argument(
        "--ssh",
        default=None,
        metavar="[USER@]HOST[:PORT]",
        help="reach the daemon over an SSH-forwarded socket",
    )
    attach.add_argument("--remote-socket", default=None)
    attach.add_argument(
        "--ssh-arg",
        action="append",
        default=[],
        dest="ssh_args",
        metavar="ARG",
        help="extra argument for ssh, e.g. -o StrictHostKeyChecking=accept-new",
    )
    attach.add_argument("--once", action="store_true", help="print the backlog and exit")
    attach.set_defaults(handler=_attach)

    send = add_parser("send", help="Write into a running session")
    send.add_argument("operation_id")
    what = send.add_mutually_exclusive_group(required=True)
    what.add_argument("--message", help="a note to the journal")
    what.add_argument("--approve", nargs="?", const="", help="approve the pending step")
    what.add_argument("--reject", nargs="?", const="", help="decline the pending step")
    what.add_argument("--answer", metavar="CALL_ID", help="answer an agent's questions")
    send.add_argument("--pick", action="append", default=[], metavar="ID=LABEL")
    send.add_argument("--custom", action="append", default=[], metavar="ID=TEXT")
    send.add_argument("--socket", default=argparse.SUPPRESS)
    send.add_argument("--ssh", default=None, metavar="[USER@]HOST[:PORT]")
    send.add_argument("--remote-socket", default=None)
    send.add_argument(
        "--ssh-arg",
        action="append",
        default=[],
        dest="ssh_args",
        metavar="ARG",
        help="extra argument for ssh, e.g. -o StrictHostKeyChecking=accept-new",
    )
    send.set_defaults(handler=_send)

    tunnel = add_parser(
        "tunnel", help="Hold an SSH forward to a remote daemon socket"
    )
    tunnel.add_argument("destination", metavar="[USER@]HOST[:PORT]")
    tunnel.add_argument("--remote-socket", default=None)
    tunnel.add_argument(
        "--ssh-arg",
        action="append",
        default=[],
        dest="ssh_args",
        metavar="ARG",
        help="extra argument for ssh, e.g. -o StrictHostKeyChecking=accept-new",
    )
    tunnel.set_defaults(handler=_tunnel)

    call = add_parser("call", help="Call a session method with JSON params")
    call.add_argument("method")
    call.add_argument("--params", default="{}")
    call.add_argument("--socket", default=argparse.SUPPRESS)
    call.add_argument("--ssh", default=None, metavar="[USER@]HOST[:PORT]")
    call.add_argument("--remote-socket", default=None)
    call.add_argument(
        "--ssh-arg",
        action="append",
        default=[],
        dest="ssh_args",
        metavar="ARG",
        help="extra argument for ssh, e.g. -o StrictHostKeyChecking=accept-new",
    )
    call.add_argument("--read-only", action="store_true")
    call.set_defaults(handler=_call)


@contextmanager
def _connection_socket(args: argparse.Namespace) -> Iterator[Path]:
    """A local socket path: either given, default, or opened through SSH."""
    remote = getattr(args, "ssh", None)
    if not remote:
        yield _socket_of(args)
        return
    from samurai_ai.services.ssh_tunnel import Destination, SshTunnel

    local = Path(tempfile.mkdtemp(prefix="smr-")) / "s.sock"
    tunnel = SshTunnel(
        Destination.parse(remote),
        local,
        remote_socket=getattr(args, "remote_socket", None) or DEFAULT_REMOTE_SOCKET,
        extra_args=tuple(getattr(args, "ssh_args", ()) or ()),
    )
    try:
        print(f"tunnel: {remote}", file=sys.stderr)
        yield tunnel.open()
    finally:
        tunnel.close()


def _socket_of(args: argparse.Namespace) -> Path:
    """`--socket` works both before and after the command."""
    given = getattr(args, "socket", None)
    return Path(given) if given else serve_socket_path()


def _reconcile_interrupted(
    services: Any, journal: Any, repository: Any
) -> None:
    """A run the previous daemon owned is gone: say `unknown`, do not retry it.

    Re-running a command whose result nobody saw is a second side effect, so the
    interrupted runs are marked failed with an explicit unknown flag and the
    reconciliation is journaled once per operation that had any.
    """
    from samurai_ai.domain.operations import OperationEvent
    from samurai_ai.storage.execution import ToolRunRepository

    execution = services[4]
    if execution is None:
        return
    runs: ToolRunRepository = execution.runs
    for operation in repository.list_all():
        marked = runs.mark_in_flight_failed(operation.id, actor="daemon-restart")
        if not marked:
            continue
        repository.append_event(
            OperationEvent(
                operation_id=operation.id,
                event_type="agent.run.unknown",
                payload={"runs": marked, "reason": "the daemon stopped before the result"},
            )
        )


# -- daemon ---------------------------------------------------------------
def _build_methods(database_path: Path | None) -> tuple[RpcServer, Any]:
    from samurai_ai.cli import _make_services
    from samurai_ai.domain.kernel import ApprovalStatus
    from samurai_ai.domain.operations import OperationEvent
    from samurai_ai.services.rpc.approvals import ApprovalWaiter
    from samurai_ai.services.rpc.peer import Peer
    from samurai_ai.services.rpc.runs import RunBusy, RunHandle, RunRegistry
    from samurai_ai.services.rpc.server import EventFeed, MethodError, RpcServer

    services = _make_services(database_path)
    operations = services[0]
    repository = operations.repository
    swarm_service = services[14]
    questions_service = services[21]
    kernel_service = services[1]

    def journal(operation_id: str, event_type: str, payload: dict[str, Any]) -> None:
        from samurai_ai.domain.operations import OperationEvent

        repository.append_event(
            OperationEvent(
                operation_id=operation_id, event_type=event_type, payload=payload
            )
        )

    def still_pending(approval_id: str) -> bool:
        """Read the approval fresh: another process may have decided it."""
        approval = kernel_service.kernel.get_approval(approval_id)
        return approval is None or approval.status is ApprovalStatus.PENDING

    waiter = ApprovalWaiter(still_pending)

    async def work(handle: RunHandle) -> Any:
        """Drive the operation's persisted writer, never a process-global mode."""
        from samurai_ai.domain.exploration import ExplorationMode
        from samurai_ai.domain.swarm import SwarmStatus

        if (
            operations.exploration_writer(handle.operation_id).exploration_mode
            is ExplorationMode.ENGINE
        ):
            # Structured planning requires an existing approved model call. Ask
            # before constructing an engine or invoking its Planner, and keep the
            # wait bounded and cancellable like the rest of the daemon run.
            approval = await asyncio.to_thread(
                swarm_service.prepare_model_approval,
                handle.operation_id,
                handle.route,
            )
            waited = 0.0
            while still_pending(approval.id):
                if handle.stop_event.is_set() or waited >= waiter.wait_seconds:
                    return SwarmStatus.FAILED
                await asyncio.sleep(waiter.poll_seconds)
                waited += waiter.poll_seconds
            decided = kernel_service.kernel.get_approval(approval.id)
            if (
                handle.stop_event.is_set()
                or decided is None
                or decided.status is not ApprovalStatus.APPROVED
            ):
                return SwarmStatus.FAILED
            result = await asyncio.to_thread(
                swarm_service.drive_engine,
                handle.operation_id,
                handle.route,
                created_by=handle.created_by,
                approval_id=approval.id,
                approval_resolver=waiter,
                stop_event=handle.stop_event,
                task_ids=handle.task_ids,
            )
            if result.reason:
                handle.detail = result.reason
            return result.outcome

        # Legacy behavior is intentionally unchanged: each swarm reaches only
        # the tasks ready when it starts, and no engine limits/waits leak in.
        while not handle.stop_event.is_set():
            candidates = swarm_service.ready_tasks(handle.operation_id)
            ready = [
                task
                for task in candidates
                if handle.task_ids is None or task.id in set(handle.task_ids)
            ]
            if not ready:
                return None
            await asyncio.to_thread(
                swarm_service.start,
                handle.operation_id,
                [task.id for task in ready],
                handle.route,
                created_by=handle.created_by,
                approval_resolver=waiter,
                stop_event=handle.stop_event,
            )
        return None

    runs = RunRegistry(work, journal)
    _reconcile_interrupted(services, journal, repository)

    async def operation_list(_peer: Peer, _params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"id": operation.id, "name": operation.name, "status": operation.status.value}
            for operation in operations.list_all()
        ]

    async def operation_show(_peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        operation = operations.get(str(params.get("operation_id") or ""))
        return operation.model_dump(mode="json")

    async def operation_snapshot(_peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        """The seq a fresh subscriber starts from: state first, then only news."""
        operation = operations.get(str(params.get("operation_id") or ""))
        events = repository.events(operation.id)
        return {"seq": events[-1].id or 0 if events else 0}

    async def events_subscribe(_peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        operation = operations.get(str(params.get("operation_id") or ""))
        return {"operation_id": operation.id, "from_seq": int(params.get("from_seq") or 0)}

    async def send_message(peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        text = str(params.get("message") or "").strip()
        if not text:
            raise MethodError("empty", "a message needs text")
        operation = operations.get(str(params.get("operation_id") or ""))
        repository.append_event(
            OperationEvent(
                operation_id=operation.id,
                event_type="operator.message",
                payload={"text": text, "peer": peer.label},
            )
        )
        return {"operation_id": operation.id, "text": text}

    async def run_start(peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        operation = operations.get(str(params.get("operation_id") or ""))
        route = [str(params.get("model_id") or "")]
        if not route[0]:
            raise MethodError("missing", "model_id is required")
        route += [str(item) for item in (params.get("fallbacks") or []) if item]
        task_ids = params.get("task_ids")
        from samurai_ai.domain.exploration import ExplorationMode

        writer = operations.exploration_writer(operation.id)
        if task_ids is not None and writer.exploration_mode is ExplorationMode.ENGINE:
            tasks = [str(task) for task in task_ids]
            if len(set(tasks)) != len(tasks):
                raise MethodError("invalid-selection", "duplicate task ids in selection")
        try:
            handle = runs.start(
                operation.id,
                route,
                [str(task) for task in task_ids] if task_ids else None,
                peer.label,
            )
        except RunBusy as exc:
            raise MethodError("busy", str(exc)) from exc
        return handle.as_frame()

    async def run_list(_peer: Peer, params: dict[str, Any]) -> list[dict[str, Any]]:
        return runs.listing(params.get("operation_id"))

    async def run_cancel(_peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        try:
            handle = runs.cancel(str(params.get("run_id") or ""))
        except KeyError as exc:
            raise MethodError("unknown-run", "no such run") from exc
        return handle.as_frame()

    async def approvals_list(_peer: Peer, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = kernel_service.kernel.list_approvals(
            str(params.get("operation_id") or ""), status=ApprovalStatus.PENDING
        )
        return [
            {"id": row.id, "action": row.action, "risk": row.risk_class.value}
            for row in rows
        ]

    async def approvals_decide(peer: Peer, params: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(params.get("approval_id") or "")
        if params.get("reject"):
            return kernel_service.reject(approval_id, peer.label).model_dump(mode="json")
        return kernel_service.approve(approval_id, peer.label).model_dump(mode="json")

    async def questions_list(_peer: Peer, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = questions_service.pending(str(params.get("operation_id") or ""))
        return [
            {"call_id": row.call_id, "id": row.id, "payload": json.loads(row.payload)}
            for row in rows
        ]

    async def questions_answer(peer: Peer, params: dict[str, Any]) -> list[dict[str, Any]]:
        from samurai_ai.services.questions import Answer

        answers = [
            Answer(
                id=str(item.get("id")),
                selected=tuple(item.get("selected") or ()),
                custom=str(item.get("custom") or ""),
            )
            for item in params.get("answers") or []
        ]
        if not answers:
            raise MethodError("empty", "an answer needs at least one question")
        rows = questions_service.answer(
            str(params.get("call_id") or ""), answers, peer.label
        )
        return [{"id": row.id, "status": row.status} for row in rows]

    server = RpcServer(EventFeed(repository.events_since))
    server.register("approvals.list", approvals_list)
    server.register("approvals.decide", approvals_decide, write=True)
    server.register("questions.list", questions_list)
    server.register("questions.answer", questions_answer, write=True)
    server.register("run.start", run_start, write=True)
    server.register("run.list", run_list)
    server.register("run.cancel", run_cancel, write=True)
    server.register("operation.list", operation_list)
    server.register("operation.show", operation_show)
    server.register("operation.snapshot", operation_snapshot)
    server.register("events.subscribe", events_subscribe)
    server.register("send.message", send_message, write=True)
    return server, runs


async def _run_daemon(args: argparse.Namespace) -> int:
    from samurai_ai.services.rpc.carriers import UnixSocketCarrier

    socket_path = _socket_of(args)
    server, runs = _build_methods(getattr(args, "db", None))
    carrier = UnixSocketCarrier(socket_path)
    await server.start()
    await carrier.start(server.serve)
    pidfile = serve_pidfile_path()
    await asyncio.to_thread(pidfile.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(pidfile.write_text, str(os.getpid()))
    if getattr(args, "ready_file", None):
        await asyncio.to_thread(Path(args.ready_file).write_text, str(socket_path))
    print(f"serving on {socket_path}", flush=True)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with_suppress = loop
        try:
            loop.add_signal_handler(signum, stop.set)
        except NotImplementedError:  # pragma: no cover - non-unix
            with_suppress.call_soon_threadsafe(stop.set)
    await stop.wait()
    await carrier.stop()
    await runs.drain()
    await server.aclose()
    pidfile.unlink(missing_ok=True)
    return 0


def _serve(args: argparse.Namespace) -> int:
    return asyncio.run(_run_daemon(args))


# -- clients --------------------------------------------------------------
async def _attach_async(args: argparse.Namespace, socket_path: Path) -> int:
    from samurai_ai.services.rpc.client import Client, RpcFailure, format_event

    try:
        client = await Client.connect(socket_path, client="attach", read_only=True)
    except RpcFailure as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        await client.subscribe(args.operation_id, args.from_seq)
        if not args.once:
            async for frame in client.stream():
                print(format_event(frame), flush=True)
            return 0
        # `--once`: print the backlog, then leave when the stream goes quiet
        while True:
            try:
                frame = await asyncio.wait_for(client.events.get(), 0.5)
            except TimeoutError:
                return 0
            if frame is None:
                return 0
            print(format_event(frame), flush=True)
    finally:
        await client.close()


def _attach(args: argparse.Namespace) -> int:
    with _connection_socket(args) as socket_path:
        args.socket = str(socket_path)
        return asyncio.run(_attach_async(args, socket_path))


async def _call_async(
    args: argparse.Namespace, *, read_only: bool
) -> tuple[int, Any]:
    from samurai_ai.services.rpc.client import Client, RpcFailure

    try:
        client = await Client.connect(args.socket_path, client="cli", read_only=read_only)
    except RpcFailure as exc:
        return 1, str(exc)
    try:
        return 0, await client.call(args.method, json.loads(args.params or "{}"))
    except RpcFailure as exc:
        return 1, str(exc)
    finally:
        await client.close()


async def _send_call(client: Any, args: argparse.Namespace) -> str:
    """One connection, one write: the shape the daemon expects per action."""
    if args.message is not None:
        await client.call(
            "send.message", {"operation_id": args.operation_id, "message": args.message}
        )
        return "sent"
    if args.approve is not None or args.reject is not None:
        reject = args.reject is not None
        approval_id = args.reject if reject else args.approve
        if not approval_id:
            listing = await client.call(
                "approvals.list", {"operation_id": args.operation_id}
            )
            if not listing:
                raise LookupError("nothing is pending")
            approval_id = listing[0]["id"]
        await client.call(
            "approvals.decide", {"approval_id": approval_id, "reject": reject}
        )
        return f"{'rejected' if reject else 'approved'} {approval_id}"
    answers: dict[str, dict[str, Any]] = {}
    for chunk in args.pick:
        ident, _, label = chunk.partition("=")
        answers.setdefault(ident, {"id": ident, "selected": []})["selected"].append(label)
    for chunk in args.custom:
        ident, _, text = chunk.partition("=")
        answers.setdefault(ident, {"id": ident, "selected": []})["custom"] = text
    rows = await client.call(
        "questions.answer", {"call_id": args.answer, "answers": list(answers.values())}
    )
    return f"answered {len(rows)} question(s)"


def _tunnel(args: argparse.Namespace) -> int:
    from samurai_ai.services.ssh_tunnel import Destination, SshTunnel, TunnelError

    local = Path(tempfile.mkdtemp(prefix="smr-")) / "s.sock"
    tunnel = SshTunnel(
        Destination.parse(args.destination),
        local,
        remote_socket=args.remote_socket or DEFAULT_REMOTE_SOCKET,
        extra_args=tuple(getattr(args, "ssh_args", ()) or ()),
    )
    try:
        tunnel.open()
    except TunnelError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(str(local), flush=True)
    print(f"point a client at it: samurai attach <op> --socket {local}", file=sys.stderr)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        tunnel.close()
    return 0


def _send(args: argparse.Namespace) -> int:
    with _connection_socket(args) as socket_path:
        args.socket_path = socket_path
        return _send_with_tunnel(args)


def _send_with_tunnel(args: argparse.Namespace) -> int:
    async def run() -> int:
        from samurai_ai.services.rpc.client import Client, RpcFailure

        try:
            client = await Client.connect(args.socket_path, client="send")
        except RpcFailure as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        try:
            print(await _send_call(client, args))
            return 0
        except (RpcFailure, LookupError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            await client.close()

    return asyncio.run(run())


def _call(args: argparse.Namespace) -> int:
    with _connection_socket(args) as socket_path:
        args.socket_path = socket_path
        code, result = asyncio.run(_call_async(args, read_only=args.read_only))
    if code:
        print(f"error: {result}", file=sys.stderr)
        return code
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


__all__ = ["add_serve_commands"]
