"""Independent main-turn state for one operation tab.

The app keeps the foreground widgets and shared services. A runtime owns every
value a running turn may mutate and its own persistent journal, so a hidden
worker never has to borrow the visible operation's state.
"""

from __future__ import annotations

import asyncio
import copy
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from textual.widgets import Input, Static

from samurai_ai.services.sessions import SessionStatus
from samurai_ai.tui.chat import ChatController
from samurai_ai.tui.execution_runtime import clone_execution, clone_orchestrator
from samurai_ai.tui.journal import BlockJournal
from samurai_ai.tui.progress import Stagnation, TerminalReason
from samurai_ai.tui.sessions import SessionController

# Values intercepted on SamuraiApp as an active-runtime compatibility facade.
# Everything a turn can mutate belongs here; application preferences do not.
RUNTIME_STATE_NAMES = frozenset(
    {
        "operation",
        "_cwd",
        "_dir_trusted",
        "_route_model",
        "_auto_title",
        "_chat_history",
        "_last_user_text",
        "_last_ai_text",
        "_last_ai_code",
        "_copy_code_choices",
        "_turn_todo",
        "_todo_from_tool",
        "_proposed_plan",
        "_killchain_phase",
        "_phase_override",
        "_graph_used",
        "_selected_specialized_view",
        "_current_view",
        "_input_draft",
        "_scope_offered",
        "_scope_declined",
        "_scope_auto_spent",
        "_unstructured_shells",
        "_structure_nudged",
        "_plan_nudged",
        "_drift_marks",
        "_drift_nudged",
        "_strategist_spawned_turn",
        "_turn_facts",
        "_stage_label",
        "_stage_since",
        "_stage_steps",
        "_stage_nudged",
        "_ctx_tokens",
        "_compact_narrative",
        "_prefold_task",
        "_prefold_narrative",
        "_sent_tokens",
        "_recv_tokens",
        "_running_tools",
        "_cache_share",
        "_round_approvals",
        "_session_allowed_tools",
        "_missing_binary_tools",
        "_background_results",
        "_transport_fault",
        "_live_answer",
        "_chat_busy",
        "_steer_queue",
        "_stop_requested",
        "_stop_note_sent",
        "_process_block",
        "_thinking_block",
        "_thinking_timer",
        "_thinking_depth",
        "_thinking_frame",
        "_shell_running",
        "_shell_background",
        "_run_tokens",
        "_run_costs",
        "_run_cost_unknown",
        "_turn_started",
        "_turn_started_at",
        "_terminal_code",
        "_last_report",
        "_current_tool",
        "_expandable",
        "_collapsed",
        "_finalization_cycles",
        "_fresh_task_text",
        "_last_turn_reason",
        "_subagent_wait",
        "_guard_matcher",
        "_guard_tool_reminders",
        "_guard_text_reminders",
        "_progress",
        "_handoff_shell_seen",
        "_handoff_failed",
        "_reviewer_runtimes",
        "_spawn",
        "_approval_wait",
        "_exec_group",
        "_exec_group_rows",
        "_exec_group_ok",
        "_exec_group_fail",
        "_unread_completion",
        "_unread_error",
    }
)


@dataclass
class PendingPrompt:
    screen: Any
    future: asyncio.Future[Any]
    owner: str = "main"
    generation: int = 0
    presented: bool = False


