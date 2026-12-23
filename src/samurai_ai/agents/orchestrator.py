"""Master/Executor/Parser/Verifier orchestration for governed agent runs.

The model never touches state directly: it may only emit structured command
JSON from a closed whitelist, and every command is validated and executed
through the governed services (ToolExecutionService with approvals/scope/
recovery, KernelService with policy preconditions). Rejected commands are
logged as agent.command.rejected events without side effects. Budgets are
checked by the governed ModelService before every model call; a
BudgetExceededError ends the run as budget-exceeded with state preserved in
the journal (resume by starting a new run — mid-run resume is intentionally
not implemented).
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

from samurai_ai.agents.blackboard import Blackboard, make_note_event
from samurai_ai.agents.budgets import BudgetExceededError, SharedStepBudget
from samurai_ai.agents.legacy_master import (
    LEGACY_MAX_BLACKBOARD_ITEMS,
    plan_legacy_task,
)
from samurai_ai.agents.parser import (
    MAX_PARSE_RETRIES,
    corrective_prompt,
    parse_executor_output,
    parse_master_output,
)
from samurai_ai.agents.provider import ChatRequest, ChatResponse
from samurai_ai.agents.specializations import profile_for
from samurai_ai.agents.verification_master import (
    VerificationMaster,
    VerificationProposalError,
    VerificationRefusalError,
)
from samurai_ai.domain.agents import (
    AgentCommand,
    AgentDepthError,
    AgentError,
    AgentOutputError,
    AgentPlanError,
    AgentRun,
    AgentRunNotFoundError,
    AgentRunStatus,
    AskOperatorCommand,
    CloseIntentCommand,
    CompleteTaskCommand,
    FailCommand,
    NoteCommand,
    OpenIntentCommand,
    ProposeFindingCommand,
    ProposeHypothesisCommand,
    RecordFactCommand,
    RecordImpactCommand,
    RequestToolProvisionCommand,
    RequestToolRunCommand,
    TestIntentCommand,
    ValidateFindingCommand,
    command_summary,
)
from samurai_ai.domain.ctf import ChallengeCategory
from samurai_ai.domain.evidence import EvidenceKind, EvidenceResolutionError, run_is_proof
from samurai_ai.domain.execution import (
    ApprovalRequiredError,
    FailureClass,
    SecretRedactor,
    ToolExecutionError,
    ToolNotFoundError,
    ToolStateError,
    failure_feedback,
    redact_failure_detail,
)
from samurai_ai.domain.exploration import (
    ExplorationMode,
    IntentCheckpoint,
    IntentClaim,
    IntentContext,
    IntentKind,
    IntentLease,
)
from samurai_ai.domain.genes import GeneStatus
from samurai_ai.domain.graph import GraphConflictError, GraphError, NodeKind, NodeState
from samurai_ai.domain.impact import ImpactError
from samurai_ai.domain.kernel import (
    ArtifactError,
    FindingSeverity,
    FindingStatus,
    KernelError,
    TaskStatus,
)
from samurai_ai.domain.models import (
    CapabilityError,
    ModelCapability,
    ModelError,
    ModelRoutingError,
    ModelTaskKind,
)
from samurai_ai.domain.observations import ObservationQuery
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.permission import command_signature
from samurai_ai.domain.retrieval import RetrievalQuery
from samurai_ai.domain.scheduling import (
    HypothesisBudget,
    ScheduledJob,
    resource_key,
    semantic_action,
)
from samurai_ai.domain.swarm import AgentSpecialization
from samurai_ai.domain.traffic import TrafficError
from samurai_ai.domain.verification import (
    VerificationProposal,
    VerificationResult,
    VerificationVerdict,
)
from samurai_ai.execution import CircuitBreakerOpenError
from samurai_ai.execution.native import MissingBinaryError
from samurai_ai.services.action_scheduler import ActionBudgetExceeded
from samurai_ai.services.completion import CompletionPolicy
from samurai_ai.services.ctf import CtfService
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.genes import GeneService
from samurai_ai.services.goals import GoalService
from samurai_ai.services.impact import ImpactService
from samurai_ai.services.kernel import KernelPreconditionError, KernelService
from samurai_ai.services.learned_skills import LearnedSkillService
from samurai_ai.services.memory import CampaignMemoryService
from samurai_ai.services.models import ModelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.questions import (
    OperatorQuestionError,
    OperatorQuestionService,
)
from samurai_ai.services.skillgraph import SkillGraphService
from samurai_ai.services.skills import SkillService
from samurai_ai.services.verification import VerificationService
from samurai_ai.services.work import WorkApplicationService
from samurai_ai.storage.agents import AgentRunRepository, RunCheckpointRepository
from samurai_ai.storage.goals import GoalRepository

_T = TypeVar("_T")

def _seconds_remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.1, deadline - time.monotonic())


DEFAULT_MAX_STEPS = 32
DEFAULT_MAX_DEPTH = 2
#: the second level is a helper, not a runaway: a third of the parent's budget
MAX_CONSECUTIVE_REJECTS = 5
#: the same command repeated this often in one run earns a model note
REPEAT_THRESHOLD = 3
#: the same *place* called this often inside the window earns a note (a changing
#: payload still counts), and this often again after the note ends the run
SITE_WINDOW = 16
SITE_NUDGE = 8
SITE_STOP = 14
#: parameters that name the place a tool acts on, with the payload left out
_SITE_KEYS = ("targets", "target", "host", "url", "path", "port", "asset")
#: a run cannot outlive this, whatever the steps do (overridable per call)
DEFAULT_MAX_WALL_SECONDS = 900.0


def _ensure_complete_tool_calls(commands: tuple[AgentCommand, ...], stop_reason: str) -> None:
    """A truncated model response must never execute a damaged tool call."""
    if stop_reason == "length" and any(
        isinstance(command, RequestToolRunCommand) for command in commands
    ):
        raise AgentOutputError(
            "model output was truncated before tool execution; re-issue complete commands"
        )


_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "maximum context length",
    "exceeds the available context size",
    "reduce the length of the messages",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "exceeds the maximum number of tokens",
)


def call_site(tool_id: str, params: dict[str, Any]) -> str:
    """The place a call acts on, with the payload left out.

    ``web_request(path=/nslookup.php, cmd=dir)`` and the same call with ``cmd=type
    C:\\boot.ini`` are one site: only a per-place window catches that loop, because
    every payload gives the argument-keyed detector a fresh signature.

    ``shell.exec`` carries its target inside one ``command`` string, none of the
    site keys, so the argument-keyed view sees ``{}`` for every shell call — blind
    to the real loop (same credential, same host, a tweaked ``timeout`` or flag).
    When no site key names the place, the command's normalized signature stands
    in for it; an explicit site key still wins, so a tool that passes a payload
    beside a ``target`` keeps judging by the place, not the payload.
    """
    where = {key: params[key] for key in _SITE_KEYS if key in params}
    if not where and isinstance(params.get("command"), str):
        return tool_id + "|" + command_signature(params["command"])
    return tool_id + "|" + json.dumps(where, sort_keys=True, default=str)


class SiteWindow:
    """Bounded memory of recent call sites for one run."""

    def __init__(self, window: int = SITE_WINDOW) -> None:
        self._seen: deque[str] = deque(maxlen=window)
        self._noted: set[str] = set()

    def record(self, site: str) -> tuple[bool, bool]:
        """Return (nudge, stop) after adding the site."""
        self._seen.append(site)
        hits = sum(1 for item in self._seen if item == site)
        if hits >= SITE_STOP and site in self._noted:
            return False, True
        if hits >= SITE_NUDGE and site not in self._noted:
            self._noted.add(site)
            return True, False
        return False, False


class ContextOverflowError(AgentError):
    """The model refused the prompt because it does not fit its window."""


def is_context_overflow(text: str) -> bool:
    """The provider refused the prompt because it does not fit the window."""
    low = text.lower()
    return any(marker in low for marker in _OVERFLOW_MARKERS)


_MAX_BLACKBOARD_ITEMS = LEGACY_MAX_BLACKBOARD_ITEMS
#: blackboard items kept at each context-recovery level (0 = normal)
_CONTEXT_LEVELS = {0: _MAX_BLACKBOARD_ITEMS, 1: 6, 2: 2}
MAX_CONTEXT_RETRIES = 2
_CLOSE_OUT_ATTEMPTS = 3
_CLOSE_OUT_STEP = (
    "The planned steps are done. Emit exactly one command: complete_task if the task is "
    'finished ({"type":"complete_task"} — a task with no finding closes as '
    '{"type":"complete_task","no_finding":"why recon found nothing to report"}), '
    'otherwise fail with the reason ({"type":"fail","reason":...}). No tool runs.'
)

_EXECUTOR_INSTRUCTION = (
    "You are the executor of a governed security operation. Prefer the dedicated "
    "adapters (recon.*, scan.*, fuzz.*, research.*) over shell.exec: they carry the "
    "parsing, the scope check and the egress record. Targets must be names the "
    "sandbox can resolve: an IP or a domain, not the application's own title "
    "(juice-shop does not resolve, 127.0.0.1 does). Values must be "
    "literal — a URL needs scheme and host (https://example.com/), and an angle "
    "bracket placeholder is copied as-is, never resolved. Emit exactly one "
    'JSON object: {"commands": [...]}. Allowed command types: '
    'request_tool_run {"type":"request_tool_run","tool_id":...,"params":{...}} '
    "(a rejected call costs a step: read the refusal and fix the value), "
    'request_tool_provision {"type":"request_tool_provision","tool_id":...} — only '
    "when request_tool_run answered that the binary is missing: it installs from "
    "the reviewed catalogue behind an approval, then run the tool once more. "
    "A scope refusal, a bad parameter or a timeout do not need it and are "
    "refused, as is a tool that is already installed — "
    'note {"type":"note","key":...,"value":...}, ask_operator '
    '{"type":"ask_operator","questions":[{"id":"q1","question":...,"header":...,'
    '"options":[{"label":...,"description":...,"recommended":true},...]}],'
    '"timeout":120} — ask the operator and keep working if nobody answers, '
    "propose_finding "
    '{"type":"propose_finding","title":...,"summary":...,"severity":...,'
    '"artifact_ids":[...]}, '
    'open_intent {"type":"open_intent","title":...,"parent_fact_id":...}, '
    'test_intent {"type":"test_intent","intent_id":...}, '
    'record_fact {"type":"record_fact","intent_id":...,"summary":...,'
    '"artifact_ids":[...],"run_ids":[...],"negative":false}, '
    'close_intent {"type":"close_intent","intent_id":...,"outcome":"done"}, '
    'record_impact {"type":"record_impact","finding_id":...,"level":...,'
    '"evidence":[...],"refs":[...]} — proposal only, never self-confirmation, '
    "propose_hypothesis "
    '{"type":"propose_hypothesis","title":...,"category":"web","notes":...} — put '
    "a concrete, falsifiable hypothesis on the hunt board, "
    'complete_task {"type":"complete_task"} — a task '
    'without a finding closes as {"type":"complete_task","no_finding":"<why>"}, '
    'fail {"type":"fail","reason":...}. No prose. '
    "A task that ends at the landing page is not done: when a registration form "
    "exists, register and log in; after logging in enumerate what changed; on a "
    "login form try the obvious defaults; follow the app's own links and forms "
    "before concluding there is nothing. "
    "Attack the target, not the harness or the host: never read or query the "
    "harness's own state (~/.config/samurai, samurai.db, scope or rules files) — "
    "the in-scope targets are already given above, so a scope block is not a "
    "mystery to investigate, it is a target to drop. Do not fight the host "
    "environment: no chmod/chown on system paths, no pip/package surgery, no "
    "python-version or sudo spelunking. A missing or broken binary is one "
    "request_tool_provision, not a shell workaround. "
    "A credential or a probe that already answered (see the already-run digest) "
    "is spent: build on its output, do not re-issue it with a new timeout or a "
    "reordered flag — a retry that only changes cosmetics is a wasted step. Put "
    "independent read-only recon for one step in a single batched command rather "
    "than one tiny call per round."
)


_INTENT_EXECUTOR_INSTRUCTION = (
    "You are the fenced executor of exactly one claimed exploration intent. "
    "Use the supplied next_test, stop_condition, lineage, prerequisites, checkpoint "
    "and completed work; choose the next action from current evidence rather than "
    "resuming a fixed plan. Test 2-3 genuinely different mechanisms rather than "
    "variations of one probe, deepen the direction when new confirmed facts arrive, "
    "and keep the checkpoint and facts current immediately after each observed "
    "result. Attempt to falsify the hypothesis before proposing a finding; a "
    "negative is valid only in the exact observation_scope, and budget exhaustion "
    "is not a negative. Near the budget or time limit, wrap up with the evidence "
    "already recorded instead of opening new directions. Emit exactly one JSON "
    "object: {\"commands\": [...]}. "
    "Allowed commands: request_tool_run, request_tool_provision (only after a typed "
    "missing-binary refusal), note, ask_operator, record_fact, close_intent, "
    "propose_finding, propose_hypothesis, record_impact and fail. record_fact and "
    "close_intent must name the claimed intent only. A negative record_fact must "
    "include observation_scope exactly matching the claimed intent. close_intent "
    "as done only after confirmed evidence; otherwise use blocked/exhausted with "
    "a reason. Naming an artifact or run only in a fact summary does not confirm it: "
    "list its id in artifact_ids or run_ids. When a rejection reports budget "
    "exhausted, stop requesting tools and close_intent as done if evidence is "
    "confirmed, otherwise exhausted with a reason. Never emit open_intent, "
    "test_intent, complete_task or validate_finding. UNKNOWN and TIMEOUT tool "
    "runs are unobserved: never repeat "
    "a mutating request with identical parameters. No prose."
)


@dataclass
class _IntentWorker:
    claim: IntentClaim
    lease: IntentLease
    checkpoint: IntentCheckpoint | None
    completed_work: list[str] = field(default_factory=list)
    turns: int = 0
    wall_deadline: float | None = None

    @classmethod
    def from_claim(cls, claim: IntentClaim) -> _IntentWorker:
        return cls(
            claim=claim,
            lease=claim.lease,
            checkpoint=claim.checkpoint,
            completed_work=list(claim.checkpoint.completed_work if claim.checkpoint else ()),
        )

    @property
    def intent_id(self) -> str:
        return self.lease.intent_id


def _repeat_block(notes: list[str]) -> str:
    """A nudge when the run keeps making the same call."""
    listed = "; ".join(dict.fromkeys(notes))
    return f"[repeats] same call again: {listed}\n"


def _rejection_block(reasons: list[str], allowed: str = "") -> str:
    """What the model must read before trying again, in its own prompt."""
    listed = "\n".join(f"- {reason}" for reason in dict.fromkeys(reasons))
    hint = ""
    if allowed and any("scope" in reason for reason in reasons):
        hint = f"Only these targets are allowed: {allowed}.\n"
    return f"[rejected] Your previous commands were refused:\n{listed}\n{hint}Fix them.\n"


def _parameter_hint(parameters: dict[str, Any]) -> str:
    """Name the accepted parameters, required ones first.

    Without this the model invents keys and the registry rejects the call, which
    costs a whole round for something the prompt could have said.
    """
    required = parameters.get("required") or ()
    properties = parameters.get("properties") or {}
    if not required and not properties:
        return " (no parameters)"
    names = [str(name) for name in required]
    names += [name for name in properties if name not in names]
    parts = []
    for name in names:
        shape = properties.get(name) or {}
        label = f"{name}*" if name in required else name
        parts.append(f"{label}{_shape_hint(shape)}")
    return f" (params: {', '.join(parts)}; * required)"


def _shape_hint(shape: dict[str, Any]) -> str:
    """The type and, crucially, the allowed values — a guess costs a round."""
    kind = shape.get("type")
    allowed = shape.get("enum")
    if allowed:
        return f":{kind} one of {'|'.join(str(item) for item in allowed)}"
    if kind == "array":
        items = (shape.get("items") or {}).get("type")
        return f":{kind}<{items}>" if items else f":{kind}"
    return f":{kind}" if kind else ""


class AgentOrchestrator:
    def __init__(
        self,
        models: ModelService,
        kernel: KernelService,
        execution: ToolExecutionService,
        operations: OperationService,
        runs: AgentRunRepository,
        checkpoints: RunCheckpointRepository | None = None,
        redactor: SecretRedactor | None = None,
        memory: CampaignMemoryService | None = None,
        skills: SkillService | None = None,
        learned_skills: LearnedSkillService | None = None,
        skill_graph: SkillGraphService | None = None,
        genes: GeneService | None = None,
        impact: ImpactService | None = None,
        questions: OperatorQuestionService | None = None,
        ctf: CtfService | None = None,
        provisioner: Any = None,
        goals: GoalService | None = None,
        redteam: Any = None,
    ) -> None:
        self.models = models
        self.kernel = kernel
        self.execution = execution
        self.operations = operations
        self.runs = runs
        self.checkpoints = checkpoints
        self.redactor = redactor or SecretRedactor()
        self.memory = memory
        self.skills = skills
        self.learned_skills = learned_skills
        self.skill_graph = skill_graph
        self.genes = genes
        self.impact = impact
        self.questions = questions
        self.ctf = ctf
        self.provisioner = provisioner
        self.goals = goals
        self.redteam = redteam
        self._work: WorkApplicationService | None = None
        self._completion: CompletionPolicy | None = None
        #: one provision retry per tool per run: a loop is not a fix
        self._provisioned: set[tuple[str, str]] = set()
        #: (run, tool) pairs whose tool run proved the binary is missing: the
        #: only deterministic reason to install one
        self._missing_binary: set[tuple[str, str]] = set()
        #: (operation, task) pairs this harness blocked after the closing attempts
        self._blocked_by_closing: set[tuple[str, str]] = set()
        self._stop_reasons: dict[str, str] = {}
        #: set by the host so a surfaced question can reach the operator
        self.question_notice: Callable[[str], None] | None = None

    def _active_intent(self, operation_id: str, task_id: str) -> Any:
        scheduler = getattr(self.execution, "action_scheduler", None)
        return scheduler.active_intent(operation_id, task_id) if scheduler is not None else None

    def _record_shadow(self, operation_id: str, task_id: str) -> None:
        scheduler = getattr(self.execution, "action_scheduler", None)
        if scheduler is None:
            return
        active = self._active_intent(operation_id, task_id)
        scheduler.record_shadow_safe(
            operation_id,
            task_id,
            actual_intent_id=active.id if active is not None else None,
        )

    @property
    def work(self) -> WorkApplicationService:
        service: WorkApplicationService | None = self.__dict__.get("_work")
        if service is None:
            service = WorkApplicationService(
                self.operations,
                self.kernel,
                self.execution,
                goals=getattr(self, "goals", None),
                impact=getattr(self, "impact", None),
            )
            self._work = service
        return service

    @property
    def completion(self) -> CompletionPolicy:
        policy = self.__dict__.get("_completion")
        if policy is None:
            goals = getattr(self, "goals", None)
            if goals is None:
                goals = GoalService(
                    self.operations, GoalRepository(self.operations.repository.database)
                )
                self.goals = goals
            policy = CompletionPolicy(
                self.operations,
                self.kernel,
                self.work.graph,
                goals,
                ctf=self.ctf,
                execution=self.execution,
                redteam=getattr(self, "redteam", None),
            )
            self._completion = policy
        return policy

    @property
    def verification(self) -> VerificationService:
        service: VerificationService | None = self.__dict__.get("_verification")
        if service is None:
            service = VerificationService(self.operations, self.execution)
            self._verification = service
        return service

    def get_run(self, run_id: str) -> AgentRun:
        run = self.runs.get(run_id)
        if run is None:
            raise AgentRunNotFoundError(f"agent run not found: {run_id}")
        return run

    def list_runs(self, operation_id: str) -> list[AgentRun]:
        self.operations.get(operation_id)
        return self.runs.list_runs(operation_id)

    def run_task(
        self,
        operation_id: str,
        task_id: str,
        candidates: list[str],
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
        parent_run_id: str | None = None,
        max_depth: int = DEFAULT_MAX_DEPTH,
        depth_budget_divisor: int = 3,
        approval_id: str | None = None,
        created_by: str = "operator",
        stop_event: threading.Event | None = None,
        read_only_only: bool = False,
        approval_resolver: Callable[[str], bool] | None = None,
        on_start: Callable[[AgentRun], None] | None = None,
        specialization: AgentSpecialization = AgentSpecialization.GENERAL,
        swarm_id: str | None = None,
        workspace: str | None = None,
        skill_names: Sequence[str] = (),
    ) -> AgentRun:
        if not candidates:
            raise AgentError("agent run requires at least one model candidate")
        operation = self.operations.get(operation_id)
        try:
            plan = self.kernel.require_executable_plan(operation_id, required=True)
        except KernelPreconditionError as exc:
            raise AgentPlanError(str(exc)) from exc
        assert plan is not None
        task = plan.task_by_id(task_id)
        if task is None:
            raise AgentPlanError(f"unknown task {task_id} in plan {plan.id}")

        depth = 0
        if parent_run_id is not None:
            parent = self.get_run(parent_run_id)
            depth = parent.depth + 1
            if depth > max_depth:
                raise AgentDepthError(
                    f"subagent depth {depth} exceeds max_depth {max_depth} "
                    f"(parent run {parent_run_id})"
                )
        if task.status is TaskStatus.PENDING:
            self.kernel.start_task(operation_id, task_id)
        elif task.status is not TaskStatus.IN_PROGRESS:
            raise AgentPlanError(f"task {task_id} cannot run from status {task.status.value}")

        model, _ = self.models.resolve_model(candidates[0])
        if not (model.capabilities & {ModelCapability.STRUCTURED_OUTPUT, ModelCapability.TOOLS}):
            raise CapabilityError(model.id, ("structured-output", ModelCapability.TOOLS.value))

        extra_context, memory_entry_ids, skill_ids, learned_skill_ids = self._resolve_context(
            workspace, skill_names, task.title
        )

        run = AgentRun(
            operation_id=operation_id,
            task_id=task_id,
            parent_run_id=parent_run_id,
            depth=depth,
            swarm_id=swarm_id,
            specialization=specialization,
            workspace=workspace,
            skills=tuple(skill_names),
            model_route=tuple(candidates),
            created_by=created_by,
        )
        self.runs.add(run)
        self._append(
            operation_id,
            "agent.run.start",
            {
                "run_id": run.id,
                "task_id": task_id,
                "candidates": list(candidates),
                "depth": depth,
                "specialization": specialization.value,
                "swarm_id": swarm_id,
                "workspace": workspace,
                "skills": list(skill_names),
                "memory_entry_ids": list(memory_entry_ids),
                "skill_ids": list(skill_ids),
                "learned_skill_ids": list(learned_skill_ids),
            },
        )
        del operation
        model_approvals: dict[str, str] = {}
        if on_start is not None:
            on_start(run)
        try:
            steps = plan_legacy_task(
                self,
                operation_id,
                run,
                task.title,
                approval_id,
                extra_context,
                approval_resolver=approval_resolver,
                model_approvals=model_approvals,
                stop_event=stop_event,
            )
            self._execute_steps(
                operation_id,
                run,
                steps[:max_steps],
                approval_id,
                extra_context,
                stop_event=stop_event,
                read_only_only=read_only_only,
                approval_resolver=approval_resolver,
                model_approvals=model_approvals,
                max_wall_seconds=max_wall_seconds,
            )
            succeeded = run.status is AgentRunStatus.RUNNING
        except BudgetExceededError as exc:
            self._finish_failed(run, AgentRunStatus.BUDGET_EXCEEDED, str(exc))
            return self.get_run(run.id)
        except ApprovalRequiredError as exc:
            self._finish_failed(run, AgentRunStatus.FAILED, f"approval-required:{exc.approval_id}")
            raise
        except (AgentOutputError, AgentError) as exc:
            self._finish_failed(run, AgentRunStatus.FAILED, str(exc))
            return self.get_run(run.id)
        except ModelError as exc:
            self._finish_failed(run, AgentRunStatus.FAILED, f"provider-error:{exc}")
            return self.get_run(run.id)

        if succeeded:
            self._settle_run(operation_id, run, len(steps), workspace, learned_skill_ids)
        return self.get_run(run.id)

    def run_intent(
        self,
        claim: IntentClaim,
        candidates: list[str],
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
        parent_run_id: str | None = None,
        max_depth: int = DEFAULT_MAX_DEPTH,
        depth_budget_divisor: int = 3,
        approval_id: str | None = None,
        created_by: str = "operator",
        stop_event: threading.Event | None = None,
        read_only_only: bool = False,
        approval_resolver: Callable[[str], bool] | None = None,
        on_start: Callable[[AgentRun], None] | None = None,
        specialization: AgentSpecialization = AgentSpecialization.GENERAL,
        swarm_id: str | None = None,
        workspace: str | None = None,
        skill_names: Sequence[str] = (),
        lease_seconds: int = 60,
        step_budget: SharedStepBudget | None = None,
        wall_deadline: float | None = None,
    ) -> AgentRun:
        """Execute one claimed intent without planning or completing its task.

        Every invocation is a new attempt worker. Durable intent checkpoints,
        rather than the legacy fixed-step run checkpoints, are the only resume
        mechanism. A stale lease is a worker-fatal fencing error, never model
        feedback.
        """
        del depth_budget_divisor  # children keep the legacy run_task depth contract
        if not candidates:
            raise AgentError("agent run requires at least one model candidate")
        if not 1 <= lease_seconds <= 3600:
            raise AgentError("lease_seconds must be between 1 and 3600")
        worker = _IntentWorker.from_claim(claim)
        worker.wall_deadline = wall_deadline
        if worker.wall_deadline is None and max_wall_seconds is not None:
            worker.wall_deadline = time.monotonic() + max_wall_seconds
        # The persisted claim is authoritative even for direct callers that
        # omit the scheduler's redundant read_only_only argument.
        read_only_only = read_only_only or claim.node.payload.get("read_only") is True
        operation_id = worker.lease.operation_id
        task = self._validate_intent_claim(claim)
        task_id = task.id

        depth = 0
        if parent_run_id is not None:
            parent = self.get_run(parent_run_id)
            depth = parent.depth + 1
            if depth > max_depth:
                raise AgentDepthError(
                    f"subagent depth {depth} exceeds max_depth {max_depth} "
                    f"(parent run {parent_run_id})"
                )
        model, _ = self.models.resolve_model(candidates[0])
        if not (model.capabilities & {ModelCapability.STRUCTURED_OUTPUT, ModelCapability.TOOLS}):
            raise CapabilityError(model.id, ("structured-output", ModelCapability.TOOLS.value))
        extra_context, memory_entry_ids, skill_ids, learned_skill_ids = self._resolve_context(
            workspace,
            skill_names,
            str(claim.node.payload.get("next_test") or task.title),
        )

        if task.status is TaskStatus.PENDING:
            self._assert_intent_lease(worker.lease)
            self.kernel.start_task(operation_id, task_id)
        elif task.status is not TaskStatus.IN_PROGRESS:
            if claim.node.payload.get("kind") == IntentKind.VERIFICATION.value:
                self.work.close_intent(
                    worker.intent_id,
                    "blocked",
                    f"task {task_id} is {task.status.value}",
                    lease=worker.lease,
                )
            raise AgentPlanError(f"task {task_id} cannot run from status {task.status.value}")

        run = AgentRun(
            operation_id=operation_id,
            task_id=task_id,
            parent_run_id=parent_run_id,
            depth=depth,
            swarm_id=swarm_id,
            specialization=specialization,
            workspace=workspace,
            skills=tuple(skill_names),
            model_route=tuple(candidates),
            created_by=created_by,
        )
        persisted = False
        model_approvals: dict[str, str] = {}
        try:
            self._assert_intent_lease(worker.lease)
            self.runs.add(run)
            persisted = True
            self._append_intent_event(
                worker,
                "agent.run.start",
                {
                    "run_id": run.id,
                    "task_id": task_id,
                    "candidates": list(candidates),
                    "depth": depth,
                    "specialization": specialization.value,
                    "swarm_id": swarm_id,
                    "workspace": workspace,
                    "skills": list(skill_names),
                    "memory_entry_ids": list(memory_entry_ids),
                    "skill_ids": list(skill_ids),
                    "learned_skill_ids": list(learned_skill_ids),
                },
            )
            if on_start is not None:
                on_start(run)
            self._save_intent_checkpoint(
                worker,
                self._intent_checkpoint_text(
                    worker,
                    f"claimed; next_test={claim.node.payload.get('next_test', '')}",
                ),
            )
            if str(claim.node.payload.get("kind") or "") == IntentKind.VERIFICATION.value:
                reason = self._execute_verification_intent(
                    worker,
                    run,
                    approval_id,
                    approval_resolver=approval_resolver,
                    stop_event=stop_event,
                    model_approvals=model_approvals,
                    lease_seconds=lease_seconds,
                    max_wall_seconds=max_wall_seconds,
                    step_budget=step_budget,
                    wall_deadline=wall_deadline,
                )
            else:
                reason = self._execute_intent_steps(
                    worker,
                    run,
                    approval_id,
                    extra_context,
                    max_steps=max_steps,
                    max_wall_seconds=max_wall_seconds,
                    stop_event=stop_event,
                    read_only_only=read_only_only,
                    approval_resolver=approval_resolver,
                    model_approvals=model_approvals,
                    lease_seconds=lease_seconds,
                    step_budget=step_budget,
                    wall_deadline=wall_deadline,
                )
            current = self.work.graph.get(worker.intent_id)
            self._expire_intent_if_requested(worker, reason)
            current = self.work.graph.get(worker.intent_id)
            if current.state is NodeState.DONE:
                # Intent success is deliberately not task/goal success and does
                # not feed legacy skill extraction or graph-outcome learning.
                self._finish_intent_run(
                    run,
                    worker,
                    AgentRunStatus.COMPLETED,
                    f"intent {worker.intent_id} done",
                )
            else:
                reason = reason or (
                    f"intent {worker.intent_id} is {current.state.value}, not done"
                )
                if current.state is NodeState.RUNNING:
                    self._save_intent_checkpoint(
                        worker,
                        self._intent_checkpoint_text(worker, reason),
                    )
                self._finish_intent_run(run, worker, AgentRunStatus.FAILED, reason)
        except BudgetExceededError as exc:
            if not persisted:
                raise
            self._finish_intent_after_error(
                run, worker, AgentRunStatus.BUDGET_EXCEEDED, str(exc)
            )
            return self.get_run(run.id)
        except GraphConflictError as exc:
            if persisted:
                self._finish_intent_run(
                    run,
                    worker,
                    AgentRunStatus.FAILED,
                    f"intent lease fencing failed: {exc}",
                )
            raise
        except ApprovalRequiredError as exc:
            if persisted:
                self._finish_intent_after_error(
                    run,
                    worker,
                    AgentRunStatus.FAILED,
                    f"approval-required:{exc.approval_id}",
                )
            raise
        except (AgentOutputError, AgentError) as exc:
            if not persisted:
                raise
            self._finish_intent_after_error(run, worker, AgentRunStatus.FAILED, str(exc))
            return self.get_run(run.id)
        except ModelError as exc:
            if not persisted:
                raise
            reason = f"provider-error:{exc}"
            self._finish_intent_after_error(run, worker, AgentRunStatus.FAILED, reason)
            return self.get_run(run.id)
        except Exception as exc:
            # Includes non-GraphError heartbeat failures and host/adapter contract
            # violations. They are fatal to this worker and must not be converted
            # into corrective model feedback.
            if persisted:
                self._finish_intent_after_error(run, worker, AgentRunStatus.FAILED, str(exc))
            raise
        return self.get_run(run.id)

    def _validate_intent_claim(self, claim: IntentClaim) -> Any:
        lease = claim.lease
        node = claim.node
        if (
            node.kind is not NodeKind.INTENT
            or node.id != lease.intent_id
            or node.operation_id != lease.operation_id
        ):
            raise GraphConflictError("claim node and lease do not identify the same intent")
        writer = self.operations.exploration_writer(lease.operation_id)
        if (
            writer.exploration_mode is not ExplorationMode.ENGINE
            or writer.writer_epoch != lease.writer_epoch
        ):
            raise GraphConflictError("claim does not belong to the current ENGINE writer")
        persisted = self.work.graph.get(lease.intent_id)
        if (
            persisted.kind is not NodeKind.INTENT
            or persisted.task_id != node.task_id
            or persisted.operation_id != lease.operation_id
            or persisted.payload.get("writer_epoch") != lease.writer_epoch
            or node.payload.get("writer_epoch") != lease.writer_epoch
        ):
            raise GraphConflictError("claimed intent writer, epoch or task is stale")
        self._assert_intent_lease(lease)
        try:
            plan = self.kernel.require_executable_plan(lease.operation_id, required=True)
        except KernelPreconditionError as exc:
            raise AgentPlanError(str(exc)) from exc
        assert plan is not None
        task = plan.task_by_id(node.task_id)
        if task is None:
            raise AgentPlanError(f"unknown task {node.task_id} in plan {plan.id}")
        return task

    def _execute_intent_steps(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        approval_id: str | None,
        extra_context: str,
        *,
        max_steps: int,
        max_wall_seconds: float | None,
        stop_event: threading.Event | None,
        read_only_only: bool,
        approval_resolver: Callable[[str], bool] | None,
        model_approvals: dict[str, str],
        lease_seconds: int,
        step_budget: SharedStepBudget | None = None,
        wall_deadline: float | None = None,
    ) -> str | None:
        deadline_at = wall_deadline
        if deadline_at is None and max_wall_seconds is not None:
            deadline_at = time.monotonic() + max_wall_seconds
        consecutive_rejects = 0
        repeat_counts: dict[str, int] = {}
        budget_rejects = 0
        claimed_close_rejects = 0
        repeat_notes: list[str] = []
        initial_rejection = str(
            self.work.graph.get(worker.intent_id).payload.get("last_rejection") or ""
        )
        rejection_notes = (
            _rejection_block(
                [initial_rejection],
                ", ".join(self.operations.get(run.operation_id).scope.includes),
            )
            if initial_rejection
            else ""
        )
        turn = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                return "cancelled by the operator"
            if deadline_at is not None and time.monotonic() > deadline_at:
                return "wall deadline reached"
            current = self.work.graph.get(worker.intent_id)
            if current.payload.get("cancel_requested"):
                return str(current.payload.get("cancel_reason") or "time governor stopped intent")
            if current.state is not NodeState.RUNNING:
                return None
            if step_budget is not None:
                if not step_budget.reserve():
                    return "intent executor exhausted shared step budget before completion"
            elif turn >= max_steps:
                return f"intent executor exhausted max_steps={max_steps} before completion"
            worker.turns += 1
            context = self.work.graph.get_intent_context(
                worker.intent_id, continuation_limit=64
            )
            notes = extra_context
            if repeat_notes:
                notes = _repeat_block(repeat_notes) + notes
                repeat_notes.clear()
            with self._intent_heartbeat(worker, lease_seconds):
                commands = self._execute_intent_prompt(
                    worker,
                    run,
                    context,
                    turn,
                    approval_id,
                    notes,
                    approval_resolver=approval_resolver,
                    model_approvals=model_approvals,
                    stop_event=stop_event,
                    rejection_notes=rejection_notes,
                )
            rejects: list[str] = []
            applied = 0
            for command in commands:
                if stop_event is not None and stop_event.is_set():
                    return "cancelled by the operator"
                self._note_repeat(
                    run,
                    command,
                    repeat_counts,
                    repeat_notes,
                    intent_id=worker.intent_id,
                    lease=worker.lease,
                )
                with self._intent_heartbeat(worker, lease_seconds):
                    reason = self._apply_intent_command(
                        worker,
                        run,
                        command,
                        read_only_only=read_only_only,
                        approval_resolver=approval_resolver,
                        stop_event=stop_event,
                    )
                if reason is not None:
                    rejects.append(reason)
                    if "failure_class=budget" in reason:
                        budget_rejects += 1
                        if (
                            budget_rejects >= 2
                            and self.work.graph.get(worker.intent_id).state
                            is NodeState.RUNNING
                        ):
                            facts = self.work.graph.facts_of(worker.intent_id)
                            close = CloseIntentCommand(
                                type="close_intent",
                                intent_id=worker.intent_id,
                                outcome=(
                                    "done"
                                    if any(
                                        fact.state is NodeState.CONFIRMED
                                        for fact in facts
                                    )
                                    else "exhausted"
                                ),
                                reason="budget exhausted; tool calls refused",
                            )
                            self._apply_intent_command(
                                worker,
                                run,
                                close,
                                read_only_only=read_only_only,
                                approval_resolver=approval_resolver,
                                stop_event=stop_event,
                            )
                            return "intent budget exhausted"
                    if "has only claimed facts" in reason:
                        claimed_close_rejects += 1
                        if (
                            claimed_close_rejects >= 2
                            and self.work.graph.get(worker.intent_id).state
                            is NodeState.RUNNING
                        ):
                            close = CloseIntentCommand(
                                type="close_intent",
                                intent_id=worker.intent_id,
                                outcome="exhausted",
                                reason="claimed facts only; no bound evidence to close done",
                            )
                            self._apply_intent_command(
                                worker,
                                run,
                                close,
                                read_only_only=read_only_only,
                                approval_resolver=approval_resolver,
                                stop_event=stop_event,
                            )
                            return "intent closed exhausted: claimed facts only"
                    if not (
                        approval_resolver is not None and reason.startswith("approval-required")
                    ):
                        consecutive_rejects += 1
                    if consecutive_rejects > MAX_CONSECUTIVE_REJECTS:
                        raise AgentError(
                            "too many consecutive rejected commands "
                            f"(>{MAX_CONSECUTIVE_REJECTS})"
                        )
                    continue
                consecutive_rejects = 0
                budget_rejects = 0
                applied += 1
                if self.work.graph.get(worker.intent_id).state is not NodeState.RUNNING:
                    # A terminal CAS invalidates the lease, so no post-close
                    # checkpoint is possible (and none is needed for resume).
                    return None
                self._remember_intent_work(worker, command)
                self._save_intent_checkpoint(
                    worker,
                    self._intent_checkpoint_text(
                        worker, f"turn {turn + 1}: applied {command.type}"
                    ),
                )
            rejection_notes = (
                _rejection_block(
                    rejects,
                    ", ".join(self.operations.get(run.operation_id).scope.includes),
                )
                if rejects
                else ""
            )
            if not applied and self.work.graph.get(worker.intent_id).state is NodeState.RUNNING:
                self._save_intent_checkpoint(
                    worker,
                    self._intent_checkpoint_text(
                        worker, f"turn {turn + 1}: no durable command; {rejection_notes}"
                    ),
                )
            turn += 1

    def _execute_verification_intent(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        approval_id: str | None,
        *,
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
        model_approvals: dict[str, str],
        lease_seconds: int,
        max_wall_seconds: float | None,
        step_budget: SharedStepBudget | None = None,
        wall_deadline: float | None = None,
    ) -> str | None:
        """Execute one system verification intent in its own run.

        The planning model is consulted for a plan grounded in saved refs; the
        verdict itself comes only from governed replay and the existing strict
        validation/false-positive paths. This worker never closes the task.
        """
        operation_id = run.operation_id
        intent = self.work.graph.get(worker.intent_id)
        finding_id = str(intent.payload.get("finding_id") or "")
        finding = self.kernel.kernel.get_finding(finding_id)
        if finding is None or finding.operation_id != operation_id:
            return self._block_verification_intent(
                worker, run, f"verification finding {finding_id} is missing or foreign"
            )
        if stop_event is not None and stop_event.is_set():
            return "cancelled by the operator"
        deadline = wall_deadline
        if deadline is None and max_wall_seconds is not None:
            deadline = time.monotonic() + max_wall_seconds
        if step_budget is not None:
            if not step_budget.reserve():
                return "intent executor exhausted shared step budget before completion"
            worker.turns += 1
        try:
            evidence = self.verification.evidence(operation_id, finding_id)
        except (EvidenceResolutionError, KernelError, ArtifactError) as exc:
            return self._block_verification_intent(
                worker, run, f"verification evidence unavailable: {exc}"
            )
        preflight = self.verification.preflight(evidence)
        if preflight is not None:
            return self._block_verification_intent(
                worker, run, f"verification preflight: {preflight}"
            )
        master = VerificationMaster(
            self._verification_complete(
                worker,
                run,
                approval_id,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                model_approvals=model_approvals,
            )
        )
        proposal: VerificationProposal | None = None
        proposal_error = ""
        with self._intent_heartbeat(worker, lease_seconds):
            try:
                proposal = master.propose(evidence)
            except (VerificationRefusalError, VerificationProposalError) as exc:
                proposal_error = str(exc)
            except (CapabilityError, ModelRoutingError) as exc:
                proposal_error = f"verification route unavailable: {exc}"
        if stop_event is not None and stop_event.is_set():
            return "cancelled by the operator"
        if proposal is None:
            return self._block_verification_intent(
                worker, run, f"verification proposal: {proposal_error}"
            )
        if not proposal.verifiable or proposal.plan is None:
            return self._block_verification_intent(
                worker, run, f"verification blocked: {proposal.reason}"
            )
        if deadline is not None and time.monotonic() > deadline:
            return "wall deadline reached"
        plan = proposal.plan
        result: VerificationResult | None = None
        verify_error = ""
        with self._intent_heartbeat(worker, lease_seconds):
            try:
                result = self.verification.verify(
                    operation_id,
                    plan,
                    task_id=run.task_id,
                    intent_id=worker.intent_id,
                    approval_resolver=approval_resolver,
                )
            except ApprovalRequiredError as exc:
                verify_error = f"verification approval required: {exc.approval_id}"
            except ToolExecutionError as exc:
                verify_error = failure_feedback(exc, self.redactor)
        if stop_event is not None and stop_event.is_set():
            return "cancelled by the operator"
        if result is None:
            return self._block_verification_intent(worker, run, verify_error)
        self._append_intent_event(
            worker,
            "agent.step",
            {
                "run_id": run.id,
                "step": "verification-verdict",
                "finding_id": finding_id,
                "verdict": result.verdict.value,
                "verification_run_id": result.verification_run_id(),
                "reason": result.reason[:500],
            },
        )
        if result.verdict in (
            VerificationVerdict.REPRODUCED,
            VerificationVerdict.REFUTED,
        ):
            try:
                with self._intent_heartbeat(worker, lease_seconds):
                    self._apply_verification_verdict(worker, run, finding, result)
            except GraphConflictError:
                raise
            except (
                KernelError,
                ArtifactError,
                EvidenceResolutionError,
                GraphError,
                TrafficError,
            ) as exc:
                return self._block_verification_intent(
                    worker, run, f"verification apply failed: {exc}"
                )
            self._record_verification_learning(run)
            return None
        return self._block_verification_intent(
            worker, run, f"verification {result.verdict.value}: {result.reason}"
        )

    def _apply_verification_verdict(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        finding: Any,
        result: VerificationResult,
    ) -> None:
        operation_id = run.operation_id
        if finding.status in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
            self.verification.apply(
                operation_id,
                finding.id,
                result,
                note=f"intent:{worker.intent_id}",
            )
        self._assert_intent_lease(worker.lease)
        run_ids = tuple(
            dict.fromkeys(
                item
                for item in (
                    *(obs.run_id for obs in result.observations if obs.run_id),
                    result.verification_run_id(),
                )
                if item
            )
        )[:8]
        artifact_ids = tuple(
            dict.fromkeys(
                ref.id
                for ref in result.evidence_refs
                if ref.kind is EvidenceKind.ARTIFACT
            )
        )[:8]
        summary = (
            f"Independent verification {result.verdict.value} for finding "
            f"{finding.id}: {result.reason}"
        )[:2000]
        self.work.record_fact(
            worker.intent_id,
            summary,
            artifact_ids=artifact_ids,
            run_ids=run_ids,
            lease=worker.lease,
        )
        self._assert_intent_lease(worker.lease)
        self.work.close_intent(worker.intent_id, "done", reason="", lease=worker.lease)

    def _block_verification_intent(
        self, worker: _IntentWorker, run: AgentRun, reason: str
    ) -> str:
        text = " ".join(reason.split())[:500] or "verification blocked"
        self._append_intent_event(
            worker,
            "agent.step",
            {
                "run_id": run.id,
                "step": "verification-blocked",
                "reason": text,
            },
        )
        self._assert_intent_lease(worker.lease)
        self.work.close_intent(worker.intent_id, "blocked", text, lease=worker.lease)
        return text

    def _record_verification_learning(self, run: AgentRun) -> None:
        if run.workspace is not None and self.learned_skills is not None:
            try:
                self.learned_skills.record_finding_outcomes(
                    run.operation_id, run.workspace
                )
            except Exception:  # noqa: BLE001 - learning never changes the verdict
                pass
        self._record_graph_outcome(run)

    def _verification_complete(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        approval_id: str | None,
        *,
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
        model_approvals: dict[str, str],
    ) -> Callable[[ChatRequest], ChatResponse]:
        def complete(request: ChatRequest) -> ChatResponse:
            current_approval = approval_id or model_approvals.get("id")
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise AgentError("cancelled by the operator")
                self._assert_intent_lease(worker.lease)
                try:
                    return self.models.chat(
                        run.operation_id,
                        run.model_route[0],
                        request.messages,
                        max_tokens=request.max_tokens,
                        temperature=request.temperature,
                        response_format=request.response_format,
                        approval_id=current_approval,
                        fallbacks=tuple(run.model_route[1:]),
                        task_kind=ModelTaskKind.VERIFICATION,
                        extra_payload={
                            "agent_run_id": run.id,
                            "intent_id": worker.intent_id,
                            "verification": True,
                        },
                    )
                except ApprovalRequiredError as exc:
                    if approval_resolver is None:
                        raise
                    if not approval_resolver(exc.approval_id):
                        raise AgentError(
                            f"operator denied approval {exc.approval_id} for verification"
                        ) from exc
                    self._assert_intent_lease(worker.lease)
                    self.kernel.approve(exc.approval_id, decided_by="subagent")
                    current_approval = exc.approval_id
                    model_approvals["id"] = current_approval
                except ToolStateError as exc:
                    # A rules-routed independent model has a different approval
                    # action; retry once without binding the primary approval.
                    if current_approval is not None and "action" in str(exc):
                        current_approval = None
                        continue
                    raise

        return complete

    def _execute_intent_prompt(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        context: IntentContext,
        turn: int,
        approval_id: str | None,
        extra_context: str,
        *,
        approval_resolver: Callable[[str], bool] | None,
        model_approvals: dict[str, str],
        stop_event: threading.Event | None,
        rejection_notes: str,
    ) -> tuple[AgentCommand, ...]:
        def build(level: int) -> str:
            core = self.execution.context.core(run.operation_id, run.task_id)
            tools = self._tools_excerpt(
                run.operation_id, run, discovery_only=level >= 2
            )
            observations = self._observation_excerpt(
                run.operation_id,
                run,
                str(context.intent.payload.get("next_test") or context.intent.text()),
                _CONTEXT_LEVELS.get(level, 2),
                intent_id=worker.intent_id,
            )
            blackboard = Blackboard.from_events(self.operations.events(run.operation_id))
            visible = self._blackboard_excerpt(
                blackboard, run.id, _CONTEXT_LEVELS.get(level, 2)
            )
            prompt = (
                f"{_INTENT_EXECUTOR_INSTRUCTION}{profile_for(run.specialization).executor_focus}\n"
                f"{core.content}\n{tools}\n{self._scope_notice(run.operation_id)}"
                f"{self._render_intent_context(context, worker, level)}\n"
                f"{rejection_notes}"
                f"Blackboard:\n{visible or '(empty)'}\n"
                f"Observations:\n{observations or '(empty)'}"
            )
            if extra_context:
                prompt += f"\n\n{extra_context}"
            if level:
                prompt += f"\n\n[context trimmed to fit the window: level {level}]"
            return prompt

        commands = self._call_model(
            run.operation_id,
            run,
            build(0),
            parse_executor_output,
            approval_id,
            approval_resolver=approval_resolver,
            model_approvals=model_approvals,
            stop_event=stop_event,
            rebuild=build,
            intent_id=worker.intent_id,
            intent_lease=worker.lease,
            wall_deadline=worker.wall_deadline,
        )
        _ensure_complete_tool_calls(commands, self._stop_reasons.get(run.id, ""))
        next_test = str(context.intent.payload.get("next_test") or context.intent.text())
        self._append_intent_event(
            worker,
            "agent.step",
            {
                "run_id": run.id,
                "step": turn,
                "title": next_test,
                "commands": [command_summary(command) for command in commands],
            },
        )
        return commands

    def _render_intent_context(
        self, context: IntentContext, worker: _IntentWorker, level: int
    ) -> str:
        limit = _CONTEXT_LEVELS.get(level, 2)

        def nodes(items: Sequence[Any], *, max_items: int | None = None) -> str:
            if not items:
                return "(none)"
            values = list(items)
            if max_items is not None:
                values = values[:max_items]
            return "\n".join(
                f"- {item.id} [{item.state.value}] {item.text() or item.text('summary')}"
                for item in values
            )

        payload = context.intent.payload
        checkpoint = context.checkpoint or worker.checkpoint
        completed = checkpoint.completed_work if checkpoint else tuple(worker.completed_work)
        continuation_limit = None if level == 0 else limit
        return (
            f"Claimed intent: {context.intent.id}; attempt {worker.lease.attempt}; "
            f"writer_epoch {worker.lease.writer_epoch}\n"
            f"Title: {context.intent.text()}\n"
            f"next_test: {payload.get('next_test', '')}\n"
            f"stop_condition: {payload.get('stop_condition', '')}\n"
            f"observation_scope: {json.dumps(payload.get('observation_scope'), sort_keys=True)}\n"
            + (
                "Differential probe: execute web.differential once with this structured spec; "
                "baseline/control/mutation are evaluated together and a signal is not a finding:\n"
                + json.dumps(payload.get("probe"), ensure_ascii=False, sort_keys=True)
                + "\n"
                if payload.get("probe")
                else ""
            )
            + f"Parent facts:\n{nodes(context.parent_facts)}\n"
            f"Prerequisites:\n{nodes(context.prerequisites)}\n"
            f"Facts:\n{nodes(context.facts.items, max_items=limit)}\n"
            f"Findings:\n{nodes(context.findings.items, max_items=limit)}\n"
            f"Continuations:\n{nodes(context.continuations.items, max_items=continuation_limit)}\n"
            f"Checkpoint: {checkpoint.checkpoint if checkpoint else '(none)'}\n"
            f"Completed work: {json.dumps(list(completed), ensure_ascii=False)}\n"
            f"Already-run ToolRun ids: {json.dumps(list(context.already_run))}"
        )

    @staticmethod
    def _intent_checkpoint_text(worker: _IntentWorker, detail: str) -> str:
        text = f"attempt={worker.lease.attempt}; turn={worker.turns}; {detail.strip()}"
        return text[:4000] if text.strip() else "intent worker checkpoint"

    def _save_intent_checkpoint(
        self, worker: _IntentWorker, checkpoint: str
    ) -> IntentCheckpoint:
        expected_version = worker.checkpoint.version if worker.checkpoint is not None else 0
        worker.checkpoint = self.work.graph.save_intent_checkpoint(
            worker.lease,
            checkpoint=checkpoint,
            completed_work=tuple(worker.completed_work),
            expected_version=expected_version,
        )
        return worker.checkpoint

    def _checkpoint_intent_failure(self, worker: _IntentWorker, reason: str) -> None:
        if self.work.graph.get(worker.intent_id).state is NodeState.RUNNING:
            self._save_intent_checkpoint(
                worker, self._intent_checkpoint_text(worker, f"worker stopped: {reason}")
            )

    def _expire_intent_if_requested(self, worker: _IntentWorker, reason: str | None) -> None:
        intent = self.work.graph.get(worker.intent_id)
        if (
            intent.state is NodeState.RUNNING
            and intent.payload.get("cancel_action") == "expire"
        ):
            self.work.graph.close_intent(
                worker.intent_id,
                NodeState.EXHAUSTED.value,
                reason or "expired by the time governor",
                lease=worker.lease,
            )

    def _finish_intent_after_error(
        self,
        run: AgentRun,
        worker: _IntentWorker,
        status: AgentRunStatus,
        reason: str,
    ) -> None:
        try:
            self._checkpoint_intent_failure(worker, reason)
            self._expire_intent_if_requested(worker, reason)
        except GraphConflictError as fence_error:
            self._finish_intent_run(
                run,
                worker,
                AgentRunStatus.FAILED,
                f"intent lease fencing failed: {fence_error}",
            )
            raise
        self._finish_intent_run(run, worker, status, reason)

    def _remember_intent_work(self, worker: _IntentWorker, command: AgentCommand) -> None:
        summary = json.dumps(command_summary(command), ensure_ascii=False, sort_keys=True)
        summary = self.redactor.redact(summary).text
        label = f"{command.type}: {summary}"[:200].strip()
        if label:
            worker.completed_work.append(label)
            del worker.completed_work[:-64]

    def _finish_intent_run(
        self,
        run: AgentRun,
        worker: _IntentWorker,
        status: AgentRunStatus,
        reason: str,
    ) -> None:
        # AgentRun settlement is local worker bookkeeping. In particular, a
        # stale lease must still leave a FAILED run instead of an immortal one.
        if run.status is AgentRunStatus.RUNNING:
            run.finish(status)
            self.runs.finish(run)
        self._append(
            run.operation_id,
            "agent.run.finish",
            {
                "run_id": run.id,
                "intent_id": worker.intent_id,
                "status": status.value,
                "reason": reason,
                "steps": worker.turns,
            },
        )

    def _settle_run(
        self,
        operation_id: str,
        run: AgentRun,
        steps: int,
        workspace: str | None,
        learned_skill_ids: Sequence[str],
    ) -> None:
        """End a run by what its task actually reached, not by "no exception".

        A task left BLOCKED is not a success: the closing attempts are spent and
        the plan says so, yet the run used to return COMPLETED — the caller then
        read a finished run over an unmet objective. A closed task is the only
        success, including the honest negative result of
        ``complete_task(no_finding=...)``. Learning hangs off the same verdict.
        """
        status = self._task_status(operation_id, run.task_id)
        if status is TaskStatus.DONE:
            run.finish(AgentRunStatus.COMPLETED)
            self.runs.finish(run)
            self._append(
                operation_id,
                "agent.run.finish",
                {"run_id": run.id, "status": run.status.value, "steps": steps},
            )
            self._record_graph_outcome(run)
            self._learn_from_run(operation_id, run, workspace, learned_skill_ids)
            return
        reached = status.value if status is not None else "missing"
        reason = (
            f"task {run.task_id} blocked: closing attempts spent without evidence"
            if (operation_id, run.task_id) in self._blocked_by_closing
            else f"task {run.task_id} not closed (still {reached})"
        )
        self._finish_failed(run, AgentRunStatus.FAILED, reason)

    def _record_graph_outcome(self, run: AgentRun) -> None:
        """Attribute only independently verified finding verdicts to graph skills."""
        if self.skill_graph is None or self.learned_skills is None or run.workspace is None:
            return
        try:
            self.skill_graph.sync_finding_outcomes(run.operation_id, run.workspace)
        except Exception:  # noqa: BLE001 - learning must never change the run verdict
            return

    def _learn_from_run(
        self,
        operation_id: str,
        run: AgentRun,
        workspace: str | None,
        learned_skill_ids: Sequence[str],
    ) -> None:
        """Close the self-learning loop on a successful run.

        Attribute this run's objective outcome to the skills it reused, then
        distil a new candidate from the episode. Learning is advisory: a failure
        here must never turn a finished run into a failed one. Only a COMPLETED
        run is an episode worth attributing — a blocked or cancelled one would
        teach the skills a defeat they did not cause.
        """
        if run.status is not AgentRunStatus.COMPLETED:
            return
        if self.learned_skills is None or workspace is None:
            return
        try:
            invalid = self._invalid_action_count(operation_id, run.id)
            if learned_skill_ids:
                self.learned_skills.record_reuse_outcome(
                    learned_skill_ids, invalid_actions=invalid
                )
            self.learned_skills.extract(operation_id, workspace, run.id)
        except Exception:  # noqa: BLE001 - learning never breaks a finished run
            return

    def _invalid_action_count(self, operation_id: str, run_id: str) -> int:
        return sum(
            event.event_type == "agent.command.rejected"
            and event.payload.get("run_id") == run_id
            for event in self.operations.events(operation_id)
        )

    def repair_interrupted(self, run_id: str) -> AgentRun | None:
        """Settle an interrupted run without replaying any tool or remote action."""
        run = self.get_run(run_id)
        if run.status is not AgentRunStatus.RUNNING:
            return None
        if self._task_status(run.operation_id, run.task_id) is TaskStatus.DONE:
            self._settle_run(run.operation_id, run, 0, run.workspace, ())
        else:
            self._finish_failed(
                run,
                AgentRunStatus.FAILED,
                "interrupted before settlement; start a new run instead of replaying",
            )
        self._append_event(
            OperationEvent(
                operation_id=run.operation_id,
                event_type="agent.run.repaired",
                payload={"run_id": run.id, "status": run.status.value},
            )
        )
        return self.get_run(run.id)

    def resume(self, run_id: str) -> AgentRun | None:
        """Pick an interrupted run up from its last checkpoint.

        The same steps list, the index the run died on; the model sees the
        blackboard as it is now, so a warm restart can still choose a different
        branch — that is the point.
        """
        run = self.get_run(run_id)
        if run.status is not AgentRunStatus.RUNNING:
            return None
        checkpoint = self.checkpoints.get(run_id) if self.checkpoints else None
        if checkpoint is None:
            return None
        steps, next_index = checkpoint
        if next_index >= len(steps):
            return None
        # resume does not re-plan: the stored steps, cut at the checkpoint
        leftover = steps[next_index:]
        extra_context, _, _, _ = self._resolve_context(run.workspace, list(run.skills))
        self._execute_steps(
            run.operation_id,
            run,
            leftover,
            None,
            extra_context,
        )
        if run.status is AgentRunStatus.RUNNING:
            self._settle_run(run.operation_id, run, len(steps), run.workspace, ())
        if self.checkpoints is not None:
            self.checkpoints.drop(run.id)
        return self.get_run(run.id)

    def _resolve_context(
        self, workspace: str | None, skill_names: Sequence[str], task_text: str = ""
    ) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Resolve memory digest and skill fragments before the run is recorded.

        Fails fast (no run row, no events) when the workspace or a skill is
        unavailable. Learned skills are advisory: a failure there never blocks a
        run, and they are clearly labelled as agent-distilled and unverified so
        they can never outrank operator instructions.
        """
        sections: list[str] = []
        memory_entry_ids: tuple[str, ...] = ()
        skill_ids: tuple[str, ...] = ()
        learned_ids: tuple[str, ...] = ()
        if workspace is not None:
            if self.memory is None:
                raise AgentError("campaign memory is not configured")
            digest, memory_entry_ids = self.memory.digest(workspace)
            if digest:
                sections.append("Campaign memory (operator-curated, read-only):\n" + digest)
        if skill_names:
            if self.skills is None:
                raise AgentError("skills are not configured")
            fragment, skill_ids = self.skills.prompt_fragment(skill_names, workspace)
            if fragment:
                sections.append("Installed skills (trusted operator instructions):\n" + fragment)
        if workspace is not None and self.learned_skills is not None:
            try:
                if self.skill_graph is not None:
                    learned, learned_ids = self.skill_graph.prompt_fragment(workspace, task_text)
                else:
                    learned, learned_ids = self.learned_skills.prompt_fragment(workspace, task_text)
            except Exception:  # noqa: BLE001 - learned skills must never block a run
                learned, learned_ids = "", ()
            if learned:
                sections.append(
                    "Learned skills (agent-distilled, unverified — weigh against "
                    "operator instructions and current evidence):\n" + learned
                )
        return "\n\n".join(sections), memory_entry_ids, skill_ids, learned_ids

    def _stop_requested(self, run: AgentRun, stop_event: threading.Event | None) -> bool:
        """Cooperative cancellation: the operator's stop wins over the budget."""
        if stop_event is None or not stop_event.is_set():
            return False
        self._finish_failed(run, AgentRunStatus.FAILED, "cancelled by the operator")
        return True

    def _deadline_hit(self, run: AgentRun, deadline_at: float | None) -> bool:
        if deadline_at is None or time.monotonic() <= deadline_at:
            return False
        self._finish_failed(run, AgentRunStatus.FAILED, "wall deadline reached")
        return True

    def _execute_steps(
        self,
        operation_id: str,
        run: AgentRun,
        steps: tuple[str, ...],
        approval_id: str | None,
        extra_context: str,
        *,
        stop_event: threading.Event | None = None,
        read_only_only: bool = False,
        approval_resolver: Callable[[str], bool] | None = None,
        model_approvals: dict[str, str] | None = None,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
    ) -> None:
        consecutive_rejects = 0
        deadline_at = None if max_wall_seconds is None else time.monotonic() + max_wall_seconds
        repeat_counts: dict[str, int] = {}
        repeat_notes: list[str] = []
        sites = SiteWindow()
        for index, step in enumerate(steps):
            if run.status is not AgentRunStatus.RUNNING:
                return
            if self._stop_requested(run, stop_event) or self._deadline_hit(run, deadline_at):
                return
            if self.checkpoints is not None:
                # the point the run resumes from if it dies on this step
                self.checkpoints.save(run.id, operation_id, run.task_id, steps, index)
            if repeat_notes:
                extra_context = _repeat_block(repeat_notes) + extra_context
            self._record_shadow(operation_id, run.task_id)
            commands = self._execute_step_prompt(
                operation_id,
                run,
                step,
                index,
                approval_id,
                extra_context,
                approval_resolver=approval_resolver,
                model_approvals=model_approvals,
                stop_event=stop_event,
            )
            rejects, consecutive_rejects = self._run_commands(
                operation_id,
                run,
                commands,
                consecutive_rejects,
                read_only_only=read_only_only,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                repeat_counts=repeat_counts,
                repeat_notes=repeat_notes,
                sites=sites,
            )
            if run.status is not AgentRunStatus.RUNNING:
                return
            if run.status is not AgentRunStatus.RUNNING:
                # the site window can end the run from inside the command loop
                return
            if rejects and not self._stop_requested(run, stop_event):
                # the model never learns why a command was refused, so it repeats
                # it; one re-ask per step, with the reasons, is the whole remedy
                retry = self._execute_step_prompt(
                    operation_id,
                    run,
                    step,
                    index,
                    approval_id,
                    extra_context,
                    approval_resolver=approval_resolver,
                    model_approvals=model_approvals,
                    stop_event=stop_event,
                    rejection_notes=_rejection_block(
                        rejects,
                        ", ".join(self.operations.get(operation_id).scope.includes),
                    ),
                )
                _rejects, consecutive_rejects = self._run_commands(
                    operation_id,
                    run,
                    retry,
                    consecutive_rejects,
                    read_only_only=read_only_only,
                    approval_resolver=approval_resolver,
                    stop_event=stop_event,
                    repeat_counts=repeat_counts,
                    repeat_notes=repeat_notes,
                    sites=sites,
                )
                if run.status is not AgentRunStatus.RUNNING:
                    return
        # the planned steps ran out while the task was still open: one forced
        # closing step, or the work silently evaporates with the run
        still_open = self._task_open(operation_id, run.task_id)
        if still_open and not self._stop_requested(run, stop_event):
            self._close_out(
                operation_id,
                run,
                approval_id,
                extra_context,
                approval_resolver=approval_resolver,
                model_approvals=model_approvals,
                stop_event=stop_event,
            )
            if self._task_open(operation_id, run.task_id):
                # the closing attempts are spent: leave the plan truthful
                # instead of a task that hangs "in progress" forever
                try:
                    self.kernel.block_task(operation_id, run.task_id)
                    self._blocked_by_closing.add((operation_id, run.task_id))
                except Exception:  # noqa: BLE001 - a race with the operator's board
                    pass
                self._append_event(
                    OperationEvent(
                        operation_id=operation_id,
                        event_type="task.blocked",
                        payload={
                            "task_id": run.task_id,
                            "reason": "closing attempts spent without evidence",
                        },
                    )
                )

    def _run_commands(
        self,
        operation_id: str,
        run: AgentRun,
        commands: tuple[AgentCommand, ...],
        consecutive_rejects: int,
        *,
        read_only_only: bool,
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
        repeat_counts: dict[str, int] | None = None,
        repeat_notes: list[str] | None = None,
        sites: SiteWindow | None = None,
    ) -> tuple[list[str], int]:
        if self._parallel_read_only_batch(commands, read_only_only=read_only_only):
            return self._run_parallel_commands(
                operation_id,
                run,
                commands,
                consecutive_rejects,
                read_only_only=read_only_only,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                repeat_counts=repeat_counts,
                repeat_notes=repeat_notes,
                sites=sites,
            )
        rejects: list[str] = []
        applied = 0
        for command in commands:
            if self._stop_requested(run, stop_event):
                return rejects, consecutive_rejects
            active = None
            if repeat_counts is not None:
                active = self._active_intent(run.operation_id, run.task_id)
                self._note_repeat(
                    run,
                    command,
                    repeat_counts,
                    repeat_notes,
                    intent_id=active.id if active is not None else None,
                )
            reason = self._apply_command(
                operation_id,
                run,
                command,
                read_only_only=read_only_only,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
            )
            if reason is None:
                consecutive_rejects = 0
                applied += 1
                if sites is not None and isinstance(command, RequestToolRunCommand):
                    self._note_site(run, command, sites, repeat_notes)
                continue
            rejects.append(reason)
            if approval_resolver is not None and reason.startswith("approval-required"):
                # with a resolver in place an approval miss is a bookkeeping
                # step between two real attempts, not a model mistake
                continue
            consecutive_rejects += 1
            if consecutive_rejects > MAX_CONSECUTIVE_REJECTS:
                raise AgentError(
                    f"too many consecutive rejected commands (>{MAX_CONSECUTIVE_REJECTS})"
                )
            if run.status is not AgentRunStatus.RUNNING:
                return rejects, consecutive_rejects
        if applied:
            # a step that got something done does not need re-asking
            return [], consecutive_rejects
        return rejects, consecutive_rejects

    def _parallel_read_only_batch(
        self, commands: tuple[AgentCommand, ...], *, read_only_only: bool
    ) -> bool:
        if not read_only_only or len(commands) < 2:
            return False
        if not all(isinstance(command, RequestToolRunCommand) for command in commands):
            return False
        tool_commands = [
            command for command in commands if isinstance(command, RequestToolRunCommand)
        ]
        try:
            definitions = [
                self.execution.registry.get(command.tool_id).definition for command in tool_commands
            ]
        except Exception:  # noqa: BLE001 - unknown tools use the normal refusal path
            return False
        return all(
            definition.read_only and definition.execution_mode != "sequential"
            for definition in definitions
        )

    def _run_parallel_commands(
        self,
        operation_id: str,
        run: AgentRun,
        commands: tuple[AgentCommand, ...],
        consecutive_rejects: int,
        *,
        read_only_only: bool,
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
        repeat_counts: dict[str, int] | None,
        repeat_notes: list[str] | None,
        sites: SiteWindow | None,
    ) -> tuple[list[str], int]:
        """Run an independent read-only batch concurrently, preserving result order."""
        rejects: list[str] = []
        applied = 0
        active = None
        if repeat_counts is not None:
            active = self._active_intent(run.operation_id, run.task_id)
            for command in commands:
                self._note_repeat(
                    run,
                    command,
                    repeat_counts,
                    repeat_notes,
                    intent_id=active.id if active is not None else None,
                )
        jobs = []
        for index, command in enumerate(commands):
            assert isinstance(command, RequestToolRunCommand)
            definition = self.execution.registry.get(command.tool_id).definition
            semantic = semantic_action(command.tool_id, command.params)
            resources = [resource_key("tool", command.tool_id)]
            if any(key in command.params for key in _SITE_KEYS) or "command" in command.params:
                resources.append(resource_key("target", semantic.target_hash))
            jobs.append(
                ScheduledJob(
                    id=f"{run.id}:{index}",
                    operation_id=operation_id,
                    read_only=definition.read_only,
                    execution_mode=definition.execution_mode,
                    risk=definition.risk_class,
                    resource_keys=tuple(resources),
                )
            )
        by_id = {job.id: command for job, command in zip(jobs, commands, strict=True)}

        def invoke(job: ScheduledJob) -> str | None:
            return self._apply_command(
                operation_id,
                run,
                by_id[job.id],
                read_only_only=read_only_only,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
            )

        reasons = self.execution.execution_scheduler.run_sync(
            tuple(jobs),
            invoke,
            on_skipped=lambda _job: "cancelled before execution",
            should_stop=lambda: self._stop_requested(run, stop_event),
        )
        for command, reason in zip(commands, reasons, strict=True):
            if reason is None:
                consecutive_rejects = 0
                applied += 1
                if sites is not None and isinstance(command, RequestToolRunCommand):
                    self._note_site(run, command, sites, repeat_notes)
                continue
            rejects.append(reason)
            if approval_resolver is not None and reason.startswith("approval-required"):
                continue
            consecutive_rejects += 1
            if consecutive_rejects > MAX_CONSECUTIVE_REJECTS:
                raise AgentError(
                    f"too many consecutive rejected commands (>{MAX_CONSECUTIVE_REJECTS})"
                )
        return ([], consecutive_rejects) if applied else (rejects, consecutive_rejects)

    def _note_site(
        self,
        run: AgentRun,
        command: RequestToolRunCommand,
        sites: SiteWindow,
        notes: list[str] | None,
    ) -> None:
        """Same tool, same place, new payload: the loop the arg-keyed matcher misses."""
        site = call_site(command.tool_id, command.params)
        nudge, stop = sites.record(site)
        if nudge:
            self._append(
                run.operation_id,
                "agent.command.same-site",
                {"run_id": run.id, "tool_id": command.tool_id, "site": site[:200]},
            )
            if notes is not None:
                notes.append(
                    f"{command.tool_id} уже {SITE_NUDGE} раз в одно и то же место с "
                    "разными данными — меняй место, а не payload, или закрывай шаг"
                )
        if stop:
            self._finish_failed(
                run, AgentRunStatus.FAILED, "same site loop: changing payload, same place"
            )

    def _note_repeat(
        self,
        run: AgentRun,
        command: AgentCommand,
        counts: dict[str, int],
        notes: list[str] | None,
        *,
        intent_id: str | None = None,
        lease: IntentLease | None = None,
    ) -> None:
        """The same semantic call earns a note, including after restart.

        For a shell call the key is the normalized signature, not the literal
        text: a retry with a new ``timeout`` or a reordered flag is the same
        attempt and must not reset the count.
        """
        params = getattr(command, "params", None)
        shell_command: str | None = None
        if isinstance(params, dict) and not any(key in params for key in _SITE_KEYS):
            candidate = params.get("command")
            if isinstance(candidate, str):
                shell_command = candidate
        semantic = None
        if isinstance(command, RequestToolRunCommand):
            semantic = semantic_action(command.tool_id, command.params)
            key = f"semantic:{semantic.fingerprint}"
            previous = sum(
                semantic_action(item.tool_id, item.parameters).fingerprint == semantic.fingerprint
                for item in self.execution.list_runs(run.operation_id)
            )
            counts[key] = max(counts.get(key, 0) + 1, previous + 1)
        elif shell_command is not None:
            key = f"{command.type}:shell:{command_signature(shell_command)}"
            counts[key] = counts.get(key, 0) + 1
        else:
            key = f"{command.type}:{repr(sorted(command.model_dump().items()))}"
            counts[key] = counts.get(key, 0) + 1
        if counts[key] != REPEAT_THRESHOLD:
            return
        described = command.model_dump().get("tool_id") or command.type
        if lease is not None:
            self._assert_intent_lease(lease)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=run.operation_id,
                event_type="agent.command.repeated",
                payload={
                    "run_id": run.id,
                    "command": described,
                    "times": counts[key],
                    "intent_id": intent_id,
                    "semantic": semantic.journal_view if semantic is not None else None,
                },
            )
        )
        if notes is not None:
            notes.append(
                f"{described} уже вызывался {counts[key]} раза с теми же "
                "параметрами — смени параметры или инструмент"
            )

    def _task_done(self, operation_id: str, task_id: str) -> bool:
        plan = self.kernel.get_current_plan(operation_id)
        task = plan.task_by_id(task_id) if plan is not None else None
        return task is not None and task.status is TaskStatus.DONE

    def _task_open(self, operation_id: str, task_id: str) -> bool:
        plan = self.kernel.get_current_plan(operation_id)
        task = plan.task_by_id(task_id) if plan is not None else None
        return task is not None and task.status is TaskStatus.IN_PROGRESS

    def _task_status(self, operation_id: str, task_id: str) -> TaskStatus | None:
        plan = self.kernel.get_current_plan(operation_id)
        task = plan.task_by_id(task_id) if plan is not None else None
        return task.status if task is not None else None

    def _close_out(
        self,
        operation_id: str,
        run: AgentRun,
        approval_id: str | None,
        extra_context: str,
        *,
        approval_resolver: Callable[[str], bool] | None,
        model_approvals: dict[str, str] | None,
        stop_event: threading.Event | None,
    ) -> None:
        """Ask for the closing command alone when the plan ran out mid-task."""
        notes = ""
        for _attempt in range(_CLOSE_OUT_ATTEMPTS):
            try:
                commands = self._execute_step_prompt(
                    operation_id,
                    run,
                    _CLOSE_OUT_STEP,
                    len(_CLOSE_OUT_STEP),
                    approval_id,
                    extra_context,
                    approval_resolver=approval_resolver,
                    model_approvals=model_approvals,
                    stop_event=stop_event,
                    rejection_notes=notes,
                )
            except AgentError:
                # a failed closing step must not discard what the run already did
                return
            # a `fail` next to a tool call usually blames the tool, not the task
            if self._task_open(operation_id, run.task_id) and any(
                isinstance(command, RequestToolRunCommand) for command in commands
            ):
                commands = tuple(
                    command for command in commands if not isinstance(command, FailCommand)
                )
            reasons = self._apply_closing(operation_id, run, commands, approval_resolver)
            if not self._task_open(operation_id, run.task_id) or not reasons:
                return
            notes = _rejection_block(reasons)

    def _apply_closing(
        self,
        operation_id: str,
        run: AgentRun,
        commands: tuple[AgentCommand, ...],
        approval_resolver: Callable[[str], bool] | None,
    ) -> list[str]:
        reasons: list[str] = []
        for command in commands:
            if not isinstance(command, (RequestToolRunCommand, CompleteTaskCommand)):
                continue
            reason = self._apply_command(
                operation_id,
                run,
                command,
                read_only_only=False,
                approval_resolver=approval_resolver,
            )
            if reason is not None:
                reasons.append(reason)
        return reasons

    def _execute_step_prompt(
        self,
        operation_id: str,
        run: AgentRun,
        step: str,
        index: int,
        approval_id: str | None,
        extra_context: str,
        *,
        approval_resolver: Callable[[str], bool] | None = None,
        model_approvals: dict[str, str] | None = None,
        stop_event: threading.Event | None = None,
        rejection_notes: str = "",
    ) -> tuple[AgentCommand, ...]:
        def build(level: int) -> str:
            """The step prompt at a context level; higher levels carry less context."""
            blackboard = Blackboard.from_events(self.operations.events(operation_id))
            excerpt = self._blackboard_excerpt(blackboard, run.id, _CONTEXT_LEVELS.get(level, 2))
            genes = self._genes_excerpt() if level < 1 else ""
            tools = self._tools_excerpt(operation_id, run, discovery_only=level >= 2)
            scope_line = self._scope_notice(operation_id)
            # the already-run digest is memory the per-step guards lack; drop it
            # first when the window is tight (level 2+) since it is advisory
            tried = self._recent_commands_notice(operation_id) if level < 2 else ""
            observations = self._observation_excerpt(
                operation_id, run, step, _CONTEXT_LEVELS.get(level, 2)
            )
            core = self.execution.context.core(operation_id, run.task_id)
            frontier = self.work.graph.frontier(run.task_id, operation_id)
            prompt = (
                f"{_EXECUTOR_INSTRUCTION}{profile_for(run.specialization).executor_focus}\n"
                f"{core.content}\n"
                f"Current work:\n{frontier or '(none)'}\n"
                f"{genes}"
                f"{tools}\n"
                f"{scope_line}"
                f"{tried}"
                f"{rejection_notes}"
                f"Current step: {step}\n"
                f"Blackboard:\n{excerpt or '(empty)'}\n"
                f"Observations:\n{observations or '(empty)'}"
            )
            if extra_context:
                prompt += f"\n\n{extra_context}"
            if level:
                prompt += (
                    "\n\n[context trimmed to fit the window: "
                    f"level {level}, blackboard keeps {_CONTEXT_LEVELS.get(level, 2)} "
                    "entries — re-read the step if detail is missing]"
                )
            return prompt

        commands = self._call_model(
            operation_id,
            run,
            build(0),
            parse_executor_output,
            approval_id,
            approval_resolver=approval_resolver,
            model_approvals=model_approvals,
            stop_event=stop_event,
            rebuild=build,
        )
        _ensure_complete_tool_calls(commands, self._stop_reasons.get(run.id, ""))
        self._append(
            operation_id,
            "agent.step",
            {
                "run_id": run.id,
                "step": index,
                "title": step,
                "commands": [command_summary(command) for command in commands],
            },
        )
        return commands

    def _call_model(
        self,
        operation_id: str,
        run: AgentRun,
        prompt: str,
        parse: Callable[[str], _T],
        approval_id: str | None,
        *,
        approval_resolver: Callable[[str], bool] | None = None,
        model_approvals: dict[str, str] | None = None,
        stop_event: threading.Event | None = None,
        rebuild: Callable[[int], str] | None = None,
        intent_id: str | None = None,
        intent_lease: IntentLease | None = None,
        wall_deadline: float | None = None,
    ) -> _T:
        current = prompt
        level = 0
        overflows = 0
        task_kind = (
            ModelTaskKind.PLANNING
            if parse is parse_master_output
            else ModelTaskKind.MECHANICAL_PROBE
        )
        def record(event_type: str, payload: dict[str, Any]) -> None:
            if intent_id is not None:
                payload["intent_id"] = intent_id
            if intent_lease is not None:
                self._assert_intent_lease(intent_lease)
            self._append(operation_id, event_type, payload)

        for attempt in range(MAX_PARSE_RETRIES + 1):
            try:
                response = self._complete(
                    operation_id,
                    run,
                    current,
                    approval_id,
                    approval_resolver=approval_resolver,
                    model_approvals=model_approvals,
                    stop_event=stop_event,
                    task_kind=task_kind,
                    intent_id=intent_id,
                    intent_lease=intent_lease,
                    wall_deadline=wall_deadline,
                )
            except ContextOverflowError as exc:
                # shrinking beats dying: fewer blackboard entries, no optional blocks,
                # and a marker so the model knows detail was cut rather than absent
                overflows += 1
                record(
                    "agent.context.overflow",
                    {"run_id": run.id, "level": level, "detail": str(exc)[:200]},
                )
                if rebuild is None or overflows > MAX_CONTEXT_RETRIES:
                    record(
                        "agent.context.exhausted",
                        {"run_id": run.id, "attempts": overflows},
                    )
                    raise AgentError(
                        "the prompt does not fit the model context window even after "
                        "trimming; shorten the step or use a model with a larger window"
                    ) from exc
                level = overflows
                current = rebuild(level)
                record(
                    "agent.context.recovered",
                    {"run_id": run.id, "level": level},
                )
                continue
            try:
                if not hasattr(self, "_stop_reasons"):
                    self._stop_reasons = {}
                self._stop_reasons[run.id] = getattr(response, "stop_reason", "") or ""
                if parse is parse_executor_output:
                    return parse(response.text, intent_id=intent_id)
                return parse(response.text)
            except AgentOutputError as exc:
                if attempt == MAX_PARSE_RETRIES:
                    raise
                current = corrective_prompt(prompt, exc)
        raise AgentOutputError("unreachable parser retry state")

    def _intent_time_limits(
        self, intent_id: str, wall_deadline: float | None
    ) -> tuple[float, float | None]:
        intent = self.work.graph.get(intent_id)
        budget = HypothesisBudget.from_payload(intent.payload)
        usage = self.execution.action_scheduler.budget_usage(intent)
        remaining = max(0.0, budget.max_seconds - usage.elapsed_seconds)
        if wall_deadline is not None:
            remaining = min(remaining, max(0.0, wall_deadline - time.monotonic()))
        if remaining <= 0:
            raise AgentError(f"intent {intent_id} hard deadline reached")
        return remaining, budget.idle_seconds

    def _complete(
        self,
        operation_id: str,
        run: AgentRun,
        prompt: str,
        approval_id: str | None,
        *,
        approval_resolver: Callable[[str], bool] | None = None,
        model_approvals: dict[str, str] | None = None,
        stop_event: threading.Event | None = None,
        task_kind: ModelTaskKind = ModelTaskKind.MECHANICAL_PROBE,
        intent_id: str | None = None,
        intent_lease: IntentLease | None = None,
        wall_deadline: float | None = None,
    ) -> Any:
        def cancelled() -> bool:
            if stop_event is not None and stop_event.is_set():
                return True
            if wall_deadline is not None and time.monotonic() >= wall_deadline:
                return True
            return bool(
                intent_lease is not None
                and self.work.graph.get(intent_lease.intent_id).payload.get("cancel_requested")
            )

        timeout_seconds = _seconds_remaining(wall_deadline)
        if intent_lease is not None:
            timeout_seconds, _ = self._intent_time_limits(
                intent_lease.intent_id, wall_deadline
            )
        while True:
            if cancelled():
                raise AgentError("intent cancelled or its hard deadline expired")
            if approval_id is None and model_approvals:
                approval_id = model_approvals.get("id")
            try:
                if intent_lease is not None:
                    self._assert_intent_lease(intent_lease)
                extra_payload = {"agent_run_id": run.id}
                if intent_id is not None:
                    extra_payload["intent_id"] = intent_id
                return self.models.complete(
                    operation_id,
                    run.model_route[0],
                    prompt,
                    fallbacks=tuple(run.model_route[1:]),
                    approval_id=approval_id,
                    extra_payload=extra_payload,
                    task_kind=task_kind,
                    should_stop=cancelled,
                    timeout_seconds=timeout_seconds,
                )
            except ModelError as exc:
                if is_context_overflow(str(exc)):
                    raise ContextOverflowError(str(exc)) from exc
                raise
            except ApprovalRequiredError as exc:
                if approval_resolver is None:
                    raise
                if not approval_resolver(exc.approval_id):
                    if stop_event is not None and stop_event.is_set():
                        raise AgentError("cancelled by the operator") from exc
                    raise
                if intent_lease is not None:
                    self._assert_intent_lease(intent_lease)
                self.kernel.approve(exc.approval_id, decided_by="subagent")
                approval_id = exc.approval_id
                if model_approvals is not None:
                    model_approvals["id"] = approval_id

    def _assert_intent_lease(self, lease: IntentLease) -> None:
        self.work.graph.graph.assert_lease(lease.intent_id, lease)

    def _append_intent_event(
        self,
        worker: _IntentWorker,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        self._assert_intent_lease(worker.lease)
        self._append(
            worker.lease.operation_id,
            event_type,
            {**payload, "intent_id": worker.intent_id},
        )

    @contextmanager
    def _intent_heartbeat(
        self, worker: _IntentWorker, lease_seconds: int
    ) -> Iterator[None]:
        """Renew a claim across one blocking wait and always join the thread."""
        stop = threading.Event()
        errors: list[Exception] = []
        remaining = max(
            0.05, (worker.lease.expires_at - datetime.now(UTC)).total_seconds()
        )
        # The caller may have claimed with a shorter lease than the renewal
        # window. Always schedule the first heartbeat from the actual expiry.
        interval = max(0.05, min(30.0, lease_seconds / 3, remaining / 3))

        def heartbeat() -> None:
            while not stop.wait(interval):
                try:
                    worker.lease = self.work.graph.heartbeat_intent(
                        worker.lease, lease_seconds=lease_seconds
                    )
                except Exception as exc:  # the main thread re-raises after join
                    errors.append(exc)
                    return

        thread = threading.Thread(
            target=heartbeat,
            name=f"intent-heartbeat-{worker.intent_id}",
            daemon=True,
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
        if errors:
            raise errors[0]

    def _is_intent_read_only(self, command: RequestToolRunCommand) -> bool:
        if self._is_read_only(command.tool_id):
            return True
        if command.tool_id != "shell.exec":
            return False
        raw = command.params.get("command")
        return isinstance(raw, str) and _read_only_shell_command(raw)

    def _reject_intent(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        command: AgentCommand,
        reason: str,
    ) -> str:
        try:
            node = self.work.graph.get(worker.intent_id)
            payload = dict(node.payload)
            payload["last_rejection"] = reason[:500]
            self.work.graph.graph.set_payload(
                worker.intent_id, payload, now=datetime.now(UTC).isoformat()
            )
        except Exception:  # noqa: BLE001 - best-effort guidance must not mask rejection
            pass
        self._append_intent_event(
            worker,
            "agent.command.rejected",
            {
                "run_id": run.id,
                "command": command_summary(command),
                "reason": reason,
            },
        )
        return reason

    def _apply_intent_command(
        self,
        worker: _IntentWorker,
        run: AgentRun,
        command: AgentCommand,
        *,
        read_only_only: bool,
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
    ) -> str | None:
        operation_id = run.operation_id
        forbidden = (
            OpenIntentCommand,
            TestIntentCommand,
            CompleteTaskCommand,
            ValidateFindingCommand,
        )
        if isinstance(command, forbidden):
            return self._reject_intent(
                worker,
                run,
                command,
                f"{command.type} is forbidden while executing a claimed intent",
            )
        if isinstance(command, (RecordFactCommand, CloseIntentCommand)) and (
            command.intent_id != worker.intent_id
        ):
            return self._reject_intent(
                worker,
                run,
                command,
                f"{command.type} may target only claimed intent {worker.intent_id}",
            )
        try:
            if isinstance(command, RequestToolProvisionCommand):
                if read_only_only:
                    return self._reject_intent(
                        worker,
                        run,
                        command,
                        "read-only intents cannot provision or install tools",
                    )
                self._command_tool_provision(
                    operation_id, run, command, lease=worker.lease
                )
            elif isinstance(command, RequestToolRunCommand):
                if run.parent_run_id is not None and self._privileged_child_tool(command.tool_id):
                    return self._reject_intent(
                        worker,
                        run,
                        command,
                        "privileged execution belongs to the parent agent",
                    )
                if read_only_only and not self._is_intent_read_only(command):
                    return self._reject_intent(
                        worker,
                        run,
                        command,
                        "plan mode allows read-only tool calls only; "
                        "use a read-only tool or a read-only local shell command",
                    )
                self._command_tool_run(
                    operation_id,
                    run,
                    command,
                    approval_resolver=approval_resolver,
                    intent_id=worker.intent_id,
                    lease=worker.lease,
                    guard_unobserved_repeat=True,
                    wall_deadline=worker.wall_deadline,
                )
            elif isinstance(command, NoteCommand):
                try:
                    self._append_note(operation_id, run, command, lease=worker.lease)
                except ValueError as exc:
                    return self._reject_intent(
                        worker, run, command, f"invalid note key: {exc}"
                    )
            elif isinstance(command, RecordFactCommand):
                self._assert_intent_lease(worker.lease)
                self.work.record_fact(
                    command.intent_id,
                    command.summary,
                    artifact_ids=command.artifact_ids,
                    run_ids=command.run_ids,
                    negative=command.negative,
                    oracle=command.oracle,
                    lease=worker.lease,
                    observation_scope=command.observation_scope,
                )
            elif isinstance(command, CloseIntentCommand):
                self._assert_intent_lease(worker.lease)
                self.work.close_intent(
                    command.intent_id,
                    command.outcome,
                    command.reason,
                    lease=worker.lease,
                )
            elif isinstance(command, ProposeFindingCommand):
                self._command_propose_finding(
                    operation_id, run, command, lease=worker.lease
                )
            elif isinstance(command, ProposeHypothesisCommand):
                try:
                    self._command_propose_hypothesis(
                        operation_id, command, lease=worker.lease
                    )
                except ValueError as exc:
                    return self._reject_intent(worker, run, command, str(exc))
            elif isinstance(command, RecordImpactCommand):
                self._command_record_impact(run, command, lease=worker.lease)
            elif isinstance(command, AskOperatorCommand):
                self._command_ask_operator(
                    operation_id,
                    run,
                    command,
                    stop_event,
                    lease=worker.lease,
                )
            elif isinstance(command, FailCommand):
                raise AgentError(f"agent requested failure: {command.reason}")
            else:
                raise AgentError(f"unsupported intent command type: {command!r}")
        except ApprovalRequiredError as exc:
            return self._reject_intent(
                worker, run, command, f"approval-required:{exc.approval_id}"
            )
        except GraphConflictError:
            # Fencing failures are worker-fatal and must escape the model's
            # correctable GraphError/ToolExecutionError feedback paths.
            raise
        except CircuitBreakerOpenError as exc:
            raise AgentError(f"process circuit open: {exc}") from exc
        except ActionBudgetExceeded as exc:
            reason = failure_feedback(exc, self.redactor)
            self._append_intent_event(
                worker,
                "agent.hypothesis.budget-exhausted",
                {
                    "run_id": run.id,
                    "reason": "replan-or-block",
                    "failure_class": FailureClass.BUDGET.value,
                },
            )
            return self._reject_intent(worker, run, command, reason)
        except (ToolNotFoundError, ToolExecutionError) as exc:
            return self._reject_intent(
                worker, run, command, failure_feedback(exc, self.redactor)
            )
        except (KernelError, ArtifactError, GraphError) as exc:
            return self._reject_intent(worker, run, command, str(exc))
        except ImpactError as exc:
            return self._reject_intent(worker, run, command, str(exc))
        return None

    def _validate_intent_finding_artifacts(
        self, operation_id: str, intent_id: str, artifact_ids: tuple[str, ...]
    ) -> None:
        for artifact_id in artifact_ids:
            artifact = self.kernel.kernel.get_artifact(artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                raise KernelError(f"unknown artifact {artifact_id} in this operation")
            if not artifact.source_run_id:
                raise KernelError(
                    f"engine finding artifact {artifact_id} has no terminal ToolRun provenance"
                )
            source = self.execution.runs.get_run(artifact.source_run_id)
            intent = self.work.graph.get(intent_id)
            if (
                source is None
                or source.operation_id != operation_id
                or source.task_id != intent.task_id
                or source.intent_id != intent_id
                or not run_is_proof(source, operation_id)
            ):
                raise KernelError(
                    f"engine finding artifact {artifact_id} does not belong to a "
                    "terminal ToolRun of the claimed intent"
                )

    def _apply_command(
        self,
        operation_id: str,
        run: AgentRun,
        command: AgentCommand,
        *,
        read_only_only: bool = False,
        approval_resolver: Callable[[str], bool] | None = None,
        stop_event: threading.Event | None = None,
    ) -> str | None:
        """None when the command was applied, the reason when it was rejected."""
        try:
            if isinstance(command, RequestToolProvisionCommand):
                self._command_tool_provision(operation_id, run, command)
            elif isinstance(command, RequestToolRunCommand):
                if run.parent_run_id is not None and self._privileged_child_tool(command.tool_id):
                    reason = "privileged execution belongs to the parent agent"
                    self._reject(operation_id, run, command, reason)
                    return reason
                if read_only_only and not self._is_read_only(command.tool_id):
                    reason = "plan mode allows read-only tool calls only"
                    self._reject(operation_id, run, command, reason)
                    return reason
                self._command_tool_run(
                    operation_id, run, command, approval_resolver=approval_resolver
                )
            elif isinstance(command, NoteCommand):
                try:
                    self._append_note(operation_id, run, command)
                except ValueError as exc:
                    reason = f"invalid note key: {exc}"
                    self._reject(operation_id, run, command, reason)
                    return reason
            elif isinstance(command, OpenIntentCommand):
                self.work.open_intent(
                    operation_id,
                    run.task_id,
                    command.title,
                    parent_fact_id=command.parent_fact_id,
                    next_test=command.next_test,
                    stop_condition=command.stop_condition,
                )
            elif isinstance(command, TestIntentCommand):
                self.work.test_intent(command.intent_id)
            elif isinstance(command, RecordFactCommand):
                self.work.record_fact(
                    command.intent_id,
                    command.summary,
                    artifact_ids=command.artifact_ids,
                    run_ids=command.run_ids,
                    negative=command.negative,
                    oracle=command.oracle,
                    observation_scope=command.observation_scope,
                )
            elif isinstance(command, CloseIntentCommand):
                self.work.close_intent(command.intent_id, command.outcome, command.reason)
            elif isinstance(command, ValidateFindingCommand):
                self.work.validate_finding(
                    command.finding_id,
                    proof=command.proof,
                    actor="agent",
                )
            elif isinstance(command, ProposeFindingCommand):
                self._command_propose_finding(operation_id, run, command)
            elif isinstance(command, ProposeHypothesisCommand):
                try:
                    self._command_propose_hypothesis(operation_id, command)
                except ValueError as exc:
                    self._reject(operation_id, run, command, str(exc))
                    return str(exc)
            elif isinstance(command, RecordImpactCommand):
                self._command_record_impact(run, command)
            elif isinstance(command, AskOperatorCommand):
                self._command_ask_operator(operation_id, run, command, stop_event)
            elif isinstance(command, CompleteTaskCommand):
                # re-affirming completion is not a mistake worth a refusal
                if self._task_done(operation_id, run.task_id):
                    return None
                self.kernel.complete_task(operation_id, run.task_id, no_finding=command.no_finding)
                self._note_missing_finding(operation_id, run)
            elif isinstance(command, FailCommand):
                raise AgentError(f"agent requested failure: {command.reason}")
            else:
                raise AgentError(f"unsupported command type: {command!r}")
        except ApprovalRequiredError as exc:
            reason = f"approval-required:{exc.approval_id}"
            self._reject(operation_id, run, command, reason)
            return reason
        except CircuitBreakerOpenError as exc:
            # A dead process host ends the run; model feedback cannot repair it.
            raise AgentError(f"process circuit open: {exc}") from exc
        except ActionBudgetExceeded as exc:
            reason = failure_feedback(exc, self.redactor)
            active = self._active_intent(operation_id, run.task_id)
            self._append(
                operation_id,
                "agent.hypothesis.budget-exhausted",
                {
                    "run_id": run.id,
                    "intent_id": active.id if active is not None else None,
                    "reason": "replan-or-block",
                    "failure_class": FailureClass.BUDGET.value,
                },
            )
            self._reject(operation_id, run, command, reason)
            return reason
        except (ToolNotFoundError, ToolExecutionError) as exc:
            reason = failure_feedback(exc, self.redactor)
            self._reject(operation_id, run, command, reason)
            return reason
        except (KernelError, ArtifactError, GraphError) as exc:
            self._reject(operation_id, run, command, str(exc))
            return str(exc)
        except ImpactError as exc:
            self._reject(operation_id, run, command, str(exc))
            return str(exc)
        return None

    def _privileged_child_tool(self, tool_id: str) -> bool:
        """Children receive results, not authority over privileged remote sessions."""
        definition = self.execution.registry.get(tool_id).definition
        return bool({"admin", "sessions", "c2"} & set(definition.capabilities))

    def _note_missing_finding(self, operation_id: str, run: AgentRun) -> None:
        """A closed task with no finding is the quiet way to end up empty-handed."""
        findings = self.kernel.kernel.list_findings(operation_id)
        if any(run.task_id in (item.summary or "") for item in findings):
            return
        self._append_event(
            make_note_event(
                operation_id,
                run.id,
                f"run.{run.id}.closed-without-finding",
                f"task {run.task_id} closed with no finding — if the result is "
                "reportable, propose_finding with the artifact id",
                self.redactor,
            )
        )

    def _command_ask_operator(
        self,
        operation_id: str,
        run: AgentRun,
        command: AskOperatorCommand,
        stop_event: threading.Event | None,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        """Ask the operator; the answer reaches the next step as a note."""
        if self.questions is None:
            raise AgentError("operator questions are not wired into this harness")
        try:
            if lease is not None:
                self._assert_intent_lease(lease)
            outcome = self.questions.ask(
                operation_id,
                run.id,
                command,
                notify=self.question_notice,
                stop_event=stop_event,
            )
        except OperatorQuestionError as exc:
            raise AgentError(str(exc)) from exc
        key = "operator-question" if outcome.pending else "operator-answer"
        note = NoteCommand(
            type="note", key=f"{key}.{outcome.call_id}", value=outcome.text
        )
        if lease is None:
            self._append_note(operation_id, run, note)
        else:
            self._append_note(operation_id, run, note, lease=lease)

    def _command_record_impact(
        self,
        run: AgentRun,
        command: RecordImpactCommand,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        """The model proposes impact; only a verifier can confirm it."""
        if self.impact is None:
            raise AgentError("impact escalation is not wired into this harness")
        if lease is not None:
            self._assert_intent_lease(lease)
        self.work.record_impact(
            command.finding_id,
            command.level,
            evidence=tuple(command.evidence),
            refs=tuple(command.refs),
            rollback=command.rollback,
            outcome=command.outcome,
            actor="agent-proposal",
        )
        payload = {
            "run_id": run.id,
            "finding_id": command.finding_id,
            "level": command.level,
            "outcome": "proposed",
            "requested_outcome": command.outcome,
            "proof_status": "proposed",
        }
        if lease is not None:
            self._assert_intent_lease(lease)
            payload["intent_id"] = lease.intent_id
        self._append(run.operation_id, "agent.command.impact", payload)

    def _is_read_only(self, tool_id: str) -> bool:
        try:
            return self.execution.registry.get(tool_id).definition.read_only
        except ToolNotFoundError:
            return False

    def _command_tool_run(
        self,
        operation_id: str,
        run: AgentRun,
        command: RequestToolRunCommand,
        *,
        approval_resolver: Callable[[str], bool] | None = None,
        intent_id: str | None = None,
        lease: IntentLease | None = None,
        guard_unobserved_repeat: bool = False,
        wall_deadline: float | None = None,
    ) -> None:
        self.execution.registry.get(command.tool_id)
        active = (
            None if intent_id is not None else self._active_intent(operation_id, run.task_id)
        )
        attributed_intent = intent_id or (active.id if active is not None else None)
        if guard_unobserved_repeat:
            normalized = self.execution.normalized_parameters(
                command.tool_id, command.params
            )
            previous = self.execution.unobserved_parameter_repeat(
                operation_id, command.tool_id, normalized
            )
            if previous is not None:
                raise ToolStateError(
                    f"{command.tool_id} previous run {previous.id} is "
                    f"{previous.status.value}; reconcile the target before repeating "
                    "identical parameters"
                )
        timeout_seconds = _seconds_remaining(wall_deadline)
        stall_seconds = None
        if lease is not None:
            timeout_seconds, stall_seconds = self._intent_time_limits(
                lease.intent_id, wall_deadline
            )
            if self.work.graph.get(lease.intent_id).payload.get("cancel_requested"):
                raise AgentError(f"intent {lease.intent_id} cancelled by time governor")
        try:
            if lease is not None:
                self._assert_intent_lease(lease)
            result = self.execution.run_tool(
                operation_id,
                command.tool_id,
                command.params,
                task_id=run.task_id,
                intent_id=attributed_intent,
                approval_resolver=approval_resolver,
                timeout_seconds=timeout_seconds,
                stall_seconds=stall_seconds,
            )
        except MissingBinaryError as exc:
            # the one deterministic reason to install: a typed miss of *this*
            # call. A scope refusal, a bad parameter or a timeout land elsewhere.
            self._missing_binary.add((run.id, command.tool_id))
            raise exc
        if not result.observation_ids:
            raise AgentError("tool result has no persisted observation")

    def _command_tool_provision(
        self,
        operation_id: str,
        run: AgentRun,
        command: RequestToolProvisionCommand,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        """Install from the catalogue, then let the model retry the run once.

        Only a missing binary is a reason to install: a scope refusal, a bad
        parameter or a timeout means the tool is already here. The gate is the
        run's own typed `MissingBinaryError`; even then a binary that is present
        now (installed meanwhile) is not installed again.
        """
        if self.provisioner is None:
            raise ToolExecutionError("provisioning is not configured in this runner")
        if lease is not None:
            # Detection may invoke local binaries too; fencing precedes every
            # provision-side effect, not only the final catalogue mutation.
            self._assert_intent_lease(lease)
        adapter = self.execution.registry.get(command.tool_id)
        if (run.id, command.tool_id) not in self._missing_binary:
            raise ToolExecutionError(
                f"provision {command.tool_id} is only for a missing binary: run the "
                "tool once and read the refusal — a scope miss, a bad parameter or a "
                "timeout does not need an install"
            )
        if self._tool_present(adapter):
            raise ToolExecutionError(
                f"{command.tool_id} is already installed on this machine; "
                "retry the tool run instead of installing"
            )
        key = (run.id, command.tool_id)
        if key in self._provisioned:
            raise ToolExecutionError(
                f"{command.tool_id} was already provisioned in this run; "
                "retry the tool run instead of provisioning again"
            )
        self._provisioned.add(key)
        profile = self.provisioner.detector.detect(refresh=True)
        if lease is not None:
            self._assert_intent_lease(lease)
        result = self.provisioner.run(operation_id, command.tool_id, profile)
        if result.status.value != "ready":
            raise ToolExecutionError(
                f"provision {command.tool_id} failed: {result.error or result.status.value}"
            )
        version = self.provisioner.state(command.tool_id).installed_version
        note = NoteCommand(
            type="note",
            key=f"provisioned.{command.tool_id}",
            value=(version or "ready")[:200],
        )
        if lease is None:
            self._append_note(operation_id, run, note)
        else:
            self._append_note(operation_id, run, note, lease=lease)

    @staticmethod
    def _tool_present(adapter: Any) -> bool:
        """A native adapter answers for its own binary; others cannot tell."""
        probe = getattr(adapter, "resolved_available", None)
        return bool(probe()) if callable(probe) else False

    def _command_propose_finding(
        self,
        operation_id: str,
        run: AgentRun,
        command: ProposeFindingCommand,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        if lease is not None:
            self._validate_intent_finding_artifacts(
                operation_id, lease.intent_id, command.artifact_ids
            )
            self._assert_intent_lease(lease)
        finding = self.work.propose_finding(
            operation_id,
            title=command.title,
            severity=FindingSeverity(command.severity),
            summary=command.summary,
            artifact_ids=command.artifact_ids,
            actor=command.actor,
            proposed_by="agent-proposal",
            asset=command.asset,
            parameter=command.parameter,
            root_cause=command.root_cause,
        )
        payload = {
            "run_id": run.id,
            "step": "finding-proposed",
            "finding_id": finding.id,
            "title": command.title,
        }
        if lease is not None:
            self._assert_intent_lease(lease)
            payload["intent_id"] = lease.intent_id
        self._append(operation_id, "agent.step", payload)

    def _command_propose_hypothesis(
        self,
        operation_id: str,
        command: ProposeHypothesisCommand,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        """A hypothesis lands on the hunt board; a bad category is a rejection."""
        if self.ctf is None:
            raise ValueError("hypotheses are unavailable in this host")
        category = None
        if command.category:
            try:
                category = ChallengeCategory(command.category)
            except ValueError:
                allowed = ", ".join(item.value for item in ChallengeCategory)
                raise ValueError(
                    f"unknown hypothesis category {command.category!r}; allowed: {allowed}"
                ) from None
        if lease is not None:
            self._assert_intent_lease(lease)
        self.ctf.propose_hypothesis(
            operation_id, command.title, category=category, notes=command.notes
        )

    def _append_note(
        self,
        operation_id: str,
        run: AgentRun,
        command: NoteCommand,
        *,
        lease: IntentLease | None = None,
    ) -> None:
        key = command.key
        if not key.startswith("shared.") and not key.startswith(f"run.{run.id}."):
            key = f"run.{run.id}.{key}"
        event = make_note_event(operation_id, run.id, key, command.value, self.redactor)
        if lease is not None:
            self._assert_intent_lease(lease)
            event = event.model_copy(
                update={"payload": {**event.payload, "intent_id": lease.intent_id}}
            )
        self._append_event(event)

    def _reject(self, operation_id: str, run: AgentRun, command: AgentCommand, reason: str) -> None:
        self._append(
            operation_id,
            "agent.command.rejected",
            {
                "run_id": run.id,
                "command": command_summary(command),
                "reason": reason,
            },
        )

    def _finish_failed(self, run: AgentRun, status: AgentRunStatus, reason: str) -> None:
        self._record_graph_outcome(run)
        if run.status is AgentRunStatus.RUNNING:
            run.finish(status)
            self.runs.finish(run)
        self._append(
            run.operation_id,
            "agent.run.finish",
            {"run_id": run.id, "status": status.value, "reason": reason},
        )

    def _scope_notice(self, operation_id: str) -> str:
        """Spell out the allowed targets: guessing hosts costs a whole round.

        A refused literal is the single cheapest way to burn a step — the model
        reaches for 127.0.0.1, a container name or the jump host, and every miss
        is a rejection.
        """
        scope = self.operations.get(operation_id).scope
        allowed = ", ".join(scope.includes) or "(none)"
        line = f"[in-scope targets: {allowed} — every host literal must be one of these.\n"
        if scope.excludes:
            line += f"excluded: {', '.join(scope.excludes)}.\n"
        return line + "]\n"

    def _recent_commands_notice(self, operation_id: str) -> str:
        """Bounded citations for all executed tools and rejected requests."""
        try:
            runs = self.execution.list_runs(operation_id)
            events = self.operations.events(operation_id)
        except Exception:  # noqa: BLE001 — a nudge must never break a step
            return ""
        outcome = {
            "completed": "ok",
            "failed": "fail",
            "timeout": "timeout",
            "unknown": "unknown",
            "cancelled": "cancelled",
        }
        seen: dict[str, tuple[str, int]] = {}
        for run in runs[-80:]:
            label = outcome.get(run.status.value)
            if label is None:
                continue
            command = run.parameters.get("command")
            if run.tool_id == "shell.exec" and isinstance(command, str):
                signature = command_signature(command)
            else:
                encoded = json.dumps(
                    run.parameters, ensure_ascii=False, sort_keys=True, default=str
                )
                safe = self.redactor.redact(encoded).text[:180]
                signature = f"{run.tool_id} {safe}"
            _, count = seen.get(signature, ("", 0))
            seen[signature] = (label, count + 1)
        recent = list(seen.items())[-12:]
        lines = [
            f"- {status}{f' x{count}' if count > 1 else ''}: {signature}"
            for signature, (status, count) in recent
        ]
        rejected = [event for event in events if event.event_type == "agent.command.rejected"][-8:]
        for event in rejected:
            command = event.payload.get("command")
            command_id = (
                str(command.get("tool_id") or command.get("type") or "unknown")
                if isinstance(command, dict)
                else "unknown"
            )
            citation = f"event:{event.id}" if event.id is not None else "event:unpersisted"
            reason = redact_failure_detail(
                str(event.payload.get("reason") or "rejected"), self.redactor
            )[:140]
            lines.append(f"- rejected {command_id} ({citation}): {reason}")
        if not lines:
            return ""
        return (
            "[already run this operation — do NOT repeat these; read their saved "
            "output or change approach instead of re-issuing a variant:\n"
            + "\n".join(lines)
            + "\nA line marked timeout, unknown or fail more than once is a dead end; "
            "rejected citations were not executed. Stop or change approach.]\n"
        )

    def _genes_excerpt(self) -> str:
        """Active genes are the evolved part of the prompt, above the tools.

        Only `active` genes get here: `shadow` ones exist but prove nothing yet.
        """
        if self.genes is None:
            return ""
        blocks = [
            f"- [{gene.slot}] {gene.body}" for gene in self.genes.list_genes(GeneStatus.ACTIVE)
        ]
        if not blocks:
            return ""
        return "[evolved hints]\n" + "\n".join(blocks) + "\n\n"

    def _tools_excerpt(
        self, operation_id: str, run: AgentRun, *, discovery_only: bool = False
    ) -> str:
        phase = {
            "recon": "recon",
            "testing": "exploit",
            "analysis": "exploit",
            "strategist": "reporting",
            "researcher": "recon",
        }.get(run.specialization.value, "recon")
        authenticated = any(
            event.event_type == "capability.achieved"
            and event.payload.get("kind") == "authenticated_session"
            for event in self.operations.events(operation_id)
        )
        _result, definitions = self.execution.tool_retrieval.execution(
            RetrievalQuery(
                operation_id=operation_id,
                phase=phase,
                specialization=run.specialization.value,
                authenticated=authenticated,
                offline=self.operations.get(operation_id).offline,
            ),
            discovery_only=discovery_only,
        )
        lines = [
            "Available tools — reachable only through the request_tool_run "
            "command, with the id in tool_id and these parameters as its only keys "
            "(required ones must be present):",
        ]
        for definition in definitions:
            description = definition.description.split(".")[0][:80]
            lines.append(
                f"- {definition.id} (risk {definition.risk_class.value}): {description}"
                f"{_parameter_hint(definition.parameters)}"
            )
        if not discovery_only:
            lines.append(
                "Discovery fallback: catalog.list(capability) finds other registered "
                "tools; catalog.schema(tool_id) returns their full schema."
            )
        return "\n".join(lines)

    def _observation_excerpt(
        self,
        operation_id: str,
        run: AgentRun,
        text: str,
        limit: int,
        *,
        intent_id: str | None = None,
    ) -> str:
        scope = self.operations.get(operation_id).scope
        active = (
            None
            if intent_id is not None
            else self.execution.action_scheduler.active_intent(operation_id, run.task_id)
        )
        return self.execution.context.retrieve(
            ObservationQuery(
                operation_id=operation_id,
                task_id=run.task_id,
                asset_refs=scope.includes,
                text=text,
                limit=limit,
            ),
            intent_id=intent_id or (active.id if active is not None else None),
        ).render()

    def _blackboard_excerpt(
        self, blackboard: Blackboard, run_id: str, limit: int = _MAX_BLACKBOARD_ITEMS
    ) -> str:
        visible = blackboard.visible_for(run_id)
        lines = [f"{key}={value}" for key, value in list(visible.items())[:limit]]
        return "\n".join(lines)

    def _append(self, operation_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self._append_event(
            OperationEvent(operation_id=operation_id, event_type=event_type, payload=payload)
        )

    def _append_event(self, event: OperationEvent) -> None:
        self.operations.repository.append_event(event)


_READ_ONLY_SHELL_COMMANDS = frozenset(
    {
        "set",
        "export",
        "cd",
        "pwd",
        "echo",
        "printf",
        "true",
        "test",
        "[",
        "cat",
        "head",
        "tail",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "awk",
        "sed",
        "cut",
        "sort",
        "uniq",
        "tr",
        "wc",
        "ls",
        "stat",
        "file",
        "find",
        "readlink",
        "realpath",
        "dirname",
        "basename",
        "sha256sum",
        "sha1sum",
        "md5sum",
        "xxd",
        "hexdump",
        "od",
        "strings",
        "readelf",
        "objdump",
        "nm",
        "rabin2",
        "radare2",
        "r2",
        "rizin",
        "jq",
        "base64",
        "base32",
        "gzip",
        "tar",
        "unzip",
        "openssl",
        "curl",
        "wget",
        "uname",
        "id",
        "which",
        "python",
        "python3",
        "timeout",
        "env",
        "mkdir",
        "mktemp",
        "xvfb-run",
        "qemu-x86_64",
        "qemu-x86_64-static",
        "gdb",
        "strace",
        "ssh",
        "nc",
        "nmap",
    }
)


def _read_only_shell_command(command: str) -> bool:
    """Conservative allowlist for local read-only analysis commands."""
    text = command.strip()
    if not text:
        return False
    # Heredoc/script bodies are hard to segment safely; allow python analysis
    # helpers as read-only, matching the local ELF/HTTP research workflow.
    if text.startswith(("python3 ", "python ")):
        return True
    if re.search(r"(?<![0-9&>])>(?!&)", text):
        return False
    for segment in re.split(r"\s*(?:&&|\|\||[;|\n])\s*", text):
        tokens = segment.strip().split()
        while tokens and "=" in tokens[0] and not tokens[0].startswith("-"):
            tokens = tokens[1:]
        if not tokens:
            continue
        name = tokens[0].rsplit("/", 1)[-1]
        if name not in _READ_ONLY_SHELL_COMMANDS:
            return False
        if name == "sed" and any(
            token == "-i" or token.startswith("-i") for token in tokens[1:]
        ):
            return False
        if name in {"curl", "wget"}:
            if any(
                token in {"-o", "-O", "--output", "--output-document"}
                for token in tokens[1:]
            ):
                return False
    return True
