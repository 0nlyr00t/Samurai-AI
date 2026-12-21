"""Compatibility adapter for the pre-engine goal-driven TUI chat loop.

Persisted ``legacy`` operations and explicit rollout rollback still call
``ChatController._chat_loop(...)``. The controller keeps that public method as
a thin delegate; the old loop body lives here for the documented compatibility
window while engine operations use ``SwarmService.drive_engine``.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from samurai_ai.agents.orchestrator import is_context_overflow
from samurai_ai.agents.provider import Message, tool_result
from samurai_ai.domain.completion import CompletionDecision
from samurai_ai.domain.experiments import ExperimentState
from samurai_ai.domain.goal import BlockReason, GoalState
from samurai_ai.domain.models import ProviderUnavailableError
from samurai_ai.domain.stream_rules import GuardBlockedError, StreamGuardMatcher
from samurai_ai.tui.progress import TerminalReason

_PROMISE_RE = re.compile(
    r"(?:проверю|проверим|сделаю|попробую|запущу|выполню|начну\b|далее\b|теперь\b"
    # present-tense announcements die as often as future promises:
    # «Читаю остальное: …» ended an HTB turn mid-work for 80 minutes
    r"|читаю\b|смотрю\b|разбираю\b|собираю\b|изучаю\b|качаю\b|забираю\b|перечисляю\b"
    r"|i(?:'| wi)?ll\b|let me\b|going to\b|now i\b|next,? i\b"
    r"|reading\b|checking\b|looking\b|fetching\b|downloading\b|examining\b|reviewing\b)",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(
    r"(?:\bi (?:can(?:not|'t)|won't|am unable)\b|\bi'm unable\b"
    r"|cannot assist|can't assist|against my guidelines"
    r"|не могу|не буду|против моих правил"
    r"|not in scope|out of scope|no target in scope"
    r"|вне\s+(?:скоупа|scope)|добавь(?:те)?\s+.{0,40}\s(?:скоуп|scope))",
    re.IGNORECASE,
)
_MAX_PROMISE_NUDGES = 2
_MAX_REFUSAL_NUDGES = 1
_MAX_COMPLETION_JUDGES = 2
_MAX_LOOP_EXTENSIONS = 5
_WAIT_REASONS = frozenset({BlockReason.CHECKPOINT.value, BlockReason.FINALIZATION_REQUIRED.value})
_CUT_SHORT = frozenset({"length", "max_tokens", "MAX_TOKENS"})
_MAX_TRUNCATED_RETRIES = 2
_MAX_BLOCKER_NUDGES = 2


def _cut_short(stop_reason: str) -> bool:
    return stop_reason in _CUT_SHORT


def _experiment_instruction(state: ExperimentState) -> str:
    best = str(state.best_metric) if state.best_metric is not None else "none"
    prefix = (
        f"[harness] Bounded experiment {state.config.id}: metric={state.config.metric} "
        f"direction={state.config.direction.value} best={best} "
        f"logged={state.logged_count}/{state.config.limit}. "
    )
    if state.status.value != "active":
        return prefix + "The experiment is not active; do not start another run."
    if state.pending_run is not None:
        return prefix + (
            f"Log pending run {state.pending_run.id} with experiment_log before any new run."
        )
    if state.best_metric is None:
        return prefix + "Run the immutable benchmark once to establish the baseline."
    return prefix + (
        "Create exactly one shadow candidate with experiment_gene, run the benchmark, "
        "and log keep only for a strict measured improvement; otherwise discard."
    )



class LegacyChatLoop:
    """Forward controller state/methods while running the old chat loop body."""

    _stop_note_sent: bool

    def __init__(self, controller: Any) -> None:
        object.__setattr__(self, "_controller", controller)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_controller"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(object.__getattribute__(self, "_controller"), name, value)

    async def run(
        self, text: str, model_id: str, approval_id: str | None
    ) -> Any:
        del approval_id  # approvals are handled per call inside the loop
        self._progress.reset()
        self._handoff_failed = False
        self._unstructured_shells = 0
        self._structure_nudged = False
        self._plan_nudged = False
        self._drift_marks.clear()
        self._drift_nudged = False
        self._strategist_spawned_turn = False
        self._turn_facts: list[str] = []
        self._missing_binary_tools: set[str] = set()
        # the window of runs this turn may cite; a stale window names old work
        self._turn_started_at = datetime.now(UTC)
        self._terminal_code = ""
        self._last_report = None
        self._transport_fault = None
        findings_at_start = self._finding_count()
        # the loop's own baseline moves with each finding (progress); the turn
        # baseline stays fixed so the collapse check can tell new evidence apart
        findings_before = findings_at_start
        self._carry_previous_reason()
        self._log_shadow_lessons()
        reasoning = (
            self.settings.get_value(f"model.reasoning_effort.{model_id}")
            or self.models.default_reasoning_effort()
        )
        operation_id = self.operation.id if self.operation else ""
        self._guard_matcher = StreamGuardMatcher(self.stream_rules.rules(operation_id))
        self._guard_tool_reminders: dict[str, Any] = {}
        self._guard_text_reminders = ()
        # a baseline for the collapse check: a turn whose runs all fail from here
        # must not sign off as "completed" (see _completion_reason)
        runs_at_start = self._run_outcome_counts(operation_id)
        if not self._chat_history:
            # rebuilt every launch, never persisted
            self._chat_history.append(Message(role="system", content=self._chat_system_prompt()))
        self._last_user_text = text
        self._adopt_goal(text)
        await self._maybe_offer_scope(text)
        recall = self._recall_for(text)
        if recall:
            self._remember(Message(role="system", content=recall))
        experiment = self.experiments.state(operation_id)
        if experiment is not None and experiment.status.value == "active":
            self._remember(Message(role="user", content=_experiment_instruction(experiment)))
        rounds_left = self._max_tool_rounds()
        current_goal = self.goals.current(operation_id)
        finalizing = current_goal is not None and (
            current_goal.state is GoalState.FINALIZING or current_goal.block_reason in _WAIT_REASONS
        )
        promise_nudges = 0
        refusal_nudges = 0
        completion_judges = 0
        hypothesis_nudges = 0
        tool_calls_made = 0
        overflow_folded = False
        truncated_retries = 0
        blocker_nudges = 0
        loop_extensions = 0
        self._settle_retries = 0
        self._finalization_cycles = 0
        self._remember(Message(role="user", content=text))
        self._begin_live_answer()
        while True:
            if (transport_terminal := self._process_circuit_terminal()) is not None:
                return transport_terminal
            if rounds_left <= 0:
                # the round cap is a loop guard, not a stop: the model only ever
                # reaches it mid-work, so fold the window and refill the rounds
                if loop_extensions < _MAX_LOOP_EXTENSIONS:
                    loop_extensions += 1
                    await self._maintain_context(operation_id, force=True)
                    rounds_left = self._max_tool_rounds()
                    self._write_dim(
                        self.translator.t("chat.tool-extended", rounds=rounds_left),
                        process=False,
                    )
                    continue
                # past the guard: settle honestly instead of burning the wallet
                self._write_dim(self.translator.t("chat.tool-limit"))
                self._enter_finalization(operation_id)
                finalizing = True
                reason = await self._finish_finalization(
                    operation_id,
                    model_id,
                    reasoning,
                    None,
                    runs_at_start,
                    findings_at_start,
                )
                if reason is None:
                    finalizing = False
                    rounds_left = self._max_tool_rounds()
                    continue
                return reason
            if current_goal is not None and current_goal.block_reason in _WAIT_REASONS:
                # a fresh operator message is the decision to continue: an
                # exhausted budget buys a fresh tranche, the rest just wakes up
                if current_goal.exhausted:
                    current_goal = self.goals.extend(
                        current_goal.id,
                        steps=current_goal.tranche_steps,
                        seconds=current_goal.tranche_seconds,
                    )
                else:
                    self.goals.resume(current_goal.id)
                current_goal = self.goals.current(operation_id)
                finalizing = False
                self._write_dim(self.translator.t("chat.goal-resumed"), process=False)
            rounds_left -= 1
            self._drain_steering()
            self._drain_background()
            stalled = self._count_goal_step()
            if stalled is not None:
                return stalled
            if not finalizing and self._goal_finalizing(operation_id):
                # the operator's ceiling tripped mid-turn: the turn takes the
                # bounded closing path right away instead of handing the model
                # another round of research tools
                finalizing = True
                reason = await self._finish_finalization(
                    operation_id,
                    model_id,
                    reasoning,
                    None,
                    runs_at_start,
                    findings_at_start,
                )
                if reason is None:
                    finalizing = False
                    rounds_left = self._max_tool_rounds()
                    continue
                return reason
            tools = self._finalization_tool_specs() if finalizing else self._tool_specs()
            try:
                response = await self._request_chat_completion(
                    operation_id, model_id, reasoning, tools, guard_rules=True
                )
            except GuardBlockedError:
                self._write_dim(self.translator.t("guard.blocked"), process=False)
                return TerminalReason.FAILED
            except Exception as exc:  # noqa: BLE001 - surfaced to the operator
                if (transport_terminal := self._process_circuit_terminal()) is not None:
                    return transport_terminal
                if (
                    not overflow_folded
                    and is_context_overflow(str(exc))
                    and await self._maintain_context(operation_id, force=True)
                ):
                    # the window, not the gateway, refused: retry once on a
                    # folded history instead of losing the turn
                    overflow_folded = True
                    rounds_left += 1
                    continue
                if (transport_terminal := self._process_circuit_terminal()) is not None:
                    return transport_terminal
                if not isinstance(exc, ProviderUnavailableError):
                    self._write_line(f"[error] {exc}")
                    return TerminalReason.FAILED
                # a slow or sick gateway is the common case; the operator sees
                # the attempt counter instead of a turn that silently dies
                if exc.auth or not exc.transient or self._stop_requested:
                    # a refused key or a rejected request (HTTP 4xx) fails the
                    # same way every time: retrying only burns the operator's wait
                    self._write_line(f"[error] {exc}")
                    return TerminalReason.FAILED
                pending: ProviderUnavailableError = exc
                for attempt in range(1, self._MODEL_RETRY_ATTEMPTS + 1):
                    if (transport_terminal := self._process_circuit_terminal()) is not None:
                        return transport_terminal
                    self._write_dim(
                        self.translator.t(
                            "chat.model-retry",
                            attempt=attempt,
                            total=self._MODEL_RETRY_ATTEMPTS,
                        )
                    )
                    await asyncio.sleep(self._retry_delay(attempt, pending))
                    if (transport_terminal := self._process_circuit_terminal()) is not None:
                        return transport_terminal
                    try:
                        response = await self._request_chat_completion(
                            operation_id, model_id, reasoning, tools, guard_rules=True
                        )
                        break
                    except GuardBlockedError:
                        if (transport_terminal := self._process_circuit_terminal()) is not None:
                            return transport_terminal
                        self._write_dim(self.translator.t("guard.blocked"), process=False)
                        return TerminalReason.FAILED
                    except ProviderUnavailableError as retry_exc:
                        if (transport_terminal := self._process_circuit_terminal()) is not None:
                            return transport_terminal
                        if retry_exc.auth or not retry_exc.transient or self._stop_requested:
                            self._write_line(f"[error] {retry_exc}")
                            return TerminalReason.FAILED
                        pending = retry_exc
                        if attempt == self._MODEL_RETRY_ATTEMPTS:
                            self._write_line(f"[error] {retry_exc}")
                            return TerminalReason.FAILED
                else:
                    continue
            if response is None:
                if (transport_terminal := self._process_circuit_terminal()) is not None:
                    return transport_terminal
                return TerminalReason.HALTED if self._stop_requested else TerminalReason.HALTED
            self._count_usage(response.usage)
            self._add_cost(
                model_id,
                response.usage.prompt_tokens,
                response.usage.completion_tokens,
                response.usage.cached_tokens,
            )
            if not response.tool_calls:
                if (transport_terminal := self._process_circuit_terminal()) is not None:
                    return transport_terminal
                if self._stop_requested:
                    self._present_final_response(response)
                    return TerminalReason.HALTED
                if self._steer_queue:
                    self._present_final_response(response)
                    continue
                if await self._continue_after_subagent():
                    continue
                if await self._continue_after_background():
                    continue
                if await self._continue_after_strategist():
                    continue
                if self._guard_text_reminders:
                    self._present_final_response(response)
                    continue
                if not finalizing and self._continue_experiment(operation_id, response):
                    continue
                blockers = self._open_blockers()
                if blockers:
                    # a reviewer blocker gates the sign-off, not the work: the
                    # model answers it (resolve_review) or the operator dismisses
                    self._present_final_response(response)
                    if blocker_nudges >= _MAX_BLOCKER_NUDGES:
                        self._write_notice(
                            "⚠ "
                            + self.translator.t(
                                "reviewer.gate-blocked",
                                ids=", ".join(blocker.id for blocker in blockers),
                            )
                        )
                        return TerminalReason.NEEDS_OPERATOR
                    blocker_nudges += 1
                    self._write_dim(self.translator.t("reviewer.gate-nudge"), process=False)
                    self._remember(
                        Message(
                            role="user",
                            content="[harness] open reviewer blockers must be answered "
                            "with resolve_review before you finish:\n"
                            + "\n".join(f"- {b.id}: {b.text[:300]}" for b in blockers),
                        )
                    )
                    continue
                if (
                    not finalizing
                    and not tool_calls_made
                    and refusal_nudges < _MAX_REFUSAL_NUDGES
                    and _REFUSAL_RE.search(response.text or "")
                ):
                    refusal_nudges += 1
                    self._present_final_response(response)
                    self._write_dim(self.translator.t("chat.refusal-nudge"))
                    self._remember(
                        Message(
                            role="user",
                            content=self.translator.t(
                                "chat.refusal-note", task=" ".join(text.split())[:300]
                            ),
                        )
                    )
                    continue
                if (
                    not finalizing
                    and promise_nudges < _MAX_PROMISE_NUDGES
                    and _PROMISE_RE.search(response.text or "")
                ):
                    # a bare promise earns a nudge before any closing machinery:
                    # the turn may not end on an intention instead of an action
                    promise_nudges += 1
                    self._present_final_response(response)
                    self._write_dim(self.translator.t("chat.promise-nudge"))
                    self._remember(
                        Message(
                            role="user",
                            content=self.translator.t("chat.promise-note"),
                        )
                    )
                    continue
                if self._turn_collapsed(operation_id, runs_at_start, findings_at_start):
                    # a turn whose runs all failed is broken, not closable: no
                    # settle rounds over a dead transport
                    self._present_final_response(response)
                    self._write_dim(self.translator.t("chat.run-collapsed"), process=False)
                    return TerminalReason.FAILED
                if (
                    finalizing
                    or self._goal_requires_judgment(operation_id, tool_calls_made)
                    or self._goal_proof_missing(operation_id)
                    or not self._hypothesis_coverage(operation_id).complete
                ):
                    self._enter_finalization(operation_id)
                    finalizing = True
                    reason = await self._finish_finalization(
                        operation_id,
                        model_id,
                        reasoning,
                        response,
                        runs_at_start,
                        findings_at_start,
                    )
                    if reason is None:
                        finalizing = False
                        continue
                    return reason
                self._present_final_response(response)
                if self._continue_hypothesis_review(operation_id, hypothesis_nudges):
                    hypothesis_nudges += 1
                    continue
                if (
                    completion_judges < _MAX_COMPLETION_JUDGES
                    and self._operation_goal(operation_id)
                    and self._goal_requires_judgment(operation_id, tool_calls_made)
                ):
                    # work happened and the model says it is done: only the goal
                    # judge may agree, otherwise the turn ends on a promise
                    completion_judges += 1
                    verdict = await self._judge_goal(operation_id, model_id)
                    if (transport_terminal := self._process_circuit_terminal()) is not None:
                        return transport_terminal
                    decision = self._completion_policy().decide(operation_id, verdict)[0]
                    if decision in (
                        CompletionDecision.COMPLETE,
                        CompletionDecision.UNPROVEN,
                    ):
                        reason = self._completion_reason(
                            operation_id, runs_at_start, findings_at_start
                        )
                        if reason is not TerminalReason.COMPLETED:
                            return reason
                        if decision is CompletionDecision.UNPROVEN:
                            # the judge agreed, the store does not: the model
                            # must record the proof (or keep working), not sign off
                            self._report_unproven(operation_id, remember=True)
                            continue
                        self._mark_goal_reached(operation_id)
                        self._write_dim(self.translator.t("chat.goal-met"))
                        return reason
                    if decision is CompletionDecision.UNAVAILABLE:
                        # an unavailable judge must not invent goal completion
                        if not self.goals.reached(operation_id):
                            return TerminalReason.NEEDS_OPERATOR
                        return self._completion_verdict(
                            operation_id, runs_at_start, findings_at_start
                        )
                    # CONTINUE or unclear: no sign-off without a clear STOP
                    self._write_dim(self.translator.t("chat.goal-not-met"))
                    self._remember(
                        Message(
                            role="user",
                            content=self.translator.t("chat.goal-not-met-note"),
                        )
                    )
                    continue
                if (
                    self._operation_goal(operation_id)
                    and self._goal_requires_judgment(operation_id, tool_calls_made)
                    and not self.goals.reached(operation_id)
                ):
                    return TerminalReason.PARKED
                return self._completion_verdict(operation_id, runs_at_start, findings_at_start)
            if _cut_short(response.stop_reason):
                # the output cap ended the answer inside a call: its arguments
                # may be truncated, so nothing from this answer runs
                if truncated_retries >= _MAX_TRUNCATED_RETRIES:
                    self._write_line("[error] " + self.translator.t("chat.truncated-blocked"))
                    return TerminalReason.FAILED
                truncated_retries += 1
                if response.text.strip():
                    self._remember(Message(role="assistant", content=response.text))
                self._write_dim(self.translator.t("chat.truncated-retry"), process=False)
                self._remember(
                    Message(role="user", content=self.translator.t("chat.truncated-note"))
                )
                continue
            # the turn keeps its calls: the model replays them natively next round
            calls = self._native_calls(response.tool_calls)
            self._remember(
                Message(
                    role="assistant",
                    content=response.text if response.text.strip() else "",
                    tool_calls=tuple(calls),
                )
            )
            if response.text.strip():
                # reasoning between tool calls is narrative, not an answer: it
                # folds into the turn's «thinking» block so the dialogue stays
                self._end_live_answer()
                self._write_dim(response.text.strip(), process=True)
                self._maybe_adopt_markdown_todo(response.text)
            if (transport_terminal := self._process_circuit_terminal()) is not None:
                # The fault arrived while the model was answering: pair, never execute.
                for call in calls:
                    self._remember(
                        tool_result(
                            call,
                            f"[tool {call.name}] not executed: process circuit open",
                        )
                    )
                return transport_terminal
            # every call of the round runs even when stopping: a stop is worth
            # nothing until the results are in and checked
            if finalizing:
                allowed = {spec.name for spec in self._finalization_tool_specs()}
                for call in [item for item in calls if item.name not in allowed]:
                    note = f"[tool {call.name}] finalization does not allow new research"
                    self._write_dim(note, process=False)
                    # still answered: every call of the turn needs its result
                    self._remember(tool_result(call, note))
                calls = [item for item in calls if item.name in allowed]
            checklist_ready = bool(self._turn_todo)
            self._handoff_shell_seen = False
            for message in await self._run_round(calls):
                tool_calls_made += 1
                self._remember(message)
            if (transport_terminal := self._process_circuit_terminal()) is not None:
                return transport_terminal
            model_id, reasoning = self._apply_model_handoff(
                operation_id, model_id, reasoning, checklist_ready=checklist_ready
            )
            await self._maintain_context(operation_id)
            if self._stop_requested and not self._stop_note_sent:
                self._stop_note_sent = True
                self._remember(Message(role="user", content=self.translator.t("chat.stop-note")))
            self._note_stagnation()
            if self._finding_count() > findings_before:
                findings_before = self._finding_count()
                self._progress.finding_seen()



__all__ = ["LegacyChatLoop"]