class OperationRuntime(ChatController, SessionController):
    """Chat/session controller bound to one operation and one journal."""

    supports_prompt_owners = True

    def __init__(
        self,
        app: Any,
        operation: Any,
        cwd: Path,
        *,
        initial: dict[str, Any] | None = None,
    ) -> None:
        self.app = app
        self.is_headless = app.is_headless
        self.size = app.size
        defaults = app._runtime_defaults if initial is None else initial
        for name in RUNTIME_STATE_NAMES:
            if name in defaults:
                setattr(self, name, copy.copy(defaults[name]))
        self._progress = Stagnation()
        self.operation = operation
        self._cwd = cwd.resolve()
        self.view_id = f"journal-{self.operation_id}" if self.operation_id else "journal"
        self._current_view = "journal"
        self._input_draft = ""
        self._unread_completion = False
        self._unread_error = False
        self._pending_prompts: list[PendingPrompt] = []
        self.journal: BlockJournal | None = None
        self.execution = clone_execution(
            app.execution,
            sandbox_policy=self._sandbox_policy,
            working_directory=lambda: str(self._cwd),
            autonomy_policy=self._autonomy_enabled,
        )
        self.orchestrator = clone_orchestrator(
            app.orchestrator,
            self.execution,
            self.question_notice_from_thread,
        )
        self.experiments = copy.copy(app.experiments)
        self.experiments.execution = self.execution

    @property
    def operation_id(self) -> str:
        return self.operation.id if self.operation is not None else ""

    @property
    def is_active(self) -> bool:
        return self.app._active_runtime is self

    @property
    def open_session_count(self) -> int:
        count = 0
        for adapter in getattr(self.execution.registry, "_adapters", {}).values():
            sessions = getattr(adapter, "sessions", None)
            entries = getattr(sessions, "_sessions", None)
            if isinstance(entries, dict):
                count += sum(
                    getattr(session, "status", None) is SessionStatus.OPEN
                    for session in entries.values()
                )
        return count

    @property
    def is_busy(self) -> bool:
        return bool(
            self._chat_busy
            or self._shell_running
            or self._spawn is not None
            or self._pending_prompts
            or self.open_session_count
        )

    @property
    def approval_count(self) -> int:
        return len(self._pending_prompts)

    @property
    def screen(self) -> Any:
        return self.app.screen

    def __getattribute__(self, name: str) -> Any:
        # A small supported seam for tests/embedders: a callable explicitly
        # installed on the app instance overrides the active runtime method.
        # Ordinary app methods stay bound to this runtime via __getattr__.
        if name not in {"app", "__dict__", "__class__"}:
            try:
                app = object.__getattribute__(self, "app")
            except AttributeError:
                app = None
            if app is not None and name not in RUNTIME_STATE_NAMES:
                override = app.__dict__.get(name)
                if callable(override):
                    return override
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        """Reuse app helpers, but bind their ``self`` to this runtime.

        A plain attribute delegation would make helpers such as _allowed_roots
        read the visible tab. Rebinding the function keeps the large existing
        controller surface without that cross-operation fallback.
        """
        app = object.__getattribute__(self, "app")
        if name in RUNTIME_STATE_NAMES:
            raise AttributeError(name)
        for cls in type(app).__mro__:
            candidate = cls.__dict__.get(name)
            if isinstance(candidate, types.FunctionType):
                return types.MethodType(candidate, self)
        return getattr(app, name)

    def run_worker(self, *args: Any, **kwargs: Any) -> Any:
        return self.app.run_worker(*args, **kwargs)

    def call_from_thread(self, callback: Any, *args: Any) -> Any:
        return self.app.call_from_thread(callback, *args)

    def set_interval(self, *args: Any, **kwargs: Any) -> Any:
        return self.app.set_interval(*args, **kwargs)

    def query_one(self, selector: str, *args: Any, **kwargs: Any) -> Any:
        if selector == "#journal":
            if self.journal is None:
                raise RuntimeError("operation journal is not mounted")
            return self.journal
        return self.app.query_one(selector, *args, **kwargs)

    def focus_command_input(self, force: bool = False) -> None:
        if self.is_active:
            self.app.focus_command_input(force=force)

    def refresh_hunt(self) -> None:
        if self.is_active:
            self.app.refresh_hunt()

    def _refresh_chrome(self) -> None:
        self.app._refresh_operations_strip()
        if self.is_active:
            self.app._refresh_chrome()

    def _refresh_queue_bar(self) -> None:
        if self.is_active:
            ChatController._refresh_queue_bar(self)

    def _thinking_start(self) -> None:
        self._thinking_depth += 1
        if self._thinking_timer is None:
            self._thinking_frame = 0
            self._thinking_timer = self.set_interval(0.12, self._thinking_tick)
        if self.is_active:
            self.query_one("#thinking", Static).display = True
            self._thinking_tick()

    def _thinking_tick(self) -> None:
        if self.is_active:
            ChatController._thinking_tick(self)

    def _thinking_stop(self) -> None:
        self._thinking_depth = max(0, self._thinking_depth - 1)
        if self._thinking_depth:
            return
        if self._thinking_timer is not None:
            self._thinking_timer.stop()
            self._thinking_timer = None
        if self.is_active:
            self.query_one("#thinking", Static).display = False

    def _try_begin_main_turn(self) -> bool:
        if self.app._try_begin_main_turn(self):
            return True
        self._input_draft = self._last_user_text or self._input_draft
        if self.is_active:
            field = self.query_one("#command-input", Input)
            if not field.value:
                field.value = self._input_draft
        self._write_line(
            "[error] " + self.translator.t("chat.parallel-limit", count=self.app.MAX_MAIN_TURNS)
        )
        return False

    def _register_current_operation(self) -> None:
        self.app._register_runtime(self)

    async def _chat_loop(self, *args: Any, **kwargs: Any) -> TerminalReason:
        override = self.app.__dict__.get("_chat_loop")
        if override is not None and getattr(override, "__func__", None) is not (
            ChatController._chat_loop
        ):
            return cast(TerminalReason, await override(*args, **kwargs))
        return await ChatController._chat_loop(self, *args, **kwargs)

    async def _chat(self, text: str, model_id: str, approval_id: str | None) -> None:
        try:
            await ChatController._chat(self, text, model_id, approval_id)
        except Exception:
            if not self.is_active:
                self._unread_error = True
                self.app._refresh_operations_strip()
            raise

    def _deliver_terminal(self, operation_id: str, reason: TerminalReason) -> None:
        ChatController._deliver_terminal(self, operation_id, reason)
        if not self.is_active:
            if reason is TerminalReason.FAILED:
                self._unread_error = True
            elif reason is not TerminalReason.HALTED:
                self._unread_completion = True
        self.app._refresh_operations_strip()

    async def _request_chat_completion(self, *args: Any, **kwargs: Any) -> Any:
        override = self.app.__dict__.get("_request_chat_completion")
        if override is not None and getattr(override, "__func__", None) is not (
            ChatController._request_chat_completion
        ):
            return await override(*args, **kwargs)
        return await ChatController._request_chat_completion(self, *args, **kwargs)

    async def push_screen_wait(self, screen: Any, owner: str = "main") -> Any:
        override = self.app.__dict__.get("push_screen_wait")
        if override is not None:
            return await override(screen)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        pending = PendingPrompt(screen, future, owner)
        self._pending_prompts.append(pending)
        self.app._refresh_operations_strip()
        self.app._present_pending_prompt(self)
        return await future

    def push_screen(
        self,
        screen: Any,
        callback: Any = None,
        wait_for_dismiss: bool = False,
        owner: str = "main",
    ) -> Any:
        async def present() -> None:
            result = await self.push_screen_wait(screen, owner)
            if callback is not None:
                callback(result)

        return self.run_worker(present(), exclusive=False)

    def _cancel_pending_prompts(self, owner: str | None = None) -> None:
        self.app._cancel_pending_prompts(self, owner=owner)

    async def spawn_subagent(self, instruction: str, **kwargs: Any) -> str | None:
        # Tests and embedders may replace the app's public spawn seam. Honour
        # that override; production uses this runtime's isolated session state.
        override = self.app.__dict__.get("spawn_subagent")
        if override is not None:
            result = await override(instruction, **kwargs)
            return str(result) if result is not None else None
        return await SessionController.spawn_subagent(self, instruction, **kwargs)

    def request_stop(self) -> None:
        ChatController.request_stop(self)
        self._cancel_pending_prompts()

    def stop_subagent(self, run_id: str | None = None) -> bool:
        override = self.app.__dict__.get("stop_subagent")
        if override is not None:
            return bool(override(run_id))
        stopped = SessionController.stop_subagent(self, run_id)
        if stopped:
            self._cancel_pending_prompts(owner="subagent")
        return stopped


__all__ = ["OperationRuntime", "PendingPrompt", "RUNTIME_STATE_NAMES"]
