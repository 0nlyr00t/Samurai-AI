import asyncio
import copy
import json
import os
import pathlib
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar, cast, overload

from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult, ScreenStackError
from textual.binding import Binding, BindingsMap
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import (
    ContentSwitcher,
    Input,
    OptionList,
    Static,
    Tab,
    Tabs,
)
from textual.widgets.option_list import Option
from textual.worker import NoActiveWorker, get_current_worker

from samurai_ai import __version__
from samurai_ai.agents.context import COMPACTED_MARK, build_branch_note, is_operator_turn
from samurai_ai.agents.orchestrator import AgentOrchestrator
from samurai_ai.agents.provider import Message, pair_safe_start
from samurai_ai.config import genes_path, serve_socket_path
from samurai_ai.domain.access import AccessError, Role
from samurai_ai.domain.agents import AgentRun, AgentRunStatus
from samurai_ai.domain.constraints import ConstraintKind
from samurai_ai.domain.evidence import EvidenceRef, EvidenceRole
from samurai_ai.domain.execution import SecretRedactor, ToolDefinition, ToolRun
from samurai_ai.domain.experiments import (
    ExperimentError,
    ExperimentState,
    MetricDirection,
)
from samurai_ai.domain.exploration import ExplorationMode
from samurai_ai.domain.goal import BlockReason, Goal, GoalError
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import (
    ApprovalStatus,
    Artifact,
    ArtifactKind,
    FindingStatus,
    GateStatus,
    KernelError,
    RiskClass,
    TaskStatus,
)
from samurai_ai.domain.learned_skills import LearnedSkillMode
from samurai_ai.domain.lessons import LessonMode
from samurai_ai.domain.models import ModelError, ModelNotFoundError, parse_model_id
from samurai_ai.domain.operations import (
    Operation,
    OperationEvent,
    OperationMode,
)
from samurai_ai.domain.permission import (
    PermissionMode,
    PermissionRuleError,
    next_mode,
    parse_mode,
)
from samurai_ai.domain.retest import RetestVerdict
from samurai_ai.domain.reviewer import ReviewerConfig
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.domain.stream_rules import RuleMode, RuleScope, StreamRule, StreamRuleError
from samurai_ai.domain.teamwork import NoteTarget, OperationLevel, TeamworkError
from samurai_ai.domain.traffic import TrafficRole
from samurai_ai.i18n import Translator
from samurai_ai.services.access import AccessService
from samurai_ai.services.chat import ChatHistoryService
from samurai_ai.services.constraints import ConstraintService
from samurai_ai.services.ctf import CtfService
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.experiments import ExperimentService
from samurai_ai.services.genes import GeneService, GeneStore
from samurai_ai.services.goals import GoalService
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.killchain import KillchainService, PhaseOverrideError  # noqa: I001
from samurai_ai.services.learned_skills import LearnedSkillService
from samurai_ai.services.lessons import LessonService
from samurai_ai.services.loot import LootExportService, default_loot_root
from samurai_ai.services.memory import CampaignMemoryService
from samurai_ai.services.model_routing import ModelRoutingService
from samurai_ai.services.models import ModelService
from samurai_ai.services.operations import OperationNotFoundError, OperationService
from samurai_ai.services.planning import PlanningService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.recovery import RecoveryService
from samurai_ai.services.redteam import RedTeamService
from samurai_ai.services.reports import ReportService
from samurai_ai.services.retests import RetestService
from samurai_ai.services.reviewer import ReviewerService
from samurai_ai.services.settings import InvalidLocaleError, SettingsService
from samurai_ai.services.skills import SkillService
from samurai_ai.services.stream_rules import StreamRuleService
from samurai_ai.services.teamwork import TeamworkService
from samurai_ai.services.tool_keys import CATALOGUE
from samurai_ai.services.traffic import TrafficService
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.access import AccessRepository
from samurai_ai.storage.agents import AgentRunRepository
from samurai_ai.storage.chat import ChatHistoryRepository
from samurai_ai.storage.constraints import ConstraintRepository
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.learned_skills import LearnedSkillRepository
from samurai_ai.storage.lessons import LessonRepository
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.planning_progress import PlanningProgressRepository
from samurai_ai.storage.retests import RetestRepository
from samurai_ai.storage.swarm import SwarmRunRepository
from samurai_ai.storage.teamwork import TeamworkRepository
from samurai_ai.storage.traffic import TrafficRepository
from samurai_ai.tui import keys, preferences
from samurai_ai.tui.boards import BoardController
from samurai_ai.tui.chat import ChatController, SteerItem
from samurai_ai.tui.clipboard import ClipboardResult, copy_native
from samurai_ai.tui.code_blocks import code_blocks
from samurai_ai.tui.commands import CommandSpec, command_path, find_command
from samurai_ai.tui.engine_status import engine_bar_text, engine_status_lines
from samurai_ai.tui.glyphs import glyph, spinner
from samurai_ai.tui.graph_board import GraphBoardController
from samurai_ai.tui.hints import GENERIC_MODAL_HINTS, context_for, render_hints
from samurai_ai.tui.home import composer_metadata, startup_home
from samurai_ai.tui.hunt import REFRESH_SECONDS as HUNT_REFRESH_SECONDS
from samurai_ai.tui.hunt import HuntController
from samurai_ai.tui.journal import (  # noqa: F401
    BlockJournal,
    InspectSummaryBlock,
    ToolBlock,
    UserBlock,
    entity_span,
)
from samurai_ai.tui.keymap import KeyMapController
from samurai_ai.tui.killchain import EvidenceSummary, LootEntry, PhaseState, task_phase
from samurai_ai.tui.next_action import NextAction, choose_next_action
from samurai_ai.tui.palette import CommandProvider
from samurai_ai.tui.perf import TuiPerfMetrics
from samurai_ai.tui.presentation import format_tokens, status_mark
from samurai_ai.tui.progress import Stagnation, TerminalReason
from samurai_ai.tui.runtime import RUNTIME_STATE_NAMES, OperationRuntime
from samurai_ai.tui.screens import (
    MODEL_BACK,
    REASONING_LEVELS,
    AccessPromptScreen,
    ArgumentScreen,
    ConnectScreen,
    CustomEndpointScreen,
    DeleteOperationScreen,
    HelpScreen,
    InspectorScreen,
    LanguagePromptScreen,
    ModelPickerScreen,
    NewOperationScreen,
    OperationsScreen,
    PickerScreen,
    ProjectPickerScreen,
    Section,
    SettingsScreen,
    TabMenuScreen,
    TrustDirectoryScreen,
)
from samurai_ai.tui.screens.attach import AttachScreen
from samurai_ai.tui.screens.discovery import discovery_error_text
from samurai_ai.tui.screens.scope_menu import ScopeMenuScreen
from samurai_ai.tui.screens.sessions import SessionDetailScreen, SessionsScreen
from samurai_ai.tui.sessions import SessionController
from samurai_ai.tui.status import StatusSegment, render_status
from samurai_ai.tui.theme import (
    BUILTIN,
    DEFAULT_THEME,
    TOKENS,
    build_theme,
    builtin_theme,
    load_theme_files,
    themes_directory,
)
from samurai_ai.tui.themes import ThemeController
from samurai_ai.tui.widgets import (
    ActivityBar,
    EvidenceRail,
    HistoryInput,
    NextActionButton,
    OperationOverflow,
    OperationTab,
    PlusButton,
    ScopeList,
    SideBlock,
    ViewTabs,
)

_QueryType = TypeVar("_QueryType", bound=Widget)
_ChromeT = TypeVar("_ChromeT")

_PERMISSION_MODE_KEY = "tui.permission_mode"

_TOKEN_REFERENCE = re.compile(r"\$([a-z-]+)")
_BARE_TOKEN = re.compile(
    r"(?<![\w-])(?:" + "|".join(sorted(TOKENS, key=len, reverse=True)) + r")(?![\w-])"
)
_YOLO_LEGACY_KEY = "tui.yolo"


#: Reachable without a role: otherwise nobody could ever sign in.
_OPEN_COMMANDS = frozenset({"/login", "/whoami"})


#: image suffixes delegated to the vision path instead of pasted as bytes
_ATTACH_IMAGES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
#: how much of a mentioned file rides into the prompt
_ATTACH_EXCERPT = 8_000
#: bytes inspected to decide text or binary
_ATTACH_PROBE = 4_096


@dataclass
class _OperationTabCache:
    """Compact per-tab summary source; populated once and on dirty revisions."""

    name: str
    cwd: str | None = None
    agent_busy: bool | None = None


class SamuraiApp(
    HuntController,
    ChatController,
    SessionController,
    BoardController,
    GraphBoardController,
    ThemeController,
    KeyMapController,
    App[None],
):
    COMMANDS = {CommandProvider}
    AUTO_FOCUS = "#command-input"

    CSS = """
    Screen {
        layout: vertical;
        background: $surface;
        color: $text;
    }
    .screen--selection {
        background: $selection;
        color: $selection-text;
    }
    #topbar {
        height: 2;
        background: $panel;
    }
    #view-tabs {
        width: 1fr;
        /* Direct views; the Tabs widget scrolls horizontally on narrow screens. */
        max-width: 100%;
        height: 2;
        background: $panel;
    }
    #view-tabs Tab.view-current {
        text-style: bold underline;
    }
    #topbar-space {
        display: none;
    }
    #new-tab {
        width: 5;
        height: 2;
        content-align: center middle;
        background: $panel-alt;
        color: $accent;
        text-style: bold;
    }
    #new-tab:hover {
        background: $panel-alt;
    }
    #brand {
        width: auto;
        height: 2;
        padding: 0 1;
        text-align: right;
    }
    #body {
        height: 1fr;
    }
    #main {
        width: 1fr;
        height: 100%;
    }
    #activity-bar {
        height: 1;
        padding: 0 1;
        background: $panel-alt;
        color: $text-dim;
    }
    #activity-bar:focus {
        border-left: solid $accent;
        color: $text;
    }
    #killchain {
        height: 1;
        padding: 0 1;
        background: $panel-alt;
        display: none;
    }
    #killchain:focus {
        background: $selection;
        color: $selection-text;
        text-style: bold;
    }
    #views {
        width: 1fr;
        height: 100%;
    }
    #journal, #view-ops, #view-bounty {
        height: 1fr;
        padding: 0 1;
        border-left: solid $border;
        background: $surface;
    }
    #side {
        width: 30;
        height: 100%;
        border-left: solid $border;
        background: $panel;
        overflow-y: auto;
        scrollbar-size: 1 1;
    }
    #side:focus {
        border-left: solid $accent;
    }
    .density-comfortable #activity-bar,
    .density-comfortable #ops-strip {
        height: 2;
        padding: 1 1 0 1;
    }
    #side-workspace {
        height: 2;
        padding: 0 1;
        background: $panel-alt;
        color: $accent;
    }
    #side-access, #side-creds {
        height: auto;
        padding: 1 1 0 1;
    }
    #side-swarm {
        height: auto;
        padding: 1 1 0 1;
    }
    #ops-strip {
        height: 1;
        padding: 0 1;
        background: $panel;
    }
    #operations-strip {
        height: 1;
    }
    #operation-tabs {
        height: 1;
        width: 1fr;
    }
    #operations-strip OperationTab {
        width: auto;
        padding: 0 1;
    }
    #operations-strip OperationTab.operation-tab-current {
        background: $panel-alt;
        color: $text;
        text-style: bold;
    }
    #operations-strip #new-tab {
        width: 4;
        height: 1;
        padding: 0;
    }
    #operations-strip .operation-overflow {
        width: auto;
        height: 1;
        padding: 0 1;
        color: $accent;
        background: $panel-alt;
    }
    .strip-item {
        width: auto;
        padding: 0 1;
        display: none;
    }
    #welcome {
        padding: 1 2;
        height: 1fr;
        text-align: center;
        content-align: center middle;
        background: $surface;
    }
    #thinking {
        height: 1;
        padding: 0 1;
        background: $surface;
        display: none;
    }
    #command-suggestions {
        height: auto;
        max-height: 9;
        border: solid $border;
        background: $panel;
        display: none;
    }
    #command-input {
        height: 3;
        border-left: solid $accent;
        background: $panel;
    }
    #composer-meta {
        height: 1;
        padding: 0 1;
        border-left: solid $accent;
        background: $panel;
        color: $text-dim;
    }
    #hint-bar {
        height: 1;
        padding: 0 1;
        background: $panel-alt;
        color: $text-dim;
    }
    #queue-bar {
        height: auto;
        max-height: 6;
        padding: 0 1;
        background: $panel-alt;
        display: none;
    }
    #status-bar {
        height: 1;
        padding: 0 1;
        background: $panel;
        color: $text-dim;
    }
    """

    _VIEW_BY_TAB = {
        "tab-chat": "journal",
        "tab-ops": "view-ops",
        "tab-bounty": "view-bounty",
        "tab-scope": "view-scope",
        "tab-loot": "view-loot",
    }
    _TAB_BY_VIEW = {pane: tab for tab, pane in _VIEW_BY_TAB.items()}
    _SPECIALIZED_VIEWS = ("attack", "hypotheses", "swarm", "constraints")
    _SPECIALIZED_TAB = {view: f"tab-specialized-{view}" for view in _SPECIALIZED_VIEWS}
    _SPECIALIZED_PANE = {
        "attack": "attack-view",
        "hypotheses": "view-hunt",
        "swarm": "view-swarm",
        "constraints": "view-constraints",
    }
    #: Journal tag styles, as token names resolved against the active theme.
    _TAG_TOKENS = {
        "error": ("bold", "danger"),
        "deny": ("", "danger"),
        "allow": ("", "success"),
        "status": ("dim", "text-dim"),
        "scope": ("", "accent"),
        "plan": ("", "accent"),
        "task": ("", "accent"),
        "gate": ("", "warning"),
        "approval": ("", "warning"),
        "finding": ("", "accent-alt"),
        "evidence": ("", "text-faint"),
        "artifact": ("", "text-faint"),
        "snapshot": ("", "text-faint"),
        "tools": ("", "accent-alt"),
        "tool": ("", "accent-alt"),
        "run": ("", "accent-alt"),
        "runs": ("", "accent-alt"),
        "agent": ("", "accent-alt"),
        "agents": ("", "accent-alt"),
        "swarm": ("", "accent-alt"),
        "member": ("", "accent-alt"),
        "memory": ("", "accent"),
        "skill": ("", "accent"),
        "skills": ("", "accent"),
        "playbook": ("", "accent"),
        "playbooks": ("", "accent"),
        "secret": ("", "risk-mid"),
        "secrets": ("", "risk-mid"),
        "asset": ("", "risk-low"),
        "assets": ("", "risk-low"),
        "report": ("", "risk-mid"),
        "model": ("", "accent"),
        "access": ("", "warning"),
        "info": ("dim", "text-dim"),
    }

    BINDINGS = [
        Binding("ctrl+c", "quit_requested", "Stop / quit", show=False),
        # copy without the ladder: the gesture people expect from a terminal
        Binding("ctrl+shift+c", "copy_selection", "Copy selection", show=False, priority=True),
        Binding("ctrl+o", "toggle_journal", "Toggle journal", show=False),
        Binding("ctrl+p", "command_palette", "Commands", show=False, priority=True),
        Binding("f1", "show_help", "Keys", show=False),
        Binding("ctrl+i", "inspect_last_run", "Inspect run", show=False, priority=True),
        Binding("ctrl+g", "open_sessions", "Subagent sessions", show=False, priority=True),
        Binding("ctrl+t", "open_task_board", "Plan board", show=False, priority=True),
        Binding("ctrl+d", "attach_session", "Attach to session", show=False, priority=True),
        Binding("ctrl+f", "open_finding_board", "Findings board", show=False, priority=True),
        Binding("ctrl+s", "steer", "Steer the running turn", show=False, priority=True),
        Binding("ctrl+b", "shell_background", "Background the shell job", show=False),
        Binding("ctrl+e", "expand_output", "Expand collapsed output", show=False, priority=True),
        # priority: the focused input would otherwise keep the key
        Binding("shift+tab", "toggle_plan", "Plan mode", show=False, priority=True),
        Binding("ctrl+6", "toggle_side", "Side panels", show=False, priority=True),
        Binding("alt+f", "activity_filter", "Journal filter", show=False, priority=True),
        Binding("alt+d", "density", "Density", show=False, priority=True),
        Binding("alt+m", "motion", "Reduced motion", show=False, priority=True),
        Binding("alt+n", "next_hypotheses", "More hypotheses", show=False, priority=True),
    ]

    _QUIT_CONFIRM_SECONDS = 2.0

    def __init__(
        self,
        service: OperationService,
        kernel: KernelService,
        settings: SettingsService,
        recovery: RecoveryService,
        execution: ToolExecutionService,
        vault: VaultService,
        agents: AgentRunRepository,
        orchestrator: AgentOrchestrator,
        playbooks: PlaybookService,
        reports: ReportService,
        ctf: CtfService,
        redteam: RedTeamService,
        planning: PlanningService,
        swarms: SwarmRunRepository,
        goals: GoalService,
        memory: CampaignMemoryService,
        skills: SkillService,
        models: ModelService,
        operation_id: str | None = None,
        experiments: ExperimentService | None = None,
    ) -> None:
        super().__init__()
        self.perf = TuiPerfMetrics()
        service.repository.database.query_observer = self.perf.record_sql
        self._runtimes: dict[str, OperationRuntime] = {}
        self._active_runtime: OperationRuntime | None = None
        self._runtime_flush_scheduled = False
        self._runtime_defaults: dict[str, Any] = {}
        self._theme_files: list[str] = []
        self._theme_problems = self._register_themes()
        self.service = service
        self.kernel = kernel
        self.settings = settings
        self.recovery = recovery
        self.execution = execution
        self.vault = vault
        self.agents = agents
        self.orchestrator = orchestrator
        self.playbooks = playbooks
        self.reports = reports
        self.ctf = ctf
        self.redteam = redteam
        self.planning = planning
        self.swarms = swarms
        self.goals = goals
        self.memory = memory
        self.skills = skills
        self.models = models
        self.model_routing = ModelRoutingService(settings, service, models)
        self.stream_rules = StreamRuleService(service)
        self.reviewers = ReviewerService(service, models)
        self._reviewer_runtimes = {}
        self.experiments = experiments or ExperimentService(
            service,
            execution,
            vault,
            GeneService(GeneStore(genes_path())),
        )
        self.requested_operation_id = operation_id
        self.operation: Operation | None = None
        self.translator = Translator(settings.get_locale() or "en")
        self._key_problems: list[str] = []
        self.keymap = self._apply_keymap()
        self._key_capture = False
        self._locale_known = settings.get_locale() is not None
        self._last_quit_request = 0.0
        self._history: list[str] = json.loads(settings.get_value("tui.history") or "[]")
        try:
            stored_usage = json.loads(settings.get_value("tui.command_usage") or "{}")
        except ValueError:
            stored_usage = {}
        recent = stored_usage.get("recent", []) if isinstance(stored_usage, dict) else []
        counts = stored_usage.get("counts", {}) if isinstance(stored_usage, dict) else {}
        self._command_recent = [str(name) for name in recent] if isinstance(recent, list) else []
        self._command_frequency = (
            {str(name): int(count) for name, count in counts.items()}
            if isinstance(counts, dict)
            else {}
        )
        self._history_index: int | None = None
        self._history_draft = ""
        self._cwd = Path.cwd().resolve()
        self.loot_export = LootExportService(
            kernel,
            vault,
            ctf,
            default_loot_root(self._cwd),
            service_key=self._is_service_key,
        )
        self._loot_exported_signature = ""
        self._loot_export_error = ""
        self._session_trusted: set[str] = set()
        self._dir_trusted: bool | None = None
        self._stored_trusted_cache: list[str] | None = None
        self._ascii_cache: bool | None = None
        self._permission_mode_cache: PermissionMode | None = None
        self._default_model_loaded = False
        self._default_model_value: str | None = None
        self._default_reasoning_loaded = False
        self._default_reasoning_value: str | None = None
        self._last_ai_text: str | None = None
        self._last_ai_code: str | None = None
        self._copy_code_choices: list[str] = []
        self._last_user_text: str = ""
        self._open_tabs: list[str] = []
        self._tab_states: dict[str, dict[str, Any]] = {}
        self._operation_tabs: dict[str, OperationTab] = {}
        self._operation_tab_cache: dict[str, _OperationTabCache] = {}
        self._chrome_cache: dict[str, dict[str, Any]] = {}
        self._strip_draft_tab: OperationTab | None = None
        self._strip_overflow: OperationOverflow | None = None
        self._strip_widgets_ready = False
        self._strip_visible_order: tuple[str, ...] = ()
        self._strip_overflow_label = ""
        self._rendered_view: tuple[str, str] | None = None
        self._status_mode: PermissionMode = PermissionMode.ASK
        self._status_plan_mode = False
        self._status_autonomy = False
        self._status_context_limit = 0
        self._status_ascii = False
        self._selected_specialized_view = ""
        self._pastes: dict[int, str] = {}
        self._scope_offered: set[str] = set()
        #: (operation id, literal) the operator already skipped once: do not
        #: reopen the same scope question on every identical probe
        self._scope_declined: set[tuple[str, str]] = set()
        #: autonomous scope widenings spent this session (bounded by budget)
        self._scope_auto_spent = 0
        self._unstructured_shells = 0
        self._structure_nudged = False
        self._plan_nudged = False
        self._drift_marks: deque[bool] = deque(maxlen=8)
        self._drift_nudged = False
        self._strategist_spawned_turn = False
        self._turn_facts: list[str] = []
        self._stage_label = ""
        self._stage_since = 0.0
        self._stage_steps = 0
        self._stage_nudged = False
        self._projects: list[str] = []
        self._new_operation_cwd: Path | None = None
        self._proposed_plan: tuple[str, list[dict[str, object]]] | None = None
        self._ctx_tokens: int = 0
        #: None = decide on first fold (a model-written recollection when interactive)
        self._compact_narrative: bool | None = None
        #: the fold's narrative written in the background as the window nears full
        self._prefold_task: asyncio.Task[None] | None = None
        self._prefold_narrative: str | None = None
        self._sent_tokens: int = 0
        self._recv_tokens: int = 0
        self._running_tools: int = 0
        #: last observed prefix-cache hit share, shown next to the gauge
        self._cache_share: float = 0.0
        #: set by the host when the reviewed catalogue is available
        self.provisioner: Any = None
        self._round_approvals: dict[str, bool] = {}
        #: tool ids whose run proved a missing binary: the install gate's evidence
        self._missing_binary_tools: set[str] = set()
        #: tools the operator allowed for the whole session from the prompt
        #: ("Allow for this session"); risky shapes still surface per decide()
        self._session_allowed_tools: set[str] = set()
        self._background_results: list[Any] = []
        #: terminal process-transport fault for the current turn; no model retry
        self._transport_fault: str | None = None
        self._auto_title: str | None = None
        # the cosmetic fast-model tab rename. None means "decide on first use":
        # on in the real interactive app, off under a headless drive (tests,
        # bench, eval) so its extra model call never desyncs a scripted provider
        # or lands in the measured metrics. A headless test may force it on.
        self._auto_title_enabled: bool | None = None
        # quiet exec rendering: successful runs fold into one rolling group
        # block so a burst of commands can't bury the narrative. None = decide on
        # first use: quiet in the real interactive app, off (a block per run, the
        # verbose behaviour) under a headless drive. /quiet and /verbose flip it.
        self._exec_quiet: bool | None = None
        self._exec_group: Any = None
        self._exec_group_rows: list[str] = []
        self._exec_group_ok = 0
        self._exec_group_fail = 0
        self._tab_activations_seen: int = 0
        self._suppress_tab_activations = 0
        #: debounces the one-time platform copy-key hint while a drag is live
        self._copy_hint_timer: Timer | None = None
        self._copy_hint_shown = False
        #: the last text copied on release, so re-releasing the same
        #: selection (a click inside it) does not rewrite the clipboard
        self._auto_copied: str | None = None
        #: the OSC-52-only warning is said once per session, not per copy
        self._osc52_warned = False
        self._clipboard_result: ClipboardResult | None = None
        #: who had focus before a modal opened: closing it returns there, not to
        #: the input — the operator was reading something, and stays there
        self._focus_before_modal: Widget | None = None
        self._killchain_phase: str = ""
        self._phase_override: tuple[str, str] | None = None
        #: the operator forced the side column on; a narrow width then keeps it
        self._side_forced = False
        self._compact_hud = False
        self._rail_compact = False
        self._density = preferences.load_density()
        self._motion_enabled = preferences.load_motion()
        self.set_class(self._density == "comfortable", "density-comfortable")
        self.set_class(self._density == "compact", "density-compact")
        self._live_answer = None
        self._live_projection: Any = None
        self._live_drain_timer: Any = None
        self._live_applied_revision = -1
        self._live_applied_generation = -1
        self._live_generation = 0
        self._live_finalized = False
        self._live_final_stored_text: str | None = None
        self._turn_todo: list[tuple[str, str]] = []
        #: update_todo owns the checklist once called this turn; markdown then yields
        self._todo_from_tool = False
        self._chat_history: list[Message] = []
        self._route_model: str | None = None
        self._provider_health: dict[str, str] = {}
        self._discovered_models: dict[str, frozenset[str]] = {}
        self._provider_health_generation: dict[str, int] = {}
        self._custom_endpoint_screen: CustomEndpointScreen | None = None
        self._handoff_shell_seen = False
        self._handoff_failed = False
        self._guard_matcher = None
        self._guard_tool_reminders = {}
        self._guard_text_reminders = ()
        self._progress = Stagnation()
        self._graph_used = False
        self._last_turn_reason: TerminalReason | None = None
        self.phases = KillchainService(service, kernel)
        self.chat_history = ChatHistoryService(
            ChatHistoryRepository(service.repository.database), SecretRedactor()
        )
        self.graph = GraphService(service, kernel, GraphRepository(service.repository.database))
        self.lessons = LessonService(
            service, kernel, LessonRepository(service.repository.database), settings
        )
        self.learned_skills = LearnedSkillService(
            service,
            kernel,
            ToolRunRepository(service.repository.database),
            LearnedSkillRepository(service.repository.database),
            settings,
            vault,
        )
        self.traffic = TrafficService(
            service, kernel, TrafficRepository(service.repository.database)
        )
        self.retests = RetestService(
            service, kernel, RetestRepository(service.repository.database), self.traffic
        )
        self.team = TeamworkService(
            service,
            AccessRepository(service.repository.database),
            TeamworkRepository(service.repository.database),
        )
        self.access = AccessService(settings, vault, AccessRepository(service.repository.database))
        self.constraints = ConstraintService(
            service, ConstraintRepository(service.repository.database)
        )
        self.observations = ObservationRepository(service.repository.database)
        # Plan mode is session state on purpose: it is never persisted and only
        # the operator can enter it.
        self._plan_mode = False
        # Messages injected into the running turn instead of waiting for it.
        self._steer_queue: list[SteerItem] = []
        self._chat_busy = False
        self._engine_stop_event: Any = None
        self._engine_wake_event: Any = None
        self._domain_revision = 0
        self._engine_swarm_cache: Any = None
        self._engine_progress: Any = None
        self._stop_requested = False
        self._stop_note_sent = False
        self._process_block: list[str] = []
        self._activity_filter = "all"
        self._activity_records: list[tuple[str, str, bool]] = []
        self._activity_statuses: list[str] = []
        self._hypothesis_page = 0
        self._thinking_block: ToolBlock | None = None
        self._shell_running = ""
        self._shell_background = False
        # live status: what the running turn is doing right now
        self._run_tokens = 0
        #: spend per model id: routes differ and so do their tariffs
        self._run_costs: dict[str, float] = {}
        #: models whose tariff is not on file — their share is `n/a`, not zero
        self._run_cost_unknown: set[str] = set()
        self._turn_started: float | None = None
        self._current_tool = ""
        self._expandable: list[tuple[str, int | None, str, str]] = []
        self._thinking_timer: Timer | None = None
        self._thinking_depth: int = 0
        self._thinking_frame: int = 0
        self._engine_spin_frame: int = 0
        self._status_frame: int = 0
        self._current_view = "journal"
        self._input_draft = ""
        self._turn_started_at = None
        self._terminal_code = ""
        self._last_report = None
        self._finalization_cycles = 0
        self._fresh_task_text = None
        self._subagent_wait = None
        self._spawn = None
        self._approval_wait = None
        self._unread_completion = False
        self._unread_error = False
        self._runtime_defaults = {
            name: copy.copy(value)
            for name, value in self.__dict__.items()
            if name in RUNTIME_STATE_NAMES
        }

    MAX_MAIN_TURNS = 4

    def __getattribute__(self, name: str) -> Any:
        if name in RUNTIME_STATE_NAMES:
            try:
                runtime = object.__getattribute__(self, "_active_runtime")
            except AttributeError:
                runtime = None
            if runtime is not None:
                try:
                    return getattr(runtime, name)
                except AttributeError:
                    pass
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in RUNTIME_STATE_NAMES:
            try:
                runtime = object.__getattribute__(self, "_active_runtime")
            except AttributeError:
                runtime = None
            if runtime is not None:
                setattr(runtime, name, value)
                return
        object.__setattr__(self, name, value)

    @overload
    def query_one(self, selector: str) -> Widget: ...

    @overload
    def query_one(self, selector: type[_QueryType]) -> _QueryType: ...

    @overload
    def query_one(self, selector: str, expect_type: type[_QueryType]) -> _QueryType: ...

    def query_one(
        self,
        selector: str | type[_QueryType],
        expect_type: type[_QueryType] | None = None,
    ) -> Widget:
        if selector == "#journal":
            runtime = object.__getattribute__(self, "_active_runtime")
            if runtime is not None and runtime.journal is not None:
                return cast(Widget, runtime.journal)
        if expect_type is not None:
            return cast(Widget, super().query_one(selector, expect_type))
        return cast(Widget, super().query_one(selector))

    def _discard_runtime(self, runtime: OperationRuntime, *, remove_journal: bool = True) -> None:
        runtime.dispose()
        if self.provisioner is not None:
            self.provisioner.unwatch(runtime.execution.registry)
        journal = runtime.journal
        if journal is not None:
            journal.detach()
            if remove_journal:
                journal.remove()
            runtime.journal = None
        self.perf.record_runtime("closed")

    def _bind_runtime_journal(self, runtime: OperationRuntime, journal: BlockJournal) -> None:
        journal.attach()
        runtime.journal = journal
        runtime.view_id = str(journal.id)
        generation = runtime.generation

        def is_visible(
            owner: OperationRuntime = runtime, expected_generation: int = generation
        ) -> bool:
            if owner.disposed or owner.generation != expected_generation:
                return False
            return self._active_runtime is owner or bool(
                getattr(owner, "_perf_pending_visible", False)
            )

        def on_write(
            owner: OperationRuntime = runtime, expected_generation: int = generation
        ) -> None:
            if owner.is_callback_current(owner.operation_id, expected_generation):
                owner.invalidate("journal")

        journal.set_perf(self.perf, is_visible=is_visible)
        journal.on_write = on_write
        journal.set_resync_loader(runtime.persisted_journal_records)

        def follow_changed(
            _enabled: bool,
            owner: OperationRuntime = runtime,
            expected_generation: int = generation,
        ) -> None:
            if not owner.is_callback_current(owner.operation_id, expected_generation):
                return
            self.call_after_refresh(owner._refresh_queue_bar)

        journal.follow_changed = follow_changed

    def _ensure_runtime(
        self,
        operation: Operation | None,
        *,
        cwd: Path | None = None,
        initial: bool = False,
    ) -> OperationRuntime:
        if operation is not None and operation.id in self._runtimes:
            return self._runtimes[operation.id]
        if operation is None and self._active_runtime is not None:
            if self._active_runtime.operation is None:
                return self._active_runtime
        selected_cwd = (cwd or self._cwd).resolve()
        if operation is not None:
            stored = self.settings.get_value(f"tui.operation.cwd.{operation.id}")
            if cwd is None and stored and Path(stored).is_dir():
                selected_cwd = Path(stored).resolve()
        runtime = OperationRuntime(
            self,
            operation,
            selected_cwd,
            initial=self.__dict__ if initial else None,
        )
        # Writes during _ensure_runtime (welcome/restore) belong to the tab
        # that is about to become visible, not to a hidden background tab.
        runtime._perf_pending_visible = True
        self.perf.record_runtime("created")
        if self.provisioner is not None:
            self.provisioner.watch(runtime.execution.registry)
        if initial and not self._runtimes:
            journal = super().query_one("#journal", BlockJournal)
        else:
            journal = BlockJournal(id=runtime.view_id)
            self.query_one("#views", ContentSwitcher).mount(journal)
        self._bind_runtime_journal(runtime, journal)
        if operation is not None:
            self._runtimes[operation.id] = runtime
            self.settings.set_value(f"tui.operation.cwd.{operation.id}", str(selected_cwd))
            cache = self._operation_tab_cache.get(operation.id)
            if cache is None:
                self._operation_tab_cache[operation.id] = _OperationTabCache(
                    name=operation.name or operation.id,
                    cwd=str(selected_cwd),
                )
            else:
                cache.name = operation.name or operation.id
                cache.cwd = str(selected_cwd)
            if runtime._route_model is None:
                runtime._route_model = self.model_routing.active_model(operation.id)
        refresh_progress = getattr(runtime, "_refresh_engine_progress_cache", None)
        if callable(refresh_progress):
            refresh_progress()
        if not initial:
            runtime._write_welcome()
            runtime.reconcile_before_show()
            runtime._restore_chat()
        return runtime

    def _register_runtime(self, runtime: OperationRuntime) -> None:
        if runtime.operation is not None:
            self._runtimes[runtime.operation.id] = runtime
            self.settings.set_value(f"tui.operation.cwd.{runtime.operation.id}", str(runtime._cwd))
            cache = self._operation_tab_cache.get(runtime.operation.id)
            if cache is None:
                self._operation_tab_cache[runtime.operation.id] = _OperationTabCache(
                    name=runtime.operation.name or runtime.operation.id,
                    cwd=str(runtime._cwd),
                )
            else:
                cache.name = runtime.operation.name or runtime.operation.id
                cache.cwd = str(runtime._cwd)

    def _activate_runtime(self, runtime: OperationRuntime) -> None:
        previous = self._active_runtime
        if previous is runtime:
            return
        if previous is not None:
            previous._input_draft = self.query_one("#command-input", Input).value
            self._suspend_presented_prompt(previous)
            if previous.journal is not None:
                previous.journal.suspend()
            pause_live = getattr(previous, "_pause_live_projection", None)
            if callable(pause_live):
                pause_live()
        self._active_runtime = runtime
        runtime._perf_pending_visible = False
        if runtime.journal is not None:
            skip_fn = getattr(runtime, "live_resync_skip_text", None)
            skip = skip_fn() if callable(skip_fn) else None
            if runtime.journal.resume(skip_trailing_text=skip):
                runtime._live_applied_revision = -1
                runtime._live_applied_generation = -1
                runtime._live_finalized = False
        self.loot_export.root = default_loot_root(runtime._cwd)
        if runtime.operation is not None and runtime.operation.id not in self._open_tabs:
            self._open_tabs.append(runtime.operation.id)
        runtime._unread_completion = False
        runtime._unread_error = False
        self.query_one("#command-input", Input).value = runtime._input_draft
        current = str(self.query_one("#views", ContentSwitcher).current or "journal")
        if runtime._current_view != "journal" or current != runtime.view_id:
            self._switch_view(runtime._current_view)
        else:
            self._mark_current_view("journal")
        self._sync_thinking()
        self._refresh_chrome(
            render_view=False,
            warm=not runtime.has_dirty("chrome"),
        )
        resume_live = getattr(runtime, "resume_live_projection", None)
        if callable(resume_live):
            resume_live()
        runtime._replay_activity()
        self._refresh_activity_bar()
        runtime.clear_dirty()
        self._present_pending_prompt(runtime)

    def _schedule_runtime_flush(self) -> None:
        """Coalesce runtime invalidation into one Textual callback."""
        thread_id = getattr(self, "_thread_id", None)
        if thread_id is not None and threading.get_ident() != thread_id:
            try:
                self.call_from_thread(self._schedule_runtime_flush_on_loop)
            except Exception:  # noqa: BLE001 - app may be shutting down
                pass
            return
        self._schedule_runtime_flush_on_loop()

    def _schedule_runtime_flush_on_loop(self) -> None:
        if self._runtime_flush_scheduled:
            return
        self._runtime_flush_scheduled = True
        try:
            scheduled = self.call_after_refresh(self._flush_runtime_invalidations)
        except Exception:  # noqa: BLE001 - no loop during teardown
            scheduled = False
        if not scheduled:
            self._runtime_flush_scheduled = False

    def _flush_runtime_invalidations(self) -> None:
        self._runtime_flush_scheduled = False
        active = self._active_runtime
        runtimes = list(self._runtimes.values())
        if active is not None and active not in runtimes:
            runtimes.append(active)
        if active is not None and active.has_dirty("chrome"):
            self._refresh_chrome()
            active.clear_dirty()
            return
        if active is not None and active.has_dirty("view"):
            current = self._logical_view(
                str(self.query_one("#views", ContentSwitcher).current or "journal")
            )
            if current != "journal":
                self._render_view(current)
            else:
                active.clear_dirty({"view"})
        if any(
            runtime.has_dirty("strip") or runtime.has_dirty("chrome")
            for runtime in runtimes
        ):
            self._refresh_operations_strip()
        if active is not None:
            active.clear_dirty({"strip"})
            if active.has_dirty("journal"):
                active.clear_dirty({"journal"})
                self._refresh_queue_bar()
                self._render_status_bar(tick=True)
        for runtime in runtimes:
            if runtime is not active:
                runtime.clear_dirty({"journal"})

    def _try_begin_main_turn(self, runtime: OperationRuntime) -> bool:
        active = sum(item._chat_busy for item in self._runtimes.values())
        if self._active_runtime is not None and self._active_runtime.operation is None:
            active += int(self._active_runtime._chat_busy)
        return runtime._chat_busy or active < self.MAX_MAIN_TURNS

    def _present_pending_prompt(self, runtime: OperationRuntime) -> None:
        if (
            self._active_runtime is not runtime
            or not runtime._pending_prompts
            or isinstance(self.screen, ModalScreen)
        ):
            return
        pending = runtime._pending_prompts[0]
        if pending.presented:
            return
        pending.presented = True
        pending.generation += 1
        generation = pending.generation
        operation_id = runtime.operation_id
        runtime_generation = runtime.generation

        def decided(result: Any = None) -> None:
            if pending.generation != generation:
                return
            if not runtime.is_callback_current(operation_id, runtime_generation):
                return
            pending.presented = False
            if pending in runtime._pending_prompts:
                runtime._pending_prompts.remove(pending)
            if not pending.future.done():
                pending.future.set_result(result)
            self._refresh_operations_strip()
            self._present_pending_prompt(runtime)

        self.push_screen(pending.screen, decided)

    def _suspend_presented_prompt(
        self, runtime: OperationRuntime, owner: str | None = None
    ) -> None:
        for pending in runtime._pending_prompts:
            if not pending.presented or (owner is not None and pending.owner != owner):
                continue
            pending.generation += 1
            pending.presented = False
            if self.screen is pending.screen:
                pending.screen.dismiss(None)

    def _cancel_pending_prompts(self, runtime: OperationRuntime, owner: str | None = None) -> None:
        self._suspend_presented_prompt(runtime, owner=owner)
        pending = [
            request
            for request in runtime._pending_prompts
            if owner is None or request.owner == owner
        ]
        runtime._pending_prompts = [
            request
            for request in runtime._pending_prompts
            if owner is not None and request.owner != owner
        ]
        for request in pending:
            request.presented = False
            if not request.future.done():
                request.future.set_result(None)
        self._refresh_operations_strip()
        if not runtime.disposed:
            self._present_pending_prompt(runtime)

    def _sync_thinking(self) -> None:
        runtime = self._active_runtime
        progress = runtime._engine_progress if runtime is not None else None
        engine_active = progress is not None and progress.state.value == "active"
        working = runtime is not None and bool(runtime._thinking_depth or engine_active)
        self.query_one("#thinking", Static).display = working
        if runtime is None:
            return
        if working and runtime._thinking_timer is None:
            runtime._thinking_frame = 0
            runtime._thinking_tick()
            if self._motion_enabled:
                runtime._thinking_timer = runtime.set_interval(0.12, runtime._thinking_tick)
        elif not working and runtime._thinking_timer is not None:
            runtime._thinking_timer.stop()
            runtime._thinking_timer = None

    def _start_chat(self, text: str) -> None:
        if self._active_runtime is not None:
            self._active_runtime._start_chat(text)

    def _shell_mode(self, command: str) -> None:
        if self._active_runtime is not None:
            self._active_runtime._shell_mode(command)

    async def spawn_subagent(self, instruction: str, **kwargs: Any) -> str | None:
        if self._active_runtime is None:
            return None
        return await self._active_runtime.spawn_subagent(instruction, **kwargs)

    def stop_subagent(self, run_id: str | None = None) -> bool:
        return self._active_runtime.stop_subagent(run_id) if self._active_runtime else False

    def request_stop(self) -> None:
        if self._active_runtime is not None:
            self._active_runtime.request_stop()

    _DIM_STYLE = "dim text-dim"

    def _register_themes(self) -> list[str]:
        """Register the built-in presets and any theme files.

        Files are read before the first frame so ``$token`` in CSS and Rich styles
        already resolves; problems are reported into the journal instead of
        stopping the start.
        """
        for name in BUILTIN:
            self.register_theme(builtin_theme(name))
        loaded, problems = load_theme_files(themes_directory())
        for theme in loaded:
            self.register_theme(build_theme(theme.name, theme.palette, dark=theme.dark))
        wanted = preferences.load_theme()
        self.theme = wanted if wanted in self.available_themes else DEFAULT_THEME
        self._theme_files = [theme.name for theme in loaded]
        return problems

    def _apply_keymap(self) -> dict[str, str]:
        """Load the operator's bindings and install them on this instance.

        Textual builds ``BINDINGS`` once per class, so the merged map is replaced
        on the instance instead of mutating the class attribute.
        """
        mapping, problems = keys.load(preferences.keys_path())
        self._key_problems = problems
        labels = {action.name: self.translator.t(action.label_key) for action in keys.ACTIONS}
        self._bindings = BindingsMap(keys.to_bindings(mapping, labels))
        return mapping

    def _refresh_keymap(self) -> None:
        labels = {action.name: self.translator.t(action.label_key) for action in keys.ACTIONS}
        self._bindings = BindingsMap(keys.to_bindings(self.keymap, labels))

    def get_css_variables(self) -> dict[str, str]:
        """Fill tokens Textual's own themes do not define.

        The shell's CSS references tokens a stock theme has never heard of, so a
        theme picked outside our presets would otherwise fail to parse.
        """
        variables = super().get_css_variables()
        for token in TOKENS:
            variables.setdefault(token, BUILTIN[DEFAULT_THEME][token])
        return variables

    def token_color(self, token: str) -> str:
        """Hex colour of a token in the active theme, for Rich styles."""
        theme = self.available_themes.get(self.theme)
        value = theme.variables.get(token) if theme is not None else None
        return value or BUILTIN[DEFAULT_THEME][token]

    def paint(self, style: str) -> str:
        """Resolve token references in a Rich style string.

        Rich has no idea about CSS variables, so Rich-bound styles are resolved
        against the active theme here. Both ``$accent`` and a bare ``accent`` are
        accepted: CSS-adjacent call sites keep the ``$``, colour tables do not.
        """
        resolved = _TOKEN_REFERENCE.sub(lambda m: self.token_color(m.group(1)), style)
        return _BARE_TOKEN.sub(lambda m: self.token_color(m.group(0)), resolved)

    def _styled(self, text: str) -> Text:
        match = re.match(r"^\[([a-z-]+)\]", text)
        paint = self._TAG_TOKENS.get(match.group(1)) if match else None
        if paint is None:
            return Text(text)
        weight, token = paint
        style = f"{weight} {self.token_color(token)}".strip()
        return Text(text, style=style)

    def _write_line(self, text: str) -> None:
        # Keep one funnel for legacy and new call sites: an error can never
        # accidentally bypass the notice counter and `/last` navigation.
        if getattr(self, "_disposed", False):
            return
        if text.startswith("[error]"):
            self._write_error(text)
            return
        journal = self.query_one("#journal", BlockJournal)
        journal.write(self._styled(text))

    def _write_dim(self, text: str, *, process: bool = True) -> None:
        """Dim gray status line.

        Grey process chatter (progress hints, graph notes, thinking) is what
        buries the answers during a long run, so inside a turn it goes into a
        buffer that closes as one collapsible line. Lines that summarise real
        work — a tool run, a block being revealed — pass process=False.
        """
        if getattr(self, "_disposed", False):
            return
        if process and self._chat_busy:
            self._process_block.append(text)
            self._thinking(text)
            return
        journal = self.query_one("#journal", BlockJournal)
        journal.write(Text(text, style=self.paint(self._DIM_STYLE)))

    def _activity_title(self) -> Text:
        latest = self._process_block[-1] if self._process_block else ""
        if latest.startswith(("engine ·", "agent ·", "step ", "model ·", "tool ·")):
            return Text("⚙ " + latest, style=self.paint(self._DIM_STYLE))
        return Text(
            "💭 " + self.translator.t("chat.thinking", count=len(self._process_block)),
            style=self.paint(self._DIM_STYLE),
        )

    def _thinking(self, text: str) -> None:
        """Grey chatter lands in the turn's single «thinking» block."""
        if getattr(self, "_disposed", False):
            return
        journal = self.query_one("#journal", BlockJournal)
        if self._thinking_block is None or self._thinking_block not in journal.tool_blocks:
            previous_id = (
                self._thinking_block.block_id if self._thinking_block is not None else ""
            )
            existing = journal.tool_block_by_id(previous_id) if previous_id else None
            if existing is not None:
                self._thinking_block = existing
            else:
                block_id = previous_id or (
                    f"thinking:{self.operation.id if self.operation else 'draft'}"
                    f":{len(journal.tool_blocks)}"
                )
                self._thinking_block = journal.add_tool_block(
                    self._activity_title(),
                    [],
                    body_style=self.paint(self._DIM_STYLE),
                    expanded=False,
                    block_id=block_id,
                )
        block = self._thinking_block
        block.set_body(list(self._process_block), self.paint(self._DIM_STYLE))
        header = self._activity_title()
        block.set_title(header)
        if getattr(self, "_live_projection", None) is not None:
            update = getattr(self, "update_live_tool_state", None)
            if callable(update):
                update(
                    block.block_id,
                    header.plain,
                    list(self._process_block),
                    body_style=self.paint(self._DIM_STYLE),
                )

    def _close_process_block(self) -> None:
        """Fold the turn's thinking into the one block it belongs to."""
        self._close_thinking_block()

    def _close_thinking_block(self) -> None:
        if self._thinking_block is None:
            return
        block = self._thinking_block
        self._thinking_block = None
        if self._process_block:
            block.set_body(list(self._process_block), self.paint(self._DIM_STYLE))
        self._process_block.clear()
        self._activity_records.clear()

    def _brand_text(self) -> Text:
        """The side strip carries the name; the logo lives in the README."""
        return Text("Samurai AI", style=self.paint("bold accent"))

    def _write_user_message(self, text: str) -> None:
        self._close_exec_group()
        journal = self.query_one("#journal", BlockJournal)
        journal.write(Text())
        journal.add_block(UserBlock(text))

    def _write_ai_header(self, response) -> None:  # type: ignore[no-untyped-def]
        self._close_exec_group()
        journal = self.query_one("#journal", BlockJournal)
        header = (
            f"{response.model_id} · {response.latency_ms}ms · "
            f"{response.usage.prompt_tokens}+{response.usage.completion_tokens} tok"
        )
        journal.write(Text())
        journal.write(Text(header, style=self.paint(self._DIM_STYLE)))
        self._run_tokens += response.usage.prompt_tokens + response.usage.completion_tokens
        self._sent_tokens += response.usage.prompt_tokens
        self._recv_tokens += response.usage.completion_tokens
        self._last_ai_text = response.text
        self._last_ai_code = _first_code_block(response.text)

    def _write_ai_message(self, response) -> None:  # type: ignore[no-untyped-def]
        self._write_ai_header(response)
        self.query_one("#journal", BlockJournal).write(Markdown(response.text))

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield ViewTabs(
                Tab(self.translator.t("tabs.chat"), id="tab-chat"),
                Tab(self.translator.t("tabs.ops"), id="tab-ops"),
                Tab(self.translator.t("tabs.bounty"), id="tab-bounty"),
                Tab(self.translator.t("tabs.scope"), id="tab-scope"),
                Tab(self.translator.t("tabs.loot"), id="tab-loot"),
                *[
                    Tab(
                        self.translator.t(f"tabs.short-specialized-{view}"),
                        id=self._SPECIALIZED_TAB[view],
                    )
                    for view in self._SPECIALIZED_VIEWS
                ],
                id="view-tabs",
                active="",
            )
            yield Static(id="topbar-space")
            yield Static(id="brand")
        with Horizontal(id="operations-strip"):
            yield Horizontal(id="operation-tabs")
            yield PlusButton("+", id="new-tab")
        yield EvidenceRail(id="killchain")
        yield Static(id="welcome")
        with Horizontal(id="body"):
            with Vertical(id="main"):
                yield ActivityBar(id="activity-bar")
                with ContentSwitcher(initial="journal", id="views"):
                    yield BlockJournal(id="journal")
                    yield BlockJournal(id="view-ops")
                    yield BlockJournal(id="view-bounty")
                    yield BlockJournal(id="view-hunt")
                    yield ScopeList(id="view-scope")
                    yield BlockJournal(id="view-loot")
                    yield BlockJournal(id="view-swarm")
                    yield BlockJournal(id="attack-view")
                    yield BlockJournal(id="view-constraints")
            with VerticalScroll(id="side") as side:
                side.can_focus = True
                yield Static(id="side-workspace")
                yield SideBlock("swarm", id="side-swarm")
                yield SideBlock("scope", id="side-access")
                yield SideBlock("loot", id="side-creds")
        with Horizontal(id="ops-strip"):
            yield NextActionButton(id="strip-next", classes="strip-item")
            yield Static(id="strip-agents", classes="strip-item")
            yield Static(id="strip-todo", classes="strip-item")
            yield Static(id="strip-task", classes="strip-item")
            yield Static(id="strip-goal", classes="strip-item")
        yield Static(id="thinking")
        yield OptionList(id="command-suggestions")
        yield Static(id="queue-bar")
        yield HistoryInput(placeholder=self.translator.t("input.placeholder"), id="command-input")
        yield Static(id="composer-meta")
        yield Static(id="hint-bar")
        yield Static(id="status-bar")

    def on_mount(self) -> None:
        self._thread_id = threading.get_ident()
        # host shell.exec is confined to the trusted roots when bwrap is available
        self.execution.sandbox_policy = self._sandbox_policy
        self.execution.working_directory = lambda: str(self._cwd)
        self.execution.autonomy_policy = self._autonomy_enabled
        self._apply_mouse()
        # the first selection of a session teaches the copy key: the terminal's
        # own Cmd+C / Ctrl+Shift+C never reach a mouse-capturing app
        self.watch(self.screen, "selections", self._on_screen_selections, init=False)
        # copy on release: the terminal's Cmd+C copies its own (empty) native
        # selection while the app owns the mouse, so the selection must already
        # be on the clipboard by then — the way opencode does it
        self.watch(self.screen, "_selecting", self._on_selecting, init=False)
        # the model may ask a question at any point of a run
        if getattr(self.orchestrator, "question_notice", None) is None:
            self.orchestrator.question_notice = self.question_notice_from_thread
        try:
            if self.requested_operation_id:
                self.operation = self.service.get(self.requested_operation_id)
            else:
                # closed means closed: a bare start shows the welcome and the
                # operator picks. Loading `latest()` resurrected every closed tab.
                self.operation = None
        except OperationNotFoundError:
            # Fresh install or empty base: the first chat message will spawn
            # its own operation tab, so there is nothing to load yet.
            self.operation = None
        if self.operation is not None:
            self._route_model = self.model_routing.active_model(self.operation.id)
        self._activate_runtime(self._ensure_runtime(self.operation, initial=True))
        self._refresh_activity_bar()

        self._remember_project(str(self._cwd))
        self._load_recent_operation_tabs()
        self._refresh_chrome()
        for problem in self._theme_problems:
            self._write_dim(self.translator.t("theme.problem", problem=problem))
        for problem in self._key_problems:
            self._write_dim(self.translator.t("keys.problem", problem=problem))
        if self._locale_known:
            self._after_locale()
        else:
            self.push_screen(LanguagePromptScreen(self.translator), self._on_locale_chosen)

    def _on_locale_chosen(self, locale: str | None) -> None:
        if locale:
            self.settings.set_locale(locale)
            self.translator.set_locale(locale)
            self._locale_known = True
            self._retitle_tabs()
        self.query_one("#command-input", Input).placeholder = self.translator.t("input.placeholder")
        self._after_locale()

    def _after_locale(self) -> None:
        self._write_welcome()
        if not self._chat_history:
            self.reconcile_before_show()
            self._restore_chat()
        self._refresh_chrome()
        # the search counters move slowly; a three-minute beat is plenty and
        # costs one render of a hidden pane at most
        self.set_interval(HUNT_REFRESH_SECONDS, self.refresh_hunt)
        self.set_interval(1.0, self._status_tick)
        self.focus_command_input(force=True)
        # the directory is its own gate: prompt at startup whenever cwd is not in
        # the trust lists, independent of yolo (which only governs approvals), and
        # flag any agent-config in the folder so trust is a seen decision.
        self._prompt_trust_on_start()

    def _retitle_tabs(self) -> None:
        tabs = self.query_one("#view-tabs", Tabs)
        for tab_id, key in (
            ("tab-ops", "tabs.ops"),
            ("tab-bounty", "tabs.bounty"),
            ("tab-scope", "tabs.scope"),
            ("tab-loot", "tabs.loot"),
            *[
                (self._SPECIALIZED_TAB[view], f"tabs.short-specialized-{view}")
                for view in self._SPECIALIZED_VIEWS
            ],
        ):
            tab = tabs.query_one(f"#{tab_id}", Tab)
            tab.label = self.translator.t(key)
        current = self._logical_view(
            str(self.query_one("#views", ContentSwitcher).current or "journal")
        )
        self._mark_current_view(current)

    def _chat_label(self) -> str:
        """The operation name lives in its own strip; the primary tab stays Journal."""
        return str(self.translator.t("tabs.chat"))

    #: a long operation title must not eat the tab row and hide later tabs (Loot)
    _CHAT_TAB_LABEL_MAX = 22

    def _chat_tab_label(self) -> str:
        """The chat tab label, clamped so the row stays short enough for all tabs."""
        label = self._chat_label()
        if len(label) > self._CHAT_TAB_LABEL_MAX:
            return label[: self._CHAT_TAB_LABEL_MAX - 1] + "…"
        return label

    def _write_welcome(self) -> None:
        # Home is a dedicated viewport, not a second banner inside the journal.
        self._write_dim(self.translator.t("welcome.help-hint"))

    def on_click(self, event: events.Click) -> None:
        """A click on the journal opens the newest collapsed block."""
        widget: Any = event.widget
        while widget is not None:
            if str(getattr(widget, "id", "")).startswith("journal"):
                return
            widget = widget.parent

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "command-input":
            return
        popup = self._suggestions_popup()
        if popup.display and popup.highlighted is not None:
            highlighted = str(popup.get_option_at_index(popup.highlighted).id or "")
            if highlighted and highlighted != event.value.strip():
                self.accept_suggestion()
                return
        popup.display = False
        command = self._attach_paths(self._expand_pastes(event.value.strip()))
        if command and not command.startswith("/") and self._active_chat_model() is None:
            # Model setup must not swallow the first task the operator typed.
            self._show_connect()
            return
        event.input.value = ""
        if not command and self._collapsed:
            # Enter on an empty line opens the newest collapsed block
            self._expand_outputs()
            return
        if command:
            if not self._history or self._history[-1] != command:
                self._history.append(command)
                self._history = self._history[-200:]
                self.settings.set_value("tui.history", json.dumps(self._history))
            self._history_index = None
            self._history_draft = ""
            self._handle_command(command)

    def on_paste(self, event: events.Paste) -> None:
        """A big paste becomes a marker in the field; the text expands on send.

        Markers alone are a known trap (a harness that sends the marker instead
        of the content loses the paste), so `_expand_pastes` puts it back.
        """
        text = event.text
        field = self.focused
        if not isinstance(field, Input) or field.id != "command-input":
            return
        if len(text.splitlines()) < 8 and len(text) < 1200:
            return  # a short paste types itself in
        event.prevent_default()
        event.stop()
        index = len(self._pastes) + 1
        self._pastes[index] = text
        marker = self.translator.t("input.paste-marker", index=index, lines=len(text.splitlines()))
        position = field.cursor_position
        field.value = field.value[:position] + marker + field.value[position:]
        field.cursor_position = position + len(marker)
        self._write_dim(
            self.translator.t("input.paste-stored", index=index, chars=len(text)),
            process=False,
        )

    def _expand_pastes(self, text: str) -> str:
        """Put every `[pasted #N]` marker back to its content; markers then clear."""
        if not self._pastes:
            return text
        for index, block in list(self._pastes.items()):
            marker = self.translator.t(
                "input.paste-marker", index=index, lines=len(block.splitlines())
            )
            if marker in text:
                text = text.replace(marker, block)
        self._pastes.clear()
        return text

    def _attach_paths(self, text: str) -> str:
        """`@path` mentions become a bounded, redacted, trusted file excerpt.

        The rules are the ones the rest of the harness already follows: a path
        outside the trusted directory is refused, a big file is cut to an
        excerpt with a note, a binary is described instead of pasted, an image
        goes through the vision path, and secrets never reach the provider in
        the clear. The file is registered as an artifact so the mention points
        at evidence instead of only carrying text.
        """
        if "@" not in text:
            return text
        import re

        def replace(match: re.Match[str]) -> str:
            return self._attach_one(match.group(1), match.group(0))

        return re.sub(r"@([\w./\-]+\.[\w]+)", replace, text)

    def _attach_one(self, raw: str, literal: str) -> str:
        path = Path(raw)
        if not path.is_absolute():
            path = self._cwd / path
        if not path.is_file():
            self._write_dim(self.translator.t("input.attach-missing", path=raw))
            return literal
        resolved = path.resolve()
        if not resolved.is_relative_to(self._cwd) and not self._directory_trusted():
            self._write_dim(self.translator.t("input.attach-untrusted", path=raw))
            return literal
        if not resolved.is_relative_to(self._cwd):
            self._write_dim(self.translator.t("input.attach-outside", path=raw))
            return literal
        stat = resolved.stat()
        size = stat.st_size
        if resolved.suffix.lower() in _ATTACH_IMAGES:
            return self._attach_image(resolved, literal)
        head = resolved.read_bytes()[:_ATTACH_PROBE]
        if b"\x00" in head:
            note = self.translator.t("input.attach-binary", path=raw, size=size)
            self._write_dim(note, process=False)
            return f"`{raw}`: {note}"
        try:
            body = resolved.read_text(errors="replace")[:_ATTACH_EXCERPT]
        except OSError as exc:
            self._write_dim(f"[attach] {exc}")
            return literal
        redacted = SecretRedactor().redact(body)
        cut = len(body) < size
        note = self.translator.t(
            "input.attach-cut" if cut else "input.attached",
            path=raw,
            chars=len(body),
            size=size,
        )
        if redacted.count:
            note += " · " + self.translator.t("input.attach-redacted", count=redacted.count)
        reference = self._attach_artifact(raw, redacted.text, size)
        self._write_dim(note, process=False)
        return f"\n\n`{raw}`{reference} ({note}):\n```\n{redacted.text}\n```\n"

    def _attach_artifact(self, raw: str, body: str, size: int) -> str:
        """Register the mention as evidence; the prompt carries only its id."""
        if self.operation is None:
            return ""
        try:
            artifact = self.kernel.register_artifact(
                self.operation.id,
                ArtifactKind.NOTE,
                body,
                summary=f"attached {Path(raw).name} ({size} bytes)",
                created_by="operator",
            )
        except Exception:  # noqa: BLE001 - an unregistered file must not block the turn
            return ""
        return f" [{artifact.id}]"

    def _attach_image(self, path: Path, literal: str) -> str:
        note = self.translator.t("input.attach-image", path=str(path))
        self._write_dim(note, process=False)
        return f"`{path}`: {note}"

    def history_step(self, direction: int) -> None:
        if not self._history:
            return
        command_input = self.query_one("#command-input", Input)
        if direction < 0:
            if self._history_index is None:
                self._history_draft = command_input.value
                self._history_index = len(self._history) - 1
            elif self._history_index > 0:
                self._history_index -= 1
            value = self._history[self._history_index]
        else:
            if self._history_index is None:
                return
            if self._history_index < len(self._history) - 1:
                self._history_index += 1
                value = self._history[self._history_index]
            else:
                self._history_index = None
                value = self._history_draft
        command_input.value = value
        command_input.cursor_position = len(value)

    def operator_busy(self) -> bool:
        """True while the operator is reading: dragging, or driving a list."""
        if self.screen.selections:
            return True
        return isinstance(self.focused, (OptionList, Tabs, EvidenceRail))

    def focus_command_input(self, *, force: bool = False) -> None:
        """Return focus to the command input unless the operator is busy.

        A turn finishing or a background refresh must not take focus away while
        the operator drags a selection or scrolls a list — that is the bug half
        the terminal agents get filed for. Explicit actions pass ``force``, and
        so does anything that *is* the operator's own keystroke.
        """
        if not force and self.operator_busy():
            return
        self.query_one("#command-input", Input).focus()

    def restore_focus(self) -> None:
        """Give focus back to whatever had it before the modal, else the input."""
        previous = self._focus_before_modal
        self._focus_before_modal = None
        # the suggestion popup follows the input and steals focus back the moment
        # it reappears, so it is not a target of its own
        if previous is not None and previous.is_mounted and previous.id != "command-suggestions":
            previous.focus()
            return
        self.focus_command_input(force=True)

    def push_screen(self, screen, callback=None, wait_for_dismiss: bool = False):  # type: ignore[no-untyped-def]
        """Remember the focused widget so closing a modal can return to it."""
        if not isinstance(screen, ModalScreen):
            return super().push_screen(screen, callback, wait_for_dismiss)
        if self._focus_before_modal is None:
            self._focus_before_modal = self.focused

        def closed(result):  # type: ignore[no-untyped-def]
            if callback is not None:
                callback(result)
            self._after_modal_closed()
            self.call_after_refresh(self._refresh_hint_bar)

        pushed = super().push_screen(screen, closed, wait_for_dismiss)
        self.call_after_refresh(self._refresh_hint_bar)
        return pushed

    def _after_modal_closed(self) -> None:
        """Restore focus once the dismissed screen is really off the stack."""
        try:
            self.call_after_refresh(self._restore_focus_if_free)
        except RuntimeError:  # the loop is already closed
            return

    def _restore_focus_if_free(self) -> None:
        # a dismiss that lands during shutdown has no screen left to ask about
        try:
            screen = self.screen
        except (ScreenStackError, RuntimeError):
            # shutdown can close the loop before the refresh lands
            return
        if isinstance(screen, ModalScreen):
            # the closing screen opened another one; its own close restores
            return
        self.restore_focus()

    def _copy_on_select(self) -> bool:
        """On unless the operator turned it off (/autocopy)."""
        return self.settings.get_value("tui.copy_on_select") != "0"

    def _on_selecting(self, selecting: bool) -> None:
        """The drag ended: put the selection on the clipboard once.

        Copying on every drag step overwrote the operator's clipboard, so this
        fires only on release, only for a non-empty selection that differs from
        the last one copied.
        """
        if selecting or not self._copy_on_select():
            return
        text = self._selected_text()
        if not text or text == self._auto_copied:
            return
        self._auto_copied = text
        self.copy_to_clipboard(self._selection_clipboard_text(text))
        result = self._clipboard_result or ClipboardResult("headless", confirmed=False)
        message = (
            self.translator.t("mouse.auto-copied", chars=len(text))
            if result.confirmed or result.backend == "headless"
            else self.clipboard_status_text(result, len(text))
        )
        self.notify(message, timeout=2)

    def _toggle_copy_on_select(self) -> None:
        enabled = not self._copy_on_select()
        self.settings.set_value("tui.copy_on_select", "1" if enabled else "0")
        self._auto_copied = None
        self._write_dim(self.translator.t("mouse.autocopy-on" if enabled else "mouse.autocopy-off"))

    def _on_screen_selections(self) -> None:
        """A selection appeared: once per session, say which key copies it.

        Only needed with copy-on-select off: the terminal's own copy keys
        (Cmd+C on macOS, Ctrl+Shift+C on Linux) are consumed by the terminal
        and copy its empty native selection, so copying looks broken.
        """
        if self._copy_hint_shown or self._copy_on_select():
            return
        if self._copy_hint_timer is not None:
            self._copy_hint_timer.stop()
        # debounced: a drag fires a change per cell
        self._copy_hint_timer = self.set_timer(0.4, self._show_copy_hint)

    def _show_copy_hint(self) -> None:
        self._copy_hint_timer = None
        if self._copy_hint_shown or not self._selected_text():
            return
        self._copy_hint_shown = True
        self.notify(self.translator.t("mouse.copy-hint"), timeout=8)

    @staticmethod
    def _selection_clipboard_text(text: str) -> str:
        """A shell tool row copies as a paste-ready command, not its label."""
        return text.removeprefix("shell.exec ") if text.startswith("shell.exec ") else text

    def _selected_text(self) -> str | None:
        """What is selected, the focused input's selection included.

        Text selected inside the command input is not a screen selection, so
        copy actions include both the focused input and the journal.
        """
        focused = self.focused
        if isinstance(focused, Input):
            selection = getattr(focused, "selection", None)
            if selection is not None and selection.start != selection.end:
                start, end = sorted((selection.start, selection.end))
                return focused.value[start:end]
        screen = self.screen
        getter = getattr(screen, "get_selected_text", None)
        text = getter() if callable(getter) else None
        return text or None

    def action_copy_selection(self) -> None:
        """Cmd+C / Ctrl+Shift+C: copy selection without arming stop or quit."""
        text = self._selected_text()
        if text is None:
            self._write_dim(self.translator.t("mouse.nothing-selected"))
            return
        self.copy_to_clipboard(self._selection_clipboard_text(text))
        result = self._clipboard_result or ClipboardResult("headless", confirmed=False)
        self._write_dim(self.clipboard_status_text(result, len(text)))

    def action_quit_requested(self) -> None:
        """First press stops the work, second press leaves.

        Half of a long run is spent waiting for a model or a container, and the
        only way out used to be killing the terminal. The stop is cooperative —
        the step in flight finishes, the next one is not started — so nothing is
        left half-done; interrupting again is how you leave anyway.
        """
        # Selection never changes the meaning of Ctrl+C: copy has its own key.
        if isinstance(self.screen, ModalScreen):
            self.screen.dismiss(None)
            self._last_quit_request = 0.0
            return
        now = time.monotonic()
        if now - self._last_quit_request <= self._QUIT_CONFIRM_SECONDS:
            self.exit()
            return
        self._last_quit_request = now
        if self._stop_running_work():
            self._write_line("[info] " + self.translator.t("app.stop-hint"))
            return
        self._write_line("[info] " + self.translator.t("app.quit-hint"))

    def _stop_running_work(self) -> bool:
        """Ask whatever is running to stand down; True when something was."""
        stopped = False
        if getattr(self, "_chat_busy", False) and not self._stop_requested:
            self.request_stop()
            stopped = True
        if self.stop_subagent():
            self._write_dim(self.translator.t("sessions.stopping", run="-"))
            stopped = True
        return stopped

    def action_view_journal(self) -> None:
        self._switch_view("journal")

    def action_view_ops(self) -> None:
        self._switch_view("view-ops")

    def action_view_bounty(self) -> None:
        self._switch_view("view-bounty")

    def action_view_tasks(self) -> None:
        self._switch_view("view-hunt")

    def action_view_next(self) -> None:
        self._cycle_view(1)

    def action_view_previous(self) -> None:
        self._cycle_view(-1)

    def _cycle_view(self, step: int) -> None:
        panes = [
            pane
            for pane, tab in (
                ("journal", "tab-chat"),
                ("view-ops", "tab-ops"),
                ("view-bounty", "tab-bounty"),
                ("view-scope", "tab-scope"),
                ("view-loot", "tab-loot"),
            )
            if pane == "journal" or self.query_one(f"#{tab}", Tab).display
        ]
        current = self._logical_view(
            str(self.query_one("#views", ContentSwitcher).current or "journal")
        )
        index = panes.index(current) if current in panes else 0
        self._switch_view(panes[(index + step) % len(panes)])

    def action_toggle_plan(self) -> None:
        self.run_worker(self._toggle_plan(), exclusive=False)

    async def _toggle_plan(self) -> None:
        if self._plan_mode:
            # Leaving plan mode always costs a confirmation, in every mode.
            allowed = await self.push_screen_wait(
                AccessPromptScreen(
                    self.translator,
                    self.translator.t("plan.leave-action"),
                    "r2",
                )
            )
            if not allowed:
                return
        self._set_plan_mode(not self._plan_mode)

    def _set_plan_mode(self, enabled: bool) -> None:
        self._plan_mode = enabled
        self._write_line("[status] " + self.translator.t("plan.on" if enabled else "plan.off"))
        operation = self.operation
        if operation is not None:
            self.service.repository.append_event(
                OperationEvent(
                    operation_id=operation.id,
                    event_type="operator.plan_mode",
                    payload={"enabled": enabled},
                )
            )
        self._refresh_chrome()
        self.focus_command_input(force=True)

    #: below this width the side column and the rail fold away on their own
    _NARROW_WIDTH = 100
    #: between narrow and roomy the rail keeps only markers and the counter
    _COMPACT_WIDTH = 110

    def _ascii_enabled(self) -> bool:
        if self._ascii_cache is not None:
            return self._ascii_cache
        stored = self.settings.get_value("tui.ascii")
        if stored in ("1", "0"):
            enabled = stored == "1"
        else:
            enabled = os.environ.get("SAMURAI_ASCII", "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
        self._ascii_cache = enabled
        return enabled

    def _glyph(self, name: str) -> str:
        return glyph(name, ascii_only=self._ascii_enabled())

    def _toggle_ascii(self) -> None:
        enabled = not self._ascii_enabled()
        self._ascii_cache = enabled
        self.settings.set_value("tui.ascii", "1" if enabled else "0")
        self._write_dim(self.translator.t("ascii.on" if enabled else "ascii.off"))
        self._refresh_chrome()

    def _refresh_activity_bar(self) -> None:
        from samurai_ai.tui.presentation import tool_trend

        bar = self.query_one("#activity-bar", ActivityBar)
        labels = {
            value: self.translator.t(f"activity.filter.{value}") for value in bar.FILTERS
        }
        statuses = self._activity_statuses
        failed = sum(status in {"failed", "timeout", "unknown"} for status in statuses)
        succeeded = sum(status == "completed" for status in statuses)
        trend = tool_trend(statuses)
        summary = (
            self.translator.t(
                "activity.trend", trend=trend, ok=succeeded, failed=failed
            )
            if statuses
            else self.translator.t("activity.waiting")
        )
        bar.set_state(labels, self._activity_filter, summary)

    def _activity_visible(self, category: str, error: bool) -> bool:
        selected = self._activity_filter
        return selected == "all" or selected == category or (selected == "errors" and error)

    def _record_activity(self, event_type: str, line: str) -> None:
        """Retain a bounded semantic feed even while this runtime is hidden."""
        from samurai_ai.tui.activity import activity_category

        category = activity_category(event_type)
        state = event_type.removeprefix("tool.run.")
        error = state in {"failed", "timeout", "unknown"}
        self._activity_records.append((category, line, error))
        self._activity_records = self._activity_records[-120:]
        if category == "tools" and state in {"completed", "failed", "timeout", "unknown"}:
            self._activity_statuses.append(state)
            self._activity_statuses = self._activity_statuses[-16:]
        if getattr(self, "is_active", True):
            self._replay_activity()
            self._refresh_activity_bar()

    def _replay_activity(self) -> None:
        known = {line for _, line, _ in self._activity_records}
        self._process_block[:] = [line for line in self._process_block if line not in known]
        self._process_block.extend(
            line
            for category, line, error in self._activity_records
            if self._activity_visible(category, error)
        )
        if self._process_block:
            self._thinking(self._process_block[-1])

    def _set_activity_filter(self, value: str) -> None:
        if value not in ActivityBar.FILTERS:
            return
        self._activity_filter = value
        self._replay_activity()
        self._refresh_activity_bar()

    def action_activity_filter(self) -> None:
        values = ActivityBar.FILTERS
        index = values.index(self._activity_filter)
        self._set_activity_filter(values[(index + 1) % len(values)])

    def _cmd_activity_filter(self) -> None:
        self.action_activity_filter()

    def _cmd_density(self) -> None:
        self.action_density()

    def _cmd_motion(self) -> None:
        self.action_motion()

    def action_density(self) -> None:
        self._density = "comfortable" if self._density == "compact" else "compact"
        preferences.save_density(self._density)
        self.set_class(self._density == "comfortable", "density-comfortable")
        self.set_class(self._density == "compact", "density-compact")
        self._write_dim(self.translator.t(f"density.{self._density}"), process=False)
        self._refresh_chrome()

    def action_motion(self) -> None:
        self._motion_enabled = not self._motion_enabled
        preferences.save_motion(self._motion_enabled)
        runtime = self._active_runtime
        if not self._motion_enabled and runtime is not None:
            if runtime._thinking_timer is not None:
                runtime._thinking_timer.stop()
                runtime._thinking_timer = None
            runtime._thinking_tick()
        self._sync_thinking()
        self._write_dim(
            self.translator.t("motion.on" if self._motion_enabled else "motion.off"),
            process=False,
        )

    def action_next_hypotheses(self) -> None:
        self._hypothesis_page += 1
        self.refresh_hunt()

    def action_toggle_side(self) -> None:
        """Show or hide the side column; a narrow terminal remembers the choice."""
        side = self.query_one("#side", VerticalScroll)
        self._side_forced = not side.display
        side.display = self._side_forced
        self.settings.set_value("tui.side", "1" if side.display else "0")
        self._refresh_chrome()
        self.focus_command_input(force=True)

    def on_resize(self, event: events.Resize) -> None:
        """Narrow terminals fold the chrome away; the journal keeps the room."""
        self._apply_chrome_fit(event.size.width)
        self._apply_view_tab_fit(event.size.width)
        self._refresh_welcome(width=event.size.width, height=event.size.height)
        self._refresh_composer_metadata(width=event.size.width)
        self._refresh_operations_strip(width=event.size.width)
        self._refresh_side_blocks(force=False)
        self._refresh_swarm_panel()

    def _apply_chrome_fit(self, width: int) -> None:
        narrow = width < self._NARROW_WIDTH
        self._compact_hud = width < self._COMPACT_WIDTH
        self._rail_compact = width < 120
        side = self.query_one("#side", VerticalScroll)
        rail = self.query_one("#killchain", Static)
        if narrow and not self._side_forced:
            side.display = False
        elif not narrow:
            side.display = self.settings.get_value("tui.side") != "0"
        rail.display = bool(self._killchain_phase) and width >= 60

    def action_toggle_journal(self) -> None:
        views = self.query_one("#views", ContentSwitcher)
        views.display = not views.display
        self.focus_command_input(force=True)

    def copy_to_clipboard(self, text: str) -> None:
        self._clipboard_result = self.copy_result(text)

    def copy_result(self, text: str) -> ClipboardResult:
        osc_error = ""
        try:
            # OSC 52 first: the only path over SSH, ignored by some terminals
            super().copy_to_clipboard(text)
        except Exception as exc:  # noqa: BLE001 - native fallback may still work
            osc_error = str(exc)
        if self.is_headless:
            # tests and headless runs must never touch the operator's clipboard
            return ClipboardResult("headless", confirmed=False)
        native = copy_native(text, os.environ)
        if native is not None:
            return ClipboardResult(native, confirmed=True)
        if osc_error:
            return ClipboardResult("error", confirmed=False, error=osc_error)
        # No native tool reached the clipboard; OSC 52 was sent but is unconfirmed.
        return ClipboardResult("osc52", confirmed=False)

    def clipboard_status_text(self, result: ClipboardResult, chars: int) -> str:
        """Honest user-facing result; OSC 52 has no delivery acknowledgement."""
        if result.confirmed or result.backend == "headless":
            return str(self.translator.t("mouse.copied", chars=chars))
        if result.backend == "osc52":
            return str(self.translator.t("clipboard.osc52-unconfirmed", chars=chars))
        return str(self.translator.t("clipboard.failed", error=result.error or result.backend))

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        if self._suppress_tab_activations or not (event.tabs.is_mounted and event.tabs.is_attached):
            return
        # The Tabs widget fires one TabActivated for the first tab while
        # mounting; that one must not switch away from the chat journal.
        self._tab_activations_seen += 1
        if self._tab_activations_seen == 1:
            # Detach the mount-time activation: no dashboard tab is active
            # while the chat journal is on screen, and the first real click
            # on "Red Team OPS" must still fire.
            event.tabs.active = ""
            return
        pane = self._VIEW_BY_TAB.get(str(event.tab.id))
        specialized = next(
            (view for view, tab_id in self._SPECIALIZED_TAB.items() if str(event.tab.id) == tab_id),
            None,
        )
        if specialized is not None:
            self._open_specialized_view(specialized)
            return
        if pane is None:
            return
        self._switch_view(pane)

    def _open_specialized_view(self, choice: str) -> None:
        """Open a view through one path, whichever selector invoked it."""
        if choice not in self._SPECIALIZED_VIEWS:
            return
        if choice == "swarm" and not self.child_runs():
            return
        self._selected_specialized_view = choice
        self._switch_view(self._SPECIALIZED_PANE[choice])

    def _specialized_available(self, view: str) -> bool:
        if view == "attack":
            if self.operation is None:
                return False
            return self.operation.mode is OperationMode.RED_TEAM or bool(
                self.redteam.list_steps(self.operation.id)
            )
        if view == "constraints":
            return bool(self._constraint_rows())
        return view != "swarm" or bool(self.child_runs())

    def _apply_view_tab_fit(self, width: int | None = None) -> None:
        """Show every available view; Tabs itself handles horizontal overflow."""
        width = self.size.width if width is None else width
        self.query_one("#brand", Static).display = width >= 140
        self.query_one("#tab-bounty", Tab).display = (
            self.operation is not None and self.operation.mode is OperationMode.BUG_BOUNTY
        )
        for view in self._SPECIALIZED_VIEWS:
            self.query_one(f"#{self._SPECIALIZED_TAB[view]}", Tab).display = (
                self._specialized_available(view)
            )
        current = self._logical_view(
            str(self.query_one("#views", ContentSwitcher).current or "journal")
        )
        if current == "view-constraints" and not self._constraint_rows():
            self._switch_view("journal")
            current = "journal"
        self._restore_view_tab(current)

    def _tab_for_pane(self, pane: str) -> str:
        specialized = next(
            (
                view
                for view, specialized_pane in self._SPECIALIZED_PANE.items()
                if pane == specialized_pane
            ),
            None,
        )
        if specialized is not None:
            tab_id = self._SPECIALIZED_TAB[specialized]
            if self.query_one(f"#{tab_id}", Tab).display:
                return tab_id
        return self._TAB_BY_VIEW.get(pane, "tab-chat")

    def _restore_view_tab(self, pane: str) -> None:
        tabs = self.query_one("#view-tabs", Tabs)
        wanted = self._tab_for_pane(pane)
        if tabs.active == wanted:
            return
        self._suppress_tab_activations += 1
        try:
            tabs.active = wanted
        finally:
            self._suppress_tab_activations -= 1

    def _mark_current_view(self, pane: str) -> None:
        current_tab = self._tab_for_pane(pane)
        for tab in self.query("#view-tabs Tab"):
            tab.set_class(tab.id == current_tab, "view-current")

    def _store_tab_state(self) -> None:
        """Remember the visible operation's view state before switching."""
        if self.operation is None:
            return
        self._tab_states[self.operation.id] = {
            "auto_title": self._auto_title,
            "chat_history": list(self._chat_history),
            "last_ai_text": self._last_ai_text,
            "last_ai_code": self._last_ai_code,
            "last_user_text": self._last_user_text,
            "turn_todo": list(self._turn_todo),
            "proposed_plan": self._proposed_plan,
            "killchain_phase": self._killchain_phase,
            "route_model": self._route_model,
            "selected_specialized_view": self._selected_specialized_view,
        }

    def _restore_tab_state(self) -> None:
        if self.operation is None:
            return
        state = self._tab_states.get(self.operation.id)
        if state is None:
            self._selected_specialized_view = ""
            return
        self._auto_title = state["auto_title"]
        self._chat_history = state["chat_history"]
        self._last_ai_text = state["last_ai_text"]
        self._last_ai_code = state["last_ai_code"]
        self._last_user_text = state["last_user_text"]
        self._turn_todo = state["turn_todo"]
        self._proposed_plan = state["proposed_plan"]
        self._killchain_phase = state["killchain_phase"]
        self._restore_chat()
        self._route_model = state.get("route_model")
        self._selected_specialized_view = state.get("selected_specialized_view", "")

    def _logical_view(self, pane: str) -> str:
        runtime = self._active_runtime
        if runtime is not None and pane == runtime.view_id:
            return "journal"
        return pane

    def _switch_view(self, pane: str) -> None:
        views = self.query_one("#views", ContentSwitcher)
        previous_pane = self._logical_view(str(views.current or "journal"))
        self._current_view = pane
        if pane in ("view-hunt", "view-swarm"):
            self._selected_specialized_view = "hypotheses" if pane == "view-hunt" else "swarm"
        tab = self._tab_for_pane(pane)
        if self.query_one("#view-tabs", Tabs).active != tab:
            self._restore_view_tab(pane)
        runtime = self._active_runtime
        actual_pane = runtime.view_id if pane == "journal" and runtime is not None else pane
        views.current = actual_pane
        self.query_one("#activity-bar", ActivityBar).display = pane == "journal"
        dirty_view = runtime is not None and runtime.has_dirty("view")
        owner = runtime.operation_id if runtime is not None else ""
        if pane != "journal" and (
            previous_pane != pane
            or dirty_view
            or runtime is None
            or self._rendered_view != (pane, owner)
        ):
            self._render_view(pane)
        self._mark_current_view(pane)
        if pane == "view-scope":
            # the scope tab is clicked and keyed, not typed into
            self.query_one("#view-scope", OptionList).focus()
            return
        self.focus_command_input(force=True)

    def _cmd_new_operation(self) -> None:
        self._show_new_operation()

    def action_new_operation(self) -> None:
        self._show_new_operation()

    def _apply_proposed_plan(self) -> None:
        """Turn the model's proposal into the operation's plan and approve it."""
        from samurai_ai.domain.kernel import PlanTask, RiskClass, TaskOutcomeKind
        from samurai_ai.domain.workload import is_document_objective

        if self.operation is None:
            self._write_line("[error] " + self.translator.t("status.no-operation"))
            return
        outcome = (
            TaskOutcomeKind.EVIDENCE
            if is_document_objective(self._operation_goal(self.operation.id))
            else TaskOutcomeKind.FINDING
        )
        proposal = getattr(self, "_proposed_plan", None)
        if not proposal:
            self._write_dim(self.translator.t("plan.no-proposal"))
            return
        title, entries = proposal
        tasks = []
        for index, entry in enumerate(entries, start=1):
            risk = RiskClass.R1
            if entry.get("risk_class"):
                try:
                    risk = RiskClass(str(entry["risk_class"]).lower())
                except ValueError:
                    pass
            tasks.append(
                PlanTask(
                    id=f"t{index}",
                    title=str(entry["title"]),
                    risk_class=risk,
                    depends_on=tuple(str(dep) for dep in entry.get("depends_on", []) if str(dep)),
                    outcome=outcome,
                )
            )
        current = self.kernel.get_current_plan(self.operation.id)
        if current is None:
            self.kernel.create_plan(self.operation.id, title, tasks, [])
        else:
            self.kernel.revise_plan(self.operation.id, title, tasks, current.gates)
        self.kernel.approve_plan(self.operation.id)
        self._proposed_plan = None
        self._write_dim(self.translator.t("plan.applied", title=title, count=len(tasks)))
        self._refresh_chrome()
        self._show_task_board()

    def _discard_proposed_plan(self) -> None:
        if not getattr(self, "_proposed_plan", None):
            self._write_dim(self.translator.t("plan.no-proposal"))
            return
        self._proposed_plan = None
        self._write_dim(self.translator.t("plan.discarded"))
        self._refresh_chrome()

    def _goal_command(self, argument: str) -> None:
        """`/goal <condition>` sets it; bare `/goal` shows it; `clear` drops it."""
        if self.operation is None:
            self._write_line("[goal] " + self.translator.t("status.no-operation"))
            return
        value = argument.strip()
        if not value:
            goal = self.operation.goal
            self._write_dim(
                self.translator.t("goal.current", goal=goal)
                if goal
                else self.translator.t("goal.empty")
            )
            return
        if value.lower() in ("clear", "off"):
            self.operation = self.service.set_goal(self.operation.id, "")
            self._write_dim(self.translator.t("goal.cleared"))
            self._refresh_chrome()
            return
        self.operation = self.service.set_goal(self.operation.id, value)
        self._write_dim(self.translator.t("goal.set", goal=value))
        self._refresh_chrome()

    def action_toggle_follow(self) -> None:
        """Ctrl+T: tail-follow on or off — read back without losing the stream."""
        journal = self.query_one("#journal", BlockJournal)
        follow = journal.toggle_follow()
        self._write_dim(self.translator.t("journal.follow-on" if follow else "journal.follow-off"))
        self._refresh_queue_bar()

    def action_journal_search(self) -> None:
        """`/` opens the journal search; n/N walk the matches."""
        field = self.query_one("#command-input", Input)
        field.value = "/find "
        field.focus()
        field.cursor_position = len(field.value)

    def action_journal_next(self) -> None:
        self._walk_journal(1)

    def action_journal_previous(self) -> None:
        self._walk_journal(-1)

    def _walk_journal(self, step: int) -> None:
        term = getattr(self, "_journal_term", "")
        if not term:
            return
        journal = self.query_one("#journal", BlockJournal)
        matches = journal.search(term)
        if not matches:
            self._write_dim(self.translator.t("journal.search-none", term=term))
            return
        current = getattr(self, "_journal_match", -1)
        self._journal_match = (current + step) % len(matches)
        journal.scroll_to(y=matches[self._journal_match], animate=False)
        self._write_dim(
            self.translator.t(
                "journal.search-hit",
                index=self._journal_match + 1,
                total=len(matches),
            )
        )

    def action_op_next(self) -> None:
        self._cycle_operation(1)

    def action_op_previous(self) -> None:
        self._cycle_operation(-1)

    def action_op_close(self) -> None:
        """The binding existed from the start; the handler did not."""
        self._close_operation()

    def _cycle_operation(self, step: int) -> None:
        if len(self._open_tabs) < 2:
            return
        current = self.operation.id if self.operation else ""
        index = self._open_tabs.index(current) if current in self._open_tabs else 0
        self._open_operation(self._open_tabs[(index + step) % len(self._open_tabs)])

    def _open_operation(self, operation_id: str) -> None:
        """Switch the visible tab to an open operation without losing state."""
        if self.operation is not None and self.operation.id == operation_id:
            return
        existed = operation_id in self._runtimes
        started = time.perf_counter()
        try:
            try:
                operation = self.service.get(operation_id)
            except OperationNotFoundError:
                self._open_tabs = [op for op in self._open_tabs if op != operation_id]
                self._refresh_operations_strip()
                return
            self._activate_runtime(self._ensure_runtime(operation))
        finally:
            self.perf.record_latency(
                "switch.warm" if existed else "switch.cold",
                time.perf_counter() - started,
            )

    def _close_operation(self) -> None:
        """Ctrl+W unloads the tab; the operation remains available to reopen."""
        if self.operation is not None:
            self._close_operation_by_id(self.operation.id)

    def _show_replay(self) -> None:
        """Scrub the operation's event journal in a side panel."""
        if self.operation is None:
            self._write_line("[replay] " + self.translator.t("status.no-operation"))
            return
        from samurai_ai.tui.replay import replay_lines

        events = self.service.events(self.operation.id)
        lines = replay_lines(events)
        journal = self.query_one("#journal", BlockJournal)
        journal.write(Text())
        journal.write(Text("── replay ──", style=self.paint("dim accent")))
        for line in lines[-40:]:
            journal.write(Text(line, style=self.paint("dim text-dim")))

    def _show_resume(self) -> None:
        """Pick an earlier operation and carry on where it stopped."""
        from samurai_ai.tui.screens import PickerScreen

        current = self.operation.id if self.operation else ""
        operations = [op for op in self.service.list_all() if op.id != current]
        picks = [
            (op.id, f"{op.id}  {op.name}", f"{op.mode.value} · {op.status.value}")
            for op in operations[:20]
        ]
        self.push_screen(
            PickerScreen(self.translator, "resume.title", "resume.hint", "resume.empty", picks),
            self._on_resume,
        )

    def _on_resume(self, operation_id: str | None) -> None:
        if operation_id is None:
            self.restore_focus()
            return
        try:
            operation = self.service.get(operation_id)
        except OperationNotFoundError:
            self._write_line("[error] " + self.translator.t("status.no-operation"))
            return
        self._activate_runtime(self._ensure_runtime(operation))
        self._write_dim(self.translator.t("resume.done", name=operation.name), process=False)
        self.restore_focus()

    def _show_new_operation(self) -> None:
        """Folder first, then operation details, then the task input."""
        self._new_operation_cwd = None
        current = str(self._cwd)
        paths = [current, *(path for path in self._known_projects() if path != current)]
        labels = [
            (
                path,
                path + (self.translator.t("project.current-marker") if path == current else ""),
            )
            for path in paths
        ]
        self.push_screen(
            ProjectPickerScreen(
                self.translator,
                labels,
                title_key="project.new-title",
                hint_key="project.new-hint",
            ),
            self._on_new_operation_project,
        )

    def _on_new_operation_project(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            self.restore_focus()
            return
        _, path = choice
        self._begin_new_operation_in(Path(path))

    def _begin_new_operation_in(self, path: Path) -> None:
        target = path.expanduser()
        if not target.is_absolute():
            target = self._cwd / target
        target = target.resolve()
        if not target.is_dir():
            self._write_line("[error] " + self.translator.t("project.missing", path=str(target)))
            self.restore_focus()
            return
        self._new_operation_cwd = target
        self._remember_project(str(target))
        self.push_screen(NewOperationScreen(self.translator), self._on_new_operation)

    def _cmd_cd(self, argument: str) -> None:
        if argument.strip():
            self._begin_new_operation_in(Path(argument.strip()))
            return
        self._show_new_operation()

    def _on_new_operation(self, choice: tuple[str, str, str] | None) -> None:
        if choice is None:
            self._new_operation_cwd = None
            self.restore_focus()
            return
        name, mode, scope = choice
        includes = tuple(rule.strip() for rule in scope.split(",") if rule.strip())
        try:
            exploration_mode, scheduler_mode = self.settings.resolve_new_operation_modes()
        except ValueError as exc:
            self._new_operation_cwd = None
            self._write_line(f"[error] {exc}")
            self.restore_focus()
            return
        operation = self.service.create(
            name,
            OperationMode(mode),
            ScopeContract(includes=includes),
            exploration_mode=exploration_mode,
            scheduler_mode=scheduler_mode,
        )
        cwd = self._new_operation_cwd
        self._new_operation_cwd = None
        runtime = self._ensure_runtime(operation, cwd=cwd)
        # A fresh tab follows the current default until the operator explicitly
        # chooses a model; it must not freeze the previous operation's route.
        runtime._route_model = None
        self._activate_runtime(runtime)
        self._remember_project_operation(str(self._cwd), operation.id)
        self._write_dim(self.translator.t("newop.created", name=name, mode=mode))
        self._refresh_chrome()
        self.focus_command_input(force=True)

    def _render_view(self, pane: str) -> None:
        active = self._active_runtime
        owner = active.operation_id if active is not None else ""
        if pane == "view-scope":
            self._render_scope_view()
            self._rendered_view = (pane, owner)
            if active is not None:
                active.clear_dirty({"view"})
            return
        log = self.query_one(f"#{pane}", BlockJournal)
        lines: list[Text] = [
            line if isinstance(line, Text) else self._styled(line)
            for line in self._view_lines(pane)
        ]
        log.set_lines(lines)
        self._rendered_view = (pane, owner)
        if active is not None:
            active.clear_dirty({"view"})

    def _constraint_rows(self) -> list[Any]:
        operation = self.operation
        if operation is None:
            return []
        return self._chrome_cached(
            "constraint_rows", lambda: self.constraints.in_operation(operation.id)
        )

    def _constraint_lines(self) -> list[str | Text]:
        rows = self._constraint_rows()
        if not rows:
            return [Text(self.translator.t("constraint.empty"), style=self.paint(self._DIM_STYLE))]
        lines: list[str | Text] = [
            Text(
                self.translator.t("constraints.title", count=len(rows)),
                style=self.paint("bold $accent"),
            ),
            Text(self.translator.t("constraints.hint"), style=self.paint(self._DIM_STYLE)),
        ]
        for kind in (ConstraintKind.DENY, ConstraintKind.ALLOW):
            group = [row for row in rows if row.kind is kind]
            if not group:
                continue
            lines.append(
                Text(
                    self.translator.t(f"constraints.{kind.value}"),
                    style=self.paint(
                        "bold $danger" if kind is ConstraintKind.DENY else "bold $success"
                    ),
                )
            )
            for row in group:
                mark, token = ("×", "danger") if kind is ConstraintKind.DENY else ("✓", "success")
                lines.append(
                    Text.assemble(
                        (f"{mark} ", self.paint(token)),
                        entity_span(
                            row.id,
                            "constraint",
                            row.id,
                            base_style=self.paint("$accent-alt"),
                        ),
                        (f"  {row.text}", self.paint("$text")),
                    )
                )
        return lines

    def _view_lines(self, pane: str) -> list[str | Text]:
        if pane == "view-ops":
            return self._ops_lines()
        if pane == "view-bounty":
            return self._bounty_lines()
        if pane == "view-hunt":
            return self._hunt_lines()
        if pane == "view-loot":
            return self._loot_lines()
        if pane == "view-swarm":
            return self._swarm_lines(self.child_runs())
        if pane == "attack-view":
            return self._attack_path_lines()
        if pane == "view-constraints":
            return self._constraint_lines()
        return []

    def _toggle_scope_rule(self, rule: str) -> None:
        """Click on the Scope tab: exclude the rule, or let it back in.

        Excluding removes the include and hides the row from TARGETS; restoring
        is an explicit `/scope add`, not an accidental second click.
        """
        if not rule or self.operation is None:
            return
        scope = self.operation.scope
        if rule in scope.excludes:
            updated = ScopeContract(
                includes=(
                    *scope.includes,
                    *([] if rule in scope.includes else [rule]),
                ),
                excludes=tuple(item for item in scope.excludes if item != rule),
                hosts=scope.hosts,
            )
            note = self.translator.t("scope.rule-back", rule=rule)
        else:
            updated = ScopeContract(
                includes=tuple(item for item in scope.includes if item != rule),
                excludes=tuple(dict.fromkeys((*scope.excludes, rule))),
                hosts=scope.hosts,
            )
            note = self.translator.t("scope.rule-excluded", rule=rule)
        self.operation = self.service.replace_scope(self.operation.id, updated)
        self._forget_covered_refusals(updated)
        if rule in scope.excludes:
            self._scope_event("include", rule, "operator restored it", author="operator")
        else:
            self._scope_event("exclude", rule, "operator excluded it", author="operator")
        self._write_dim(note, process=False)
        self._refresh_chrome()

    def _scope_rule_details(self, rule: str) -> None:
        """Read-only selection: rationale without a destructive default action."""
        if self.operation is None or not rule:
            return
        rationale = self._scope_rationale_detail(rule)
        excluded = rule in self.operation.scope.excludes
        self.push_screen(
            InspectorScreen(
                self.translator,
                rule,
                [
                    (
                        self.translator.t("scope.details-title"),
                        [
                            self.translator.t(
                                "scope.details-state",
                                state=self.translator.t(
                                    "scope.details-excluded"
                                    if excluded
                                    else "scope.details-included"
                                ),
                            ),
                            rationale or self.translator.t("scope.details-operator"),
                        ],
                    )
                ],
                {},
            )
        )

    def _scope_rule_menu(self, rule: str) -> None:
        """Right-click only: explicit exclude/restore, remove or edit actions."""
        if self.operation is None or not rule:
            return
        excluded = rule in self.operation.scope.excludes
        self.push_screen(
            ScopeMenuScreen(
                self.translator,
                rule,
                excluded=excluded,
                rationale=self._scope_rationale_detail(rule),
            ),
            lambda choice: self._on_scope_menu(choice, rule),
        )

    def _on_scope_menu(self, choice: str | None, rule: str) -> None:
        from samurai_ai.tui.screens.scope_menu import EDIT, REMOVE, TOGGLE

        if choice == TOGGLE:
            self._toggle_scope_rule(rule)
        elif choice == REMOVE:
            self._remove_scope_rule(rule)
        elif choice == EDIT:
            self.run_worker(self._edit_scope_rule(rule), exclusive=False)

    def _remove_scope_rule(self, rule: str) -> None:
        """Drop a rule from both includes and excludes, applied at once."""
        if self.operation is None or not rule:
            return
        scope = self.operation.scope
        updated = ScopeContract(
            includes=tuple(item for item in scope.includes if item != rule),
            excludes=tuple(item for item in scope.excludes if item != rule),
            hosts=scope.hosts,
        )
        self.operation = self.service.replace_scope(self.operation.id, updated)
        self._write_dim(self.translator.t("scope.rule-removed", rule=rule), process=False)
        self._refresh_chrome()

    async def _add_scope_rule(self) -> None:
        """Keyboard equivalent of `/scope add`, using the same governed edit path."""
        if self.operation is None:
            return
        answer = await self.push_screen_wait(
            ArgumentScreen(
                self.translator,
                self.translator.t("scope.add-prompt"),
            )
        )
        if self.operation is not None and answer and answer.strip():
            self._scope_edit(add=[answer.strip()])

    async def _edit_scope_rule(self, rule: str) -> None:
        """Rename a scope rule in place, keeping whichever set it was in."""
        answer = await self.push_screen_wait(
            ArgumentScreen(self.translator, self.translator.t("scope.edit-prompt"), initial=rule)
        )
        if self.operation is None or not answer or not answer.strip():
            return
        new = answer.strip()
        if new == rule:
            return
        scope = self.operation.scope
        includes = tuple(dict.fromkeys(new if item == rule else item for item in scope.includes))
        excludes = tuple(dict.fromkeys(new if item == rule else item for item in scope.excludes))
        try:
            updated = ScopeContract(includes=includes, excludes=excludes, hosts=scope.hosts)
        except Exception as exc:  # noqa: BLE001 - shown, not raised
            self._write_line(f"[scope] {exc}")
            return
        self.operation = self.service.replace_scope(self.operation.id, updated)
        self._write_dim(self.translator.t("scope.rule-edited", old=rule, new=new), process=False)
        self._refresh_chrome()

    def _scope_rationale_events(self) -> dict[str, OperationEvent]:
        """Latest include verdict per target; operator restores override agent history."""
        if self.operation is None:
            return {}
        latest: dict[str, OperationEvent] = {}
        for event in self.service.events(self.operation.id):
            if event.event_type != "operation.scope.auto":
                continue
            if event.payload.get("decision") != "include":
                continue
            target = str(event.payload.get("target", "")).lower()
            if target:
                latest[target] = event
        return latest

    def _scope_rationale_detail(self, rule: str) -> str:
        event = self._scope_rationale_events().get(rule.lower())
        if event is None:
            return ""
        payload = event.payload
        author = str(payload.get("author", "agent"))
        ids = [*(payload.get("finding_ids") or []), *(payload.get("artifact_ids") or [])]
        references = ", ".join(ids) if ids else "—"
        timestamp = event.created_at.strftime("%H:%M")
        return (
            f"{self.translator.t('scope.author-' + author)}: "
            f"{payload.get('reason', '')}\n{references}, {timestamp}"
        )

    def _scope_options(self) -> list[Option]:
        """One option per active include rule with its author and rationale."""
        from samurai_ai.tui.killchain import scope_rows
        from samurai_ai.tui.scope_services import compact_service_label

        if self.operation is None:
            return []
        touched = self._successful_run_hosts()
        scope = self.operation.scope
        rationales = self._scope_rationale_events()
        options: list[Option] = []
        for row in scope_rows(scope, touched):
            excluded = row.rule in scope.excludes
            if row.excluded and row.rule in scope.includes:
                continue  # the include row already carries the exclusion mark
            if excluded:
                label = f"+ {row.rule}  {self.translator.t('scope.tab-excluded')}"
            else:
                label = f"{self._glyph('dot') if row.hit else self._glyph('pending')} {row.rule}"
            if row.note:
                label += f"  {row.note}"
            event = rationales.get(row.rule.lower())
            author = str(event.payload.get("author", "agent")) if event else "operator"
            if event is not None and author == "agent":
                ids = [
                    *(event.payload.get("finding_ids") or []),
                    *(event.payload.get("artifact_ids") or []),
                ]
                references = ", ".join(ids) if ids else "—"
                timestamp = event.created_at.strftime("%H:%M")
                reason = str(event.payload.get("reason", ""))
                budget = max(12, 80 - len(label) - len(references) - 18)
                if len(reason) > budget:
                    reason = reason[: max(1, budget - 1)] + "…"
                label += (
                    f"  · {self.translator.t('scope.author-agent')}: "
                    f"{reason} [{references}, {timestamp}]"
                )
            else:
                label += f"  · {self.translator.t('scope.author-operator')}"
            if len(label) > 80:
                label = label[:79] + "…"
            options.append(Option(label, id=row.rule))
        services = self._scope_services()
        if services:
            options.append(
                Option(
                    Text(
                        self.translator.t(
                            "scope.services", count=sum(map(len, services.values()))
                        ),
                        style=self.paint("bold $accent-alt"),
                    ),
                    id="",
                    disabled=True,
                )
            )
            hosts = list(services)
            for host in hosts[:5]:
                label = compact_service_label(host, services[host])
                options.append(
                    Option(
                        Text.assemble(
                            (f"{self._glyph('dot')} ", self.paint("success")),
                            (label, self.paint("$text")),
                        ),
                        id=f"service:{host}",
                    )
                )
            if len(hosts) > 5:
                options.append(
                    Option(
                        Text(
                            self.translator.t("scope.services-more", count=len(hosts) - 5),
                            style=self.paint("$accent"),
                        ),
                        id="service:*",
                    )
                )
        return options

    def _scope_services(self) -> dict[str, list[Any]]:
        operation = self.operation
        if operation is None:
            return {}
        from samurai_ai.tui.scope_services import collect_services

        return self._chrome_cached(
            "scope_services",
            lambda: collect_services(
                self.observations.for_operation(operation.id), operation.scope
            ),
        )

    def _scope_service_details(self, reference: str) -> None:
        grouped = self._scope_services()
        selected = grouped if reference == "*" else {reference: grouped.get(reference, [])}
        sections: list[tuple[str, list[str]]] = []
        for host, services in selected.items():
            lines = [
                f"{item.port}/{item.protocol} · {item.service}"
                + (f" · {item.product}" if item.product else "")
                + (f" {item.version}" if item.version else "")
                + f" · {item.observation_id}"
                for item in services
            ]
            sections.append((host, lines or [self.translator.t("scope.services-empty")]))
        self.push_screen(
            InspectorScreen(
                self.translator,
                self.translator.t("scope.services-title"),
                sections or [(self.translator.t("scope.services-title"), [])],
                {},
            )
        )

    def _render_scope_view(self) -> None:
        listed = self.query_one("#view-scope", OptionList)
        previous_rule = ""
        if listed.highlighted is not None and listed.highlighted < listed.option_count:
            previous_rule = str(listed.get_option_at_index(listed.highlighted).id or "")
        options = self._scope_options()
        listed.clear_options()
        if not options:
            listed.add_option(Option(self.translator.t("scope.tab-empty"), id=""))
            return
        listed.add_options(options)
        rule_ids = [str(option.id or "") for option in options]
        listed.highlighted = rule_ids.index(previous_rule) if previous_rule in rule_ids else 0

    _TASK_COLORS = {
        "done": "success",
        "skipped": "text-dim",
        "in-progress": "warning",
        "blocked": "danger",
    }

    #: stage watchdog: a stage that old with this many steps burned means stall
    _STAGE_STALL_SECONDS = 600
    _STAGE_STALL_STEPS = 20

    def _ops_lines(self) -> list[str | Text]:
        if not self.operation:
            return [
                Text(self.translator.t("status.no-operation"), style=self.paint(self._DIM_STYLE))
            ]
        from samurai_ai.tui.coverage import domain_snapshot
        from samurai_ai.tui.hunt import bar

        plan = self.kernel.get_current_plan(self.operation.id)
        lines: list[str | Text] = [
            Text(self.translator.t("ops.todo"), style=self.paint("bold $accent"))
        ]
        if plan is None or not plan.tasks:
            lines.append(Text(self.translator.t("ops.no-tasks"), style=self.paint(self._DIM_STYLE)))
        else:
            done = sum(
                task.status in (TaskStatus.DONE, TaskStatus.SKIPPED) for task in plan.tasks
            )
            lines.append(
                Text.assemble(
                    (bar(done, len(plan.tasks), 20), self.paint("accent")),
                    (f" {done}/{len(plan.tasks)}", self.paint("bold $text")),
                )
            )
            for task in plan.tasks:
                mark, token = status_mark(task.status.value)
                color = self.paint("$" + token)
                title_style = self.paint(
                    "$success" if task.status is TaskStatus.DONE else "$text"
                )
                lines.append(
                    Text.assemble(
                        (f"{mark} ", color),
                        (f"{task.status.value:<11} ", color),
                        entity_span(task.title, "task", task.id, base_style=title_style),
                    )
                )
                details: list[str] = [f"risk={task.risk_class.value}"]
                if task.depends_on:
                    details.append("deps=" + ",".join(task.depends_on))
                if task.required_artifacts:
                    present = sum(
                        self.kernel.kernel.artifact_exists(
                            self.operation.id, requirement, task_id=task.id
                        )
                        for requirement in task.required_artifacts
                    )
                    details.append(
                        f"artifacts={present}/{len(task.required_artifacts)} "
                        + ",".join(task.required_artifacts)
                    )
                lines.append(Text("  " + " · ".join(details), style=self.paint(self._DIM_STYLE)))
                if task.description:
                    lines.append(Text(f"  {task.description}", style=self.paint(self._DIM_STYLE)))
        if plan is not None and plan.gates:
            lines.append(Text(self.translator.t("ops.gates"), style=self.paint("bold $accent")))
            for gate in plan.gates:
                passed = gate.status.value == "passed"
                color = self.paint("$success" if passed else "$text-faint")
                lines.append(
                    Text.assemble(
                        ("✓ " if passed else "○ ", color),
                        entity_span(f"{gate.id} · {gate.name}", "gate", gate.id, base_style=color),
                        (f" [{gate.status.value}]", color),
                    )
                )
        snapshot = domain_snapshot(self)
        if snapshot is not None and snapshot.total:
            lines.append(Text(self.translator.t("ops.coverage"), style=self.paint("bold $accent")))
            lines.append(
                Text.assemble(
                    (bar(snapshot.covered, snapshot.total, 20), self.paint("accent")),
                    (f" {snapshot.covered}/{snapshot.total}", self.paint("bold $text")),
                )
            )
            unresolved = [
                item for item in snapshot.items if item.applicable and not item.closed
            ]
            for item in unresolved[:8]:
                target = item.node.label
                if len(target) > 44:
                    target = target[:43] + "…"
                reason = item.reason or item.blocker
                suffix = f" — {reason[:36]}…" if len(reason) > 36 else f" — {reason}"
                if not reason:
                    suffix = ""
                target_text = (
                    entity_span(
                        target,
                        "node",
                        item.linked_intent_ids[0],
                        base_style=self.paint("$text"),
                    )
                    if item.linked_intent_ids
                    else Text(target)
                )
                mark, token = status_mark(item.state.value)
                lines.append(
                    Text.assemble(
                        (f"  {mark} ", self.paint(token)),
                        target_text,
                        (
                            f" · {item.rule.id} · {item.state.value}{suffix}",
                            self.paint(self._DIM_STYLE),
                        ),
                    )
                )
            if len(unresolved) > 8:
                lines.append(
                    Text(
                        self.translator.t("ops.coverage-more", count=len(unresolved) - 8),
                        style=self.paint(self._DIM_STYLE),
                    )
                )
        return lines

    def _bounty_lines(self) -> list[str | Text]:
        if not self.operation:
            return [
                Text(self.translator.t("status.no-operation"), style=self.paint(self._DIM_STYLE))
            ]
        lines: list[str | Text] = []
        assets = self.playbooks.list_assets(self.operation.id)
        lines.append(
            Text(
                self.translator.t("bounty.assets", count=len(assets)),
                style=self.paint("bold $risk-low"),
            )
        )
        for entry in assets[:10]:
            lines.append(
                Text(
                    f"  {entry.kind.value} | {entry.value} | {entry.source}",
                    style=self.paint("$text-dim"),
                )
            )
        lines.append(
            Text(self.translator.t("bounty.findings"), style=self.paint("bold $accent-alt"))
        )
        return lines + self._finding_lines()

    def _loot_lines(self) -> list[str | Text]:
        """The Loot tab: findings, captured credentials and flags in one place."""
        if not self.operation:
            return [
                Text(self.translator.t("status.no-operation"), style=self.paint(self._DIM_STYLE))
            ]
        lines: list[str | Text] = [
            Text(self.translator.t("loot.findings"), style=self.paint("bold $accent-alt")),
            Text(self.translator.t("loot.interaction"), style=self.paint(self._DIM_STYLE)),
        ]
        lines.extend(self._finding_lines())
        lines.append(Text(self.translator.t("loot.creds"), style=self.paint("bold $accent")))
        creds = [
            meta
            for meta in self.vault.list_metadata(self.operation.id)
            if not self._is_service_key(meta.name)
        ]
        if not creds:
            lines.append(
                Text(self.translator.t("loot.no-creds"), style=self.paint(self._DIM_STYLE))
            )
        for meta in creds:
            used = f" · {self.translator.t('loot.used')}" if self._secret_used(meta.name) else ""
            lines.append(
                Text.assemble(
                    ("[secret] ", self.paint("text-faint")),
                    entity_span(
                        meta.name, "secret", meta.name, base_style=self.paint("bold $text")
                    ),
                    (f" | {meta.created_at.strftime('%H:%M')}{used}", self.paint("$text-dim")),
                )
            )
        lines.append(Text(self.translator.t("loot.flags"), style=self.paint("bold $accent")))
        flags = self.ctf.list_flags(self.operation.id)
        if not flags:
            lines.append(
                Text(self.translator.t("loot.no-flags"), style=self.paint(self._DIM_STYLE))
            )
        for flag in flags:
            lines.append(
                Text.assemble(
                    ("[flag] ", self.paint("success")),
                    entity_span(flag.value, "flag", flag.id, base_style=self.paint("bold $text")),
                    (f" | {flag.created_at.strftime('%H:%M')}", self.paint("$text-dim")),
                )
            )
        return lines

    # --- slash-command suggestions -------------------------------------

    def _command_specs(self) -> list[tuple[str, str]]:
        specs: list[tuple[str, str]] = []
        for line in self.translator.help_lines():
            if not line.startswith("/"):
                continue
            name, _, description = line.partition(" ")
            specs.append((name, description.strip()))
        return specs

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "command-input":
            self._update_suggestions()

    def _update_suggestions(self) -> None:
        value = self.query_one("#command-input", Input).value
        popup = self.query_one("#command-suggestions", OptionList)
        matches: list[tuple[str, str]] = []
        if value.startswith("/") and " " not in value:
            matches = [
                (name, description)
                for name, description in self._command_specs()
                if name.startswith(value) and name != value
            ]
        if not matches:
            popup.display = False
            return
        popup.clear_options()
        popup.add_options(
            Option(f"{name}  {description}", id=name) for name, description in matches
        )
        popup.highlighted = 0
        popup.display = True

    def _suggestions_popup(self) -> OptionList:
        return self.query_one("#command-suggestions", OptionList)

    def suggestions_step(self, direction: int) -> bool:
        popup = self._suggestions_popup()
        if not popup.display or popup.option_count == 0:
            return False
        current = popup.highlighted or 0
        popup.highlighted = (current + direction) % popup.option_count
        return True

    def accept_suggestion(self) -> None:
        popup = self._suggestions_popup()
        if not popup.display or popup.highlighted is None:
            return
        option = popup.get_option_at_index(popup.highlighted)
        command_input = self.query_one("#command-input", Input)
        command_input.value = str(option.id or "")
        command_input.cursor_position = len(command_input.value)
        popup.display = False
        command_input.focus()

    def close_suggestions(self) -> None:
        popup = self._suggestions_popup()
        if popup.display:
            popup.display = False

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option is None:
            return
        if event.option_list.id == "view-scope":
            selected = str(event.option.id or "")
            if selected.startswith("service:"):
                self._scope_service_details(selected.removeprefix("service:"))
            else:
                self._scope_rule_details(selected)
            return
        if event.option_list.id != "command-suggestions":
            return
        command_input = self.query_one("#command-input", Input)
        command_input.value = str(event.option.id or "")
        command_input.cursor_position = len(command_input.value)
        self._suggestions_popup().display = False
        command_input.focus()

    # --- directory trust & yolo -----------------------------------------

    def _remember_project_operation(self, directory: str, operation_id: str) -> None:
        self.settings.set_value(f"tui.project.last.{directory}", operation_id)

    def _remember_project(self, directory: str) -> None:
        """Track a working directory as a project, newest last."""
        known = [p for p in self._projects if p != directory]
        self._projects = [*known, directory][-20:]
        self.settings.set_value("tui.projects", json.dumps(self._projects))

    def _known_projects(self) -> list[str]:
        raw = self.settings.get_value("tui.projects") or "[]"
        try:
            value = json.loads(raw)
        except ValueError:
            value = []
        listed = [str(item) for item in value] if isinstance(value, list) else []
        for directory in self._stored_trusted_dirs():
            if directory not in listed:
                listed.append(directory)
        return [d for d in listed if Path(d).is_dir()]

    def _load_recent_operation_tabs(self) -> None:
        """Show recent work without resuming it or mounting every runtime."""
        for operation in list(reversed(self.service.list_all()))[:8]:
            if operation.id not in self._open_tabs:
                self._open_tabs.append(operation.id)
            if operation.id not in self._operation_tab_cache:
                self._operation_tab_cache[operation.id] = _OperationTabCache(
                    name=operation.name or operation.id
                )

    def _stored_trusted_dirs(self) -> list[str]:
        if self._stored_trusted_cache is not None:
            return list(self._stored_trusted_cache)
        raw = self.settings.get_value("tui.trusted_dirs") or "[]"
        try:
            value = json.loads(raw)
        except ValueError:
            value = []
        listed = [str(item) for item in value] if isinstance(value, list) else []
        self._stored_trusted_cache = listed
        return list(listed)

    def _allowed_roots(self) -> tuple[str, ...]:
        """The trusted filesystem boundary a shell command may write under.

        The working directory plus every trusted directory (stored or this
        session). A write to an absolute path outside all of these is confined
        by ``decide`` (Layer 1) and by the bwrap sandbox (Layer 2) — the
        filesystem counterpart of the network scope.
        """
        roots = [
            str(self._cwd),
            *self._stored_trusted_dirs(),
            *sorted(self._session_trusted),
            "/tmp",
            "/var/tmp",
        ]
        return tuple(dict.fromkeys(roots))

    def _sandbox_mode(self) -> str:
        """Host-shell confinement profile from settings: off | write | strict."""
        value = (self.settings.get_value("tui.sandbox") or "write").strip().lower()
        return value if value in ("off", "write", "strict") else "write"

    def _sandbox_policy(self) -> tuple[str, tuple[str, ...]]:
        """What the execution service hands the host shell before each run."""
        return self._sandbox_mode(), self._allowed_roots()

    def _cycle_sandbox(self) -> None:
        """`/sandbox`: cycle host-shell confinement off -> write -> strict."""
        from samurai_ai.execution.native_sandbox import bwrap_available

        order = ("off", "write", "strict")
        nxt = order[(order.index(self._sandbox_mode()) + 1) % len(order)]
        self.settings.set_value("tui.sandbox", nxt)
        if nxt != "off" and not bwrap_available():
            self._write_line("[sandbox] " + self.translator.t("sandbox.unavailable", mode=nxt))
        else:
            self._write_line("[sandbox] " + self.translator.t("sandbox.mode", mode=nxt))
        self._refresh_chrome()

    @property
    def _permission_mode(self) -> PermissionMode:
        if self._permission_mode_cache is not None:
            return self._permission_mode_cache
        stored = self.settings.get_value(_PERMISSION_MODE_KEY)
        if stored is None:
            # Older sessions only recorded the yolo flag.
            legacy = PermissionMode.YOLO if self._legacy_yolo else PermissionMode.ASK
            self._permission_mode_cache = legacy
            return legacy
        mode = parse_mode(stored, PermissionMode.ASK)
        self._permission_mode_cache = mode
        return mode

    @property
    def _legacy_yolo(self) -> bool:
        return self.settings.get_value(_YOLO_LEGACY_KEY) == "1"

    @property
    def _yolo(self) -> bool:
        """True when OS commands run without a prompt (yolo or never)."""
        return not self._permission_mode.prompts_for_tools

    def _set_permission_mode(self, mode: PermissionMode) -> None:
        previous = self._permission_mode
        self._permission_mode_cache = mode
        self.settings.set_value(_PERMISSION_MODE_KEY, mode.value)
        # keep the legacy flag in step so older readers stay truthful
        self.settings.set_value(_YOLO_LEGACY_KEY, "0" if mode is PermissionMode.ASK else "1")
        self._write_line("[status] " + self.translator.t(f"permission.mode.{mode.value}"))
        self._record_permission_mode(previous, mode)
        if self._chat_history and (
            previous.allows_operator_questions != mode.allows_operator_questions
        ):
            # the prompt carries the autonomy hint, so it has to keep up
            self._chat_history[0] = Message(role="system", content=self._chat_system_prompt())
        self._refresh_chrome()

    def _record_permission_mode(self, previous: PermissionMode, mode: PermissionMode) -> None:
        """The mode change is operator state, so it belongs in the journal."""
        operation = self.operation
        if operation is None or previous is mode:
            return
        self.service.repository.append_event(
            OperationEvent(
                operation_id=operation.id,
                event_type="operator.permission_mode",
                payload={"from": previous.value, "to": mode.value},
            )
        )

    def _cycle_permission_mode(self) -> None:
        self._set_permission_mode(next_mode(self._permission_mode))

    def _handle_goal_command(self, argument: str) -> None:
        operation = self.operation
        if operation is None:
            self._write_line("[goal] " + self.translator.t("goal.no-operation"))
            return
        head, _, rest = argument.partition(" ")
        rest = rest.strip()
        try:
            match head:
                case "" | "status":
                    self._show_goal()
                case "pause":
                    self.goals.pause(self._current_goal_id())
                    self._show_goal()
                case "resume":
                    self.goals.resume(self._current_goal_id())
                    self._show_goal()
                case "cancel":
                    self.goals.cancel(self._current_goal_id())
                    self._show_goal()
                case "complete":
                    self._completion_policy().complete_goal(operation.id)
                    self._show_goal()
                case "extend":
                    parts = rest.split()
                    try:
                        steps = int(parts[0]) if parts else 40
                        seconds = int(parts[1]) if len(parts) > 1 else 1800
                    except ValueError:
                        self._write_line("[goal] usage: /goal extend [steps] [seconds]")
                        return
                    self.goals.extend(self._current_goal_id(), steps=steps, seconds=seconds)
                    self._show_goal()
                case "hard":
                    # the one ceiling progress cannot buy past; 0 lifts it
                    parts = rest.split()
                    try:
                        steps = int(parts[0]) if parts else 0
                        seconds = int(parts[1]) if len(parts) > 1 else 0
                    except ValueError:
                        self._write_line("[goal] usage: /goal hard [steps] [seconds]")
                        return
                    goal = self.goals.set_ceiling(
                        self._current_goal_id(),
                        steps=steps or None,
                        seconds=seconds or None,
                    )
                    self._write_dim(
                        self.translator.t(
                            "goal.ceiling",
                            steps=goal.hard_steps or "-",
                            seconds=goal.hard_seconds or "-",
                        )
                    )
                    self._show_goal()
                case "next":
                    if not rest:
                        self._write_line("[goal] " + self.translator.t("goal.need-text"))
                        return
                    self.goals.create(operation.id, rest, queue=True)
                    self._show_goal()
                case _:
                    self.goals.create(operation.id, argument)
                    self._show_goal()
        except (GoalError, LookupError) as exc:
            self._write_line(f"[goal] {exc}")
        self._refresh_chrome()

    def _finalize_command(self, argument: str) -> None:
        """Show or resume the process-free operator finalization boundary."""
        if self.operation is None:
            self._write_line("[goal] " + self.translator.t("status.no-operation"))
            return
        if argument.strip() == "resume":
            goal = self._current_goal()
            if goal is None or goal.block_reason not in (
                BlockReason.FINALIZATION_REQUIRED.value,
                BlockReason.CHECKPOINT.value,
            ):
                self._write_dim(self.translator.t("finalize.not-waiting"))
                return
            if self._chat_busy:
                self._write_dim(self.translator.t("finalize.busy"))
                return
            self.goals.resume_finalization(goal.id)
            self._start_chat(self.translator.t("finalize.prompt"))
            return
        goal = self._current_goal()
        if goal is not None and goal.block_code:
            self._write_dim(
                self.translator.t(
                    "chat.finalization-detail",
                    code=goal.block_code,
                    recovery=goal.recovery,
                ),
                process=False,
            )
        snapshot = self._finalization_service().snapshot(self.operation.id)
        eligible = ", ".join(snapshot.eligible_fact_ids) or "-"
        unresolved = ", ".join(snapshot.unresolved_ids) or "-"
        self._write_dim(self.translator.t("finalize.facts", ids=eligible), process=False)
        self._write_dim(
            self.translator.t(
                "finalize.blockers",
                ids=unresolved,
                runs=len(snapshot.pending_execution),
                approvals=len(snapshot.pending_approvals),
            ),
            process=False,
        )
        if snapshot.missing_proof:
            self._write_dim(
                self.translator.t("finalize.proof", missing="; ".join(snapshot.missing_proof)),
                process=False,
            )
        self._write_dim(
            self.translator.t(
                "finalize.ready" if snapshot.ready_to_complete else "finalize.waiting"
            ),
            process=False,
        )

    def _current_goal_id(self) -> str:
        goal = self._current_goal()
        if goal is None:
            raise LookupError(self.translator.t("goal.none"))
        return goal.id

    def _show_goal(self) -> None:
        goal = self._current_goal()
        if goal is None:
            self._write_line("[goal] " + self.translator.t("goal.none"))
        else:
            self._write_line(
                f"[goal] {goal.state.value} | {goal.objective} | "
                f"steps {goal.spent_steps}/{goal.budget_steps} "
                f"time {goal.spent_seconds}/{goal.budget_seconds}s"
                + (f" | {goal.block_reason}" if goal.block_reason else "")
            )
        if self.operation is None:
            return
        for queued in self.goals.list(self.operation.id):
            if queued.state.value == "queued":
                self._write_line(f"[goal] queued: {queued.objective}")

    _COMPACT_KEEP = 8
    _COMPACT_MAX_CHARS = 2000

    @staticmethod
    def _is_turn_payload(message: Message) -> bool:
        """True for messages the agent loop appended around an operator turn."""
        if message.role != "user":
            return True
        # the same convention as is_operator_turn: harness notes open with a
        # bracket or a tag, an operator's own text practically never does
        return str(message.content).lstrip().startswith(("[", "<"))

    @staticmethod
    def _is_persisted(message: Message) -> bool:
        """Whether this in-memory message has a row in the stored transcript.

        A pure call turn and a compaction brief live only in memory; counting
        them when trimming the store would delete older, unrelated rows.
        """
        if message.role == "assistant" and message.tool_calls and not message.content.strip():
            return False
        return not message.content.startswith(COMPACTED_MARK)

    def _rewind_turns(self, argument: str = "") -> None:
        """Go back ``n`` operator turns, keeping a note of the abandoned branch.

        Unlike /undo, the model is told what the dropped turns asked and which
        calls they already made, so it does not walk the same dead end again.
        """
        if self._chat_busy:
            self._write_dim(self.translator.t("chat.rewind-busy"))
            return
        try:
            turns = int(argument.strip() or "1")
        except ValueError:
            turns = 0
        if turns < 1:
            self._write_dim(self.translator.t("chat.rewind-usage"))
            return
        starts = [
            index
            for index, message in enumerate(self._chat_history)
            if index > 0 and is_operator_turn(message)
        ]
        if len(starts) < turns:
            self._write_dim(self.translator.t("chat.rewind-short", available=len(starts)))
            return
        cut = starts[-turns]
        abandoned = self._chat_history[cut:]
        self._chat_history = self._chat_history[:cut]
        self._expandable.clear()
        if self.operation is not None:
            self.chat_history.drop_last(
                self.operation.id, sum(self._is_persisted(m) for m in abandoned)
            )
        self._remember(build_branch_note(abandoned, turns))
        self._write_dim(self.translator.t("chat.rewound", turns=turns, count=len(abandoned)))
        if self.operation is not None:
            self.service.repository.append_event(
                OperationEvent(
                    operation_id=self.operation.id,
                    event_type="chat.rewind",
                    payload={"turns": turns, "dropped": len(abandoned)},
                )
            )

    def _undo_last_turn(self) -> None:
        """Drop the last operator turn and everything the loop appended to it."""
        if len(self._chat_history) <= 1 or self._chat_busy:
            self._write_dim(self.translator.t("chat.undo-empty"))
            return
        dropped = 0
        while len(self._chat_history) > 1 and self._is_turn_payload(self._chat_history[-1]):
            dropped += self._is_persisted(self._chat_history.pop())
        if len(self._chat_history) > 1:
            dropped += self._is_persisted(self._chat_history.pop())
        self._expandable.clear()
        self._write_dim(self.translator.t("chat.undone"))
        if self.operation is not None:
            self.chat_history.drop_last(self.operation.id, dropped)
            self.service.repository.append_event(
                OperationEvent(
                    operation_id=self.operation.id,
                    event_type="chat.undo",
                    payload={"remaining": len(self._chat_history)},
                )
            )

    async def _compact_history(self) -> None:
        """Fold the oldest part of the conversation into one bounded brief."""
        if self._chat_busy:
            self._write_dim(self.translator.t("chat.compact-busy"))
            return
        cut = pair_safe_start(
            self._chat_history, max(1, len(self._chat_history) - self._COMPACT_KEEP)
        )
        older = self._chat_history[1:cut]
        if not older:
            self._write_dim(self.translator.t("chat.compact-skip"))
            return
        model_id = self.models.default_model()
        if model_id is None:
            self._write_line("[error] " + self.translator.t("chat.no-model"))
            return
        digest = await self._summarize(older)
        if digest is None:
            return
        self._apply_fold(self.operation.id if self.operation else "", cut, digest, reason="manual")

    async def _summarize(self, messages: list[Message]) -> str | None:
        model_id = self.models.default_model()
        if model_id is None:
            self._write_line("[error] " + self.translator.t("chat.no-model"))
            return None
        prompt = Message(
            role="user",
            content=self.translator.t("chat.compact-prompt"),
        )
        # the request helper sends whatever sits in the history, so point it at
        # the slice being folded while the summary call runs
        saved = self._chat_history
        self._chat_history = [*messages, prompt]
        reasoning = (
            self.settings.get_value(f"model.reasoning_effort.{model_id}")
            or self.models.default_reasoning_effort()
        )
        try:
            response = await self._request_chat_completion(
                self.operation.id if self.operation else "", model_id, reasoning, ()
            )
        finally:
            self._chat_history = saved
        if response is None:
            return None
        digest = response.text.strip()
        if not digest:
            self._write_dim(self.translator.t("chat.compact-skip"))
            return None
        return digest[: self._COMPACT_MAX_CHARS]

    def _drain_steering(self) -> None:
        """Fold injected messages into the turn before the next model request."""
        while self._steer_queue:
            steered = self._steer_queue.pop(0)
            self._chat_history.append(Message(role="user", content=steered.text))
        self._refresh_queue_bar()

    def _count_goal_step(self) -> TerminalReason | None:
        """One model request against the active goal; exhaustion buys, never stops.

        A spent tranche refills itself on the spot (progress or counted grace);
        only a run the grace could not move returns a stall verdict, and only
        the operator's ceiling sends the goal down the closing path.
        """
        goal = self._current_goal()
        if goal is None or goal.state.value != "active":
            return None
        updated = self.goals.record_step(goal.id)
        if updated.exhausted:
            return self._auto_checkpoint(updated)
        return None

    def _tool_is_read_only(self, tool_id: str) -> bool:
        try:
            return bool(self.execution.registry.get(tool_id).definition.read_only)
        except Exception:  # noqa: BLE001 - unknown tool is not read-only
            return False

    def _reusable_approval(self, tool_id: str) -> bool:
        """A tool already approved for this operation needs no second prompt."""
        operation = self.operation
        if operation is None:
            return False
        action = f"tool.run {tool_id}"
        return any(
            approval.action == action and approval.task_id is None
            for approval in self.kernel.kernel.list_approvals(
                operation.id, status=ApprovalStatus.APPROVED
            )
        )

    def _directory_trusted(self) -> bool:
        if self._yolo:
            return True
        if self._dir_trusted is False:
            return False
        cwd = str(self._cwd)
        return cwd in self._session_trusted or cwd in self._stored_trusted_dirs()

    #: files in cwd that can steer what the agent runs — a flag on the trust gate
    _TRUST_WARNING_FILES = ("plugin.json", "samurai.toml", "samurai.json", ".samurai")

    def _trust_warning_files(self) -> list[str]:
        """Agent-config files present in cwd, named so the operator can look."""
        return [name for name in self._TRUST_WARNING_FILES if (self._cwd / name).exists()]

    def _prompt_trust_on_start(self) -> None:
        """Confirm the launch directory before the first tool runs.

        The lazy prompt only fires when a command first leaves cwd; a launch in
        an untrusted directory should ask up front (as Claude Code's workspace
        trust does), and flag any agent-config in the folder that could change
        what runs. yolo governs approvals, not this: the directory is its own
        gate, so the stored/session trust lists decide, not ``_directory_trusted``.
        """
        cwd = str(self._cwd)
        if cwd in self._session_trusted or cwd in self._stored_trusted_dirs():
            self._dir_trusted = True
            return
        warned = self._trust_warning_files()
        warning = (
            self.translator.t("trust.manifest-warning", files=", ".join(warned)) if warned else None
        )
        self.push_screen(
            TrustDirectoryScreen(self.translator, cwd, warning=warning),
            self._on_trust_chosen,
        )

    def _maybe_prompt_trust(self, force: bool = False) -> None:
        if not force and self._directory_trusted():
            self._dir_trusted = True
            return
        self.push_screen(
            TrustDirectoryScreen(self.translator, str(self._cwd)),
            self._on_trust_chosen,
        )

    def _on_trust_chosen(self, choice: str | None) -> None:
        cwd = str(self._cwd)
        if choice == "always":
            trusted = self._stored_trusted_dirs()
            if cwd not in trusted:
                trusted.append(cwd)
                self._stored_trusted_cache = list(trusted)
                self.settings.set_value("tui.trusted_dirs", json.dumps(trusted))
            self._session_trusted.add(cwd)
            self._dir_trusted = True
            self._write_line("[allow] " + self.translator.t("trust.granted", path=cwd))
        elif choice == "session":
            self._session_trusted.add(cwd)
            self._dir_trusted = True
            self._write_line("[allow] " + self.translator.t("trust.granted", path=cwd))
        else:
            self._dir_trusted = False
            self._write_line("[deny] " + self.translator.t("trust.denied", path=cwd))
        self._refresh_chrome()
        self.restore_focus()

    def _toggle_yolo(self) -> None:
        target = (
            PermissionMode.ASK
            if self._permission_mode is PermissionMode.YOLO
            else PermissionMode.YOLO
        )
        self._set_permission_mode(target)

    def _apply_mouse(self) -> None:
        driver = self._driver
        if driver is None:
            return
        enable = getattr(driver, "_enable_mouse_support", None)
        disable = getattr(driver, "_disable_mouse_support", None)
        if enable is None or disable is None:
            return
        if self.settings.get_value("tui.mouse") == "0":
            disable()
        else:
            enable()

    def _toggle_mouse(self) -> None:
        enabled = self.settings.get_value("tui.mouse") == "0"
        self.settings.set_value("tui.mouse", "1" if enabled else "0")
        self._apply_mouse()
        self._write_dim(self.translator.t("mouse.enabled" if enabled else "mouse.disabled"))

    def _actor(self) -> str:
        """Who signs the action: the signed-in subject, or `operator` locally."""
        try:
            return str(self.access.current().label)
        except AccessError:
            return "operator"

    def _require_path(self, path: str) -> bool:
        """Gate a board action that is not a slash command."""
        try:
            self.access.require(path)
        except AccessError as exc:
            self._write_line(f"[access] {exc}")
            return False
        return True

    def _handle_login_command(self, argument: str) -> None:
        """`/login` prints the code, `/login configure <issuer> <client_id>` sets it up."""

        async def run() -> None:
            from samurai_ai.tui.screens import ArgumentScreen

            if argument.startswith("configure"):
                parts = argument.split()
                issuer = parts[1] if len(parts) > 1 else ""
                client = parts[2] if len(parts) > 2 else ""
                if not issuer or not client:
                    issuer = (
                        await self.push_screen_wait(
                            ArgumentScreen(self.translator, self.translator.t("auth.issuer"))
                        )
                        or ""
                    )
                    client = (
                        await self.push_screen_wait(
                            ArgumentScreen(self.translator, self.translator.t("auth.client"))
                        )
                        or ""
                    )
                try:
                    self.access.configure(issuer, client)
                except AccessError as exc:
                    self._write_line(f"[auth] {exc}")
                    return
                self._write_dim(self.translator.t("auth.configured", issuer=issuer))
                return
            try:
                code = self.access.begin()
            except AccessError as exc:
                self._write_line(f"[auth] {exc}")
                return
            self._write_line(
                self.translator.t("auth.code", code=code.user_code, url=code.verification_uri)
            )
            try:
                session = await asyncio.to_thread(self.access.complete, code)
            except AccessError as exc:
                self._write_line(f"[auth] {exc}")
                return
            self._write_dim(
                self.translator.t(
                    "auth.signed-in", who=session.principal.label, role=session.principal.role.value
                )
            )
            self._refresh_chrome()

        self.run_worker(run())

    def _handle_whoami_command(self, argument: str) -> None:
        try:
            principal = self.access.current()
        except AccessError as exc:
            self._write_line(f"[auth] {exc}")
            return
        self._write_line(
            self.translator.t("auth.whoami", who=principal.label, role=principal.role.value)
        )

    def _handle_logout_command(self, argument: str) -> None:
        ended = self.access.logout()
        self._write_dim(self.translator.t("auth.signed-out" if ended else "auth.no-session"))
        self._refresh_chrome()

    def _handle_team_command(self, argument: str) -> None:
        """`/team` lists; `add|rm|transfer|note` change."""
        if self.operation is None:
            self._write_line("[error] " + self.translator.t("palette.no-operation"))
            return
        parts = argument.split(maxsplit=3)
        action = parts[0] if parts else ""
        try:
            actor = self.access.current()
            if action == "add" and len(parts) >= 2:
                level = (
                    OperationLevel.VIEWER
                    if len(parts) > 2 and parts[2] == "viewer"
                    else (OperationLevel.MEMBER)
                )
                member = self.team.add_member(self.operation.id, parts[1], level=level, actor=actor)
                self._write_dim(
                    self.translator.t("team.added", who=member.label, level=member.level.value)
                )
                return
            if action == "rm" and len(parts) >= 2:
                self.team.remove_member(self.operation.id, parts[1], actor=actor)
                self._write_dim(self.translator.t("team.removed", who=parts[1]))
                return
            if action == "transfer" and len(parts) >= 2:
                self.team.transfer(self.operation.id, parts[1], actor=actor)
                self._write_dim(self.translator.t("team.transferred", who=parts[1]))
                return
            if action == "note" and len(parts) >= 4:
                note = self.team.note(
                    self.operation.id,
                    NoteTarget(parts[1]),
                    parts[2],
                    parts[3],
                    actor=actor,
                )
                self._write_dim(self.translator.t("team.noted", id=note.id))
                return
            self.team.assert_visible(self.operation.id, actor)
        except (AccessError, TeamworkError, ValueError) as exc:
            self._write_line(f"[team] {exc}")
            return
        owner = self.team.owner(self.operation.id)
        self._write_line(self.translator.t("team.owner", who=owner or "-"))
        for member in self.team.members(self.operation.id):
            self._write_line(f"[team] {member.label or member.subject} · {member.level.value}")

    def _handle_role_command(self, argument: str) -> None:
        parts = argument.split()
        try:
            if parts and parts[0] == "map" and len(parts) >= 3:
                self.access.map_role(parts[1], Role(parts[2]))
                self._write_dim(self.translator.t("auth.mapped", claim=parts[1], role=parts[2]))
                return
            if parts and parts[0] == "rm" and len(parts) >= 2:
                self.access.access.remove_mapping(parts[1])
                self._write_dim(self.translator.t("auth.unmapped", claim=parts[1]))
                return
        except (AccessError, ValueError) as exc:
            self._write_line(f"[role] {exc}")
            return
        mappings = self.access.access.list_mappings()
        if not mappings:
            self._write_dim(self.translator.t("auth.no-mappings"))
            return
        for claim, role in mappings:
            self._write_line(f"[role] {claim} -> {role.value}")

    def _handle_command(self, command: str) -> None:
        if command.startswith("/find "):
            term = command[6:].strip()
            self._journal_term = term
            self._journal_match = -1
            if term:
                self._walk_journal(1)
            return
        if command.startswith("!"):
            self._shell_mode(command[1:].strip())
            return
        name, _, argument = command.partition(" ")
        spec = find_command(name)
        if spec is None:
            if name.startswith("/"):
                self._write_line("[error] " + self.translator.t("error.unknown-command", name=name))
            elif self._chat_busy:
                # a turn is in flight: queue instead of forking a second worker
                # on the same journal, context and operation
                self.enqueue_turn_text(command)
            else:
                self._start_chat(command)
            return
        self._run_command(spec, argument.strip())

    async def invoke_command(self, spec: CommandSpec) -> None:
        """Run a registry action from the palette, asking for its argument."""
        argument = ""
        if spec.takes_argument and spec.prompt_key:
            answer = await self.push_screen_wait(
                ArgumentScreen(self.translator, self.translator.t(spec.prompt_key))
            )
            if answer is None:
                return
            argument = answer
        self._run_command(spec, argument)

    def _record_command_usage(self, name: str) -> None:
        """Shared slash/palette usage, separate from deduplicated shell history."""
        self._command_recent = [name, *(item for item in self._command_recent if item != name)][:20]
        self._command_frequency[name] = self._command_frequency.get(name, 0) + 1
        self.settings.set_value(
            "tui.command_usage",
            json.dumps({"recent": self._command_recent, "counts": self._command_frequency}),
        )

    def _run_command(self, spec: CommandSpec, argument: str) -> None:
        if spec.needs_operation and self.operation is None:
            self._write_line("[error] " + self.translator.t("palette.no-operation"))
            return
        if spec.name not in _OPEN_COMMANDS:
            try:
                self.access.require(command_path(spec))
            except AccessError as exc:
                self._write_line(f"[access] {exc}")
                return
        self._record_command_usage(spec.name)
        handler = getattr(self, spec.handler)
        handler(argument) if spec.takes_argument else handler()

    def action_inspect_last_run(self) -> None:
        if self.operation is None:
            self._write_line("[error] " + self.translator.t("palette.no-operation"))
            return
        runs = self.execution.list_runs(self.operation.id)
        if not runs:
            self._write_line(self.translator.t("inspector.no-runs"))
            return
        self._show_inspector(runs[-1].id)

    def _show_inspector(self, run_id: str) -> None:
        """Open the run inspector, or say which run is missing."""
        try:
            run = self.execution.get_run(run_id.strip())
        except Exception:  # noqa: BLE001 - unknown id is a message, not a crash
            self._write_line(self.translator.t("inspector.unknown-run", run=run_id))
            return
        adapter = self.execution.registry.get(run.tool_id, run.tool_version)
        definition = adapter.definition
        sections = self._inspector_sections(run, definition)
        command = self._run_command_text(run)
        actions: dict[str, object] = {}
        if command:
            actions["c"] = lambda: self._copy_text(
                command, self.translator.t("inspector.copy-command")
            )
            actions["r"] = lambda: self._start_shell_mode(command)
        self.push_screen(
            InspectorScreen(
                self.translator,
                self.translator.t(
                    "inspector.title",
                    run=run.id,
                    tool=definition.id,
                    version=definition.version,
                ),
                sections,
                actions,  # type: ignore[arg-type]
            )
        )

    # -- drill-down ----------------------------------------------------------

    def action_inspect(self, kind: str, ref: str) -> None:
        """A clicked entity link: an inline summary first, Enter goes deeper."""
        if kind == "phase":
            self._open_phase_board(ref)
            return
        if kind == "agent":
            self._show_session_detail(ref)
            return
        if kind in {"secret", "flag"}:
            self._inspect_full(kind, ref)
            return
        summary = self._inspect_summary(kind, ref)
        if summary is None:
            self._write_dim(self.translator.t("inspect.unknown", kind=kind, ref=ref))
            return
        title, lines = summary
        text = Text(title, style=self.paint("bold accent"))
        for line in lines:
            text.append(f"\n  {line}")
        text.append("\n")
        text.append_text(
            entity_span(
                self.translator.t("inspect.more"), kind, ref, base_style=self.paint("accent")
            )
        )
        # the "more" link jumps straight to the full screen

        self.query_one("#journal", BlockJournal).add_block(InspectSummaryBlock(text, kind, ref))

    def action_inspect_full(self, kind: str, ref: str) -> None:
        self._inspect_full(kind, ref)

    def _inspect_summary(self, kind: str, ref: str) -> tuple[str, list[str]] | None:
        """Two or three lines about the entity, or None when it is unknown."""
        try:
            if kind == "run":
                run = self.execution.get_run(ref)
                return (
                    self.translator.t("inspect.run", run=run.id, tool=run.tool_id),
                    [
                        self.translator.t(
                            "inspect.run-line",
                            status=run.status.value,
                            code=run.exit_code,
                            when=run.created_at.strftime("%H:%M:%S"),
                        ),
                    ],
                )
            if kind == "task":
                task = self._find_task(ref)
                if task is None:
                    return None
                return (
                    f"{task.id} · {task.title}",
                    [
                        self.translator.t(
                            "inspect.task-line",
                            status=task.status.value,
                            risk=task.risk_class.value,
                            deps=len(task.depends_on),
                        )
                    ],
                )
            if kind == "node":
                node = self.graph.get(ref)
                return (
                    f"{node.id} · {node.text()}",
                    [
                        f"state={node.state.value}",
                        f"facts={len(self.graph.facts_of(node.id))}",
                    ],
                )
            if kind == "constraint":
                constraint = self.constraints.constraints.get(ref)
                if constraint is None:
                    return None
                return (
                    f"{constraint.id} · {constraint.kind.value}",
                    [constraint.text, f"task={constraint.task_id}"],
                )
            if kind == "finding":
                finding = self.kernel.get_finding_by_id(ref)
                return (
                    f"{finding.id} · {finding.title}",
                    [
                        self.translator.t(
                            "inspect.finding-line",
                            status=finding.status.value,
                            severity=finding.severity.value,
                        )
                    ],
                )
            if kind == "artifact":
                artifact = self.kernel.kernel.get_artifact(ref)
                if artifact is None:
                    return None
                return (
                    f"{artifact.id} · {artifact.kind.value}",
                    [
                        self.translator.t(
                            "inspect.artifact-line",
                            size=artifact.size_bytes,
                            summary=artifact.summary or "—",
                        )
                    ],
                )
            if kind == "agent":
                agent_run = self.agents.get(ref)
                if agent_run is None:
                    return None
                return (
                    f"{agent_run.id} · {agent_run.specialization.value}",
                    [
                        self.translator.t(
                            "inspect.agent-line",
                            status=agent_run.status.value,
                            task=agent_run.task_id,
                            depth=agent_run.depth,
                        )
                    ],
                )
            if kind == "approval":
                approval = self.kernel.kernel.get_approval(ref)
                if approval is None:
                    return None
                return (
                    f"{approval.id} · {approval.action}",
                    [
                        self.translator.t(
                            "inspect.approval-line",
                            status=approval.status.value,
                            risk=approval.risk_class.value,
                            by=approval.decided_by or "—",
                        )
                    ],
                )
        except Exception:  # noqa: BLE001 - a stale id is a note, not a crash
            return None
        return None

    def _open_phase_board(self, phase: str) -> None:
        """Open the work behind a phase; clicking never advances the operation."""
        if self.operation is None:
            return
        chain = self._killchain()
        plan = self.kernel.get_current_plan(self.operation.id)
        initial: str | None = None
        if plan is not None:
            matches = [task for task in plan.tasks if task_phase(task, chain.phases) == phase]
            for status in (
                TaskStatus.BLOCKED,
                TaskStatus.IN_PROGRESS,
                TaskStatus.PENDING,
                TaskStatus.DONE,
                TaskStatus.SKIPPED,
            ):
                selected = next((task for task in matches if task.status is status), None)
                if selected is not None:
                    initial = selected.id
                    break
            if initial is None:
                gate = next(
                    (
                        gate
                        for gate in plan.gates
                        if phase in (gate.id, gate.name) and gate.status is not GateStatus.PASSED
                    ),
                    None,
                )
                if gate is not None:
                    initial = f"gate:{gate.id}"
        self._show_task_board(initial)

    def _find_task(self, ref: str) -> Any:
        """A task by id or exact title in the operation's current plan."""
        if self.operation is None:
            return None
        plan = self.kernel.get_current_plan(self.operation.id)
        if plan is None:
            return None
        for task in plan.tasks:
            if task.id == ref or task.title == ref:
                return task
        return None

    def _inspect_full(self, kind: str, ref: str) -> None:
        """The full-screen detail behind an inline summary."""
        if kind == "run":
            self._show_inspector(ref)
            return
        if kind == "task":
            self._show_task_detail(ref)
            return
        if kind == "finding":
            self._show_finding_detail(ref)
            return
        if kind in {"secret", "flag"}:
            detail = self._loot_detail(kind, ref)
            if detail is None:
                self._write_dim(self.translator.t("inspect.unknown", kind=kind, ref=ref))
                return
            title, body, copy_text = detail
            actions: dict[str, object] = {
                "c": lambda: self._copy_text(copy_text, self.translator.t("loot.copy"))
            }
            self.push_screen(
                InspectorScreen(self.translator, title, body, actions)  # type: ignore[arg-type]
            )
            return
        sections = self._inspect_sections(kind, ref)
        if sections is None:
            self._write_dim(self.translator.t("inspect.unknown", kind=kind, ref=ref))
            return
        title, body = sections
        self.push_screen(InspectorScreen(self.translator, title, body, {}))

    def _loot_detail(self, kind: str, ref: str) -> tuple[str, list[Section], str] | None:
        """Full LOOT value for an explicit detail view, never for the list."""
        if self.operation is None:
            return None
        if kind == "secret":
            metadata = next(
                (
                    item
                    for item in self.vault.list_metadata(self.operation.id)
                    if item.name == ref and not self._is_service_key(item.name)
                ),
                None,
            )
            if metadata is None:
                return None
            value = self.vault.get(ref, self.operation.id)
            used = self.translator.t("loot.used") if self._secret_used(ref) else "—"
            meta = [
                f"name: {metadata.name}",
                f"created: {metadata.created_at:%Y-%m-%d %H:%M:%S}",
                f"by: {metadata.created_by}",
                f"status: {used}",
            ]
            return (
                metadata.name,
                [
                    (self.translator.t("inspect.meta"), meta),
                    (self.translator.t("inspect.content"), value.splitlines() or [""]),
                ],
                value,
            )
        if kind == "flag":
            flag = next(
                (item for item in self.ctf.list_flags(self.operation.id) if item.id == ref),
                None,
            )
            if flag is None:
                return None
            meta = [
                f"name: {flag.name}",
                f"captured: {flag.created_at:%Y-%m-%d %H:%M:%S}",
                f"by: {flag.submitted_by}",
                f"proof: {flag.proof_artifact_id or '—'}",
            ]
            return (
                f"{flag.name} · {flag.id}",
                [
                    (self.translator.t("inspect.meta"), meta),
                    (self.translator.t("inspect.content"), flag.value.splitlines()),
                ],
                flag.value,
            )
        return None

    def _inspect_sections(self, kind: str, ref: str) -> tuple[str, list[Section]] | None:
        if kind == "constraint":
            constraint = self.constraints.constraints.get(ref)
            if constraint is None:
                return None
            return (
                f"{constraint.id} · {constraint.kind.value}",
                [
                    (
                        self.translator.t("inspect.meta"),
                        [
                            f"task: {constraint.task_id}",
                            f"created by: {constraint.created_by}",
                            f"created: {constraint.created_at:%Y-%m-%d %H:%M:%S}",
                        ],
                    ),
                    (self.translator.t("inspect.content"), [constraint.text]),
                ],
            )
        if kind == "node":
            from samurai_ai.domain.scheduling import HypothesisBudget

            node = self.graph.get(ref)
            payload = node.payload
            budget = HypothesisBudget.from_payload(payload)
            lines = [
                f"state: {node.state.value}",
                f"task: {node.task_id}",
                f"next test: {payload.get('next_test') or '—'}",
                f"stop condition: {payload.get('stop_condition') or '—'}",
                f"outcome: {payload.get('outcome') or node.blocked_reason or '—'}",
                f"updated: {node.updated_at:%Y-%m-%d %H:%M:%S}",
                f"hard seconds: {budget.max_seconds}",
                f"review seconds: {budget.review_seconds}",
                f"idle seconds: {budget.idle_seconds or 'tool default'}",
                f"extensions: {payload.get('time_extensions_used') or 0}",
                f"cancel requested: {payload.get('cancel_reason') or 'no'}",
            ]
            facts = [fact.text() for fact in self.graph.facts_of(node.id)]
            return (
                f"{node.id} — {node.text()}",
                [
                    (self.translator.t("inspect.meta"), lines),
                    (self.translator.t("inspect.content"), facts or ["—"]),
                ],
            )
        if kind == "artifact":
            artifact = self.kernel.kernel.get_artifact(ref)
            if artifact is None:
                return None
            meta = [
                f"kind: {artifact.kind.value}",
                f"task: {artifact.task_id or '—'}",
                f"sha256: {artifact.sha256}",
                f"size: {artifact.size_bytes} B",
                f"by: {artifact.created_by}",
            ]
            # artifact paths are relative to the state dir's artifacts/ root
            root = self.kernel.kernel.artifact_root
            full = pathlib.Path(artifact.path)
            if not full.is_absolute():
                full = root.parent / full if (root.parent / full).exists() else root / full
            content = self._artifact_excerpt(str(full))
            return (
                f"{artifact.id} — {artifact.summary or artifact.kind.value}",
                [
                    (self.translator.t("inspect.meta"), meta),
                    (self.translator.t("inspect.content"), content),
                ],
            )
        if kind == "agent":
            run = self.agents.get(ref)
            if run is None:
                return None
            lines = [
                f"status: {run.status.value}",
                f"task: {run.task_id}",
                f"specialization: {run.specialization.value}",
                f"depth: {run.depth}",
                f"started: {run.created_at:%Y-%m-%d %H:%M:%S}",
                (
                    f"finished: {run.finished_at:%Y-%m-%d %H:%M:%S}"
                    if run.finished_at
                    else "finished: —"
                ),
            ]
            return (f"{run.id}", [(self.translator.t("inspect.meta"), lines)])
        if kind == "approval":
            approval = self.kernel.kernel.get_approval(ref)
            if approval is None:
                return None
            lines = [
                f"action: {approval.action}",
                f"risk: {approval.risk_class.value}",
                f"status: {approval.status.value}",
                f"reason: {approval.reason or '—'}",
                f"requested by: {approval.requested_by}",
                f"decided by: {approval.decided_by or '—'}",
            ]
            return (f"{approval.id}", [(self.translator.t("inspect.meta"), lines)])
        return None

    _ARTIFACT_EXCERPT_LINES = 200

    def _artifact_excerpt(self, path: str) -> list[str]:
        """Bounded text of an artifact; unreadable or binary says so."""
        self._record_artifact_path_read(path)
        try:
            raw = pathlib.Path(path).read_bytes()
        except OSError as exc:
            return [self.translator.t("inspect.unreadable", error=exc)]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return [self.translator.t("inspect.binary", size=len(raw))]
        lines = text.splitlines()
        if len(lines) > self._ARTIFACT_EXCERPT_LINES:
            head = lines[: self._ARTIFACT_EXCERPT_LINES]
            head.append(
                self.translator.t(
                    "inspect.truncated", left=len(lines) - self._ARTIFACT_EXCERPT_LINES
                )
            )
            return head
        return lines or [self.translator.t("inspect.empty")]

    # -- subagent sessions ---------------------------------------------------
    def _cmd_subagent(self, argument: str) -> None:
        self.run_worker(self.spawn_subagent(argument), exclusive=False)

    def action_open_sessions(self) -> None:
        self._show_sessions()

    def action_attach_session(self) -> None:
        """Follow the daemon's stream for this operation from inside the TUI."""
        if self.operation is None:
            self._write_line("[attach] " + self.translator.t("status.no-operation"))
            return
        socket_path = serve_socket_path()
        if not socket_path.exists():
            self._write_line("[attach] " + self.translator.t("attach.no-daemon"))
            return
        self.push_screen(AttachScreen(self.translator, socket_path, self.operation.id))

    def action_open_task_board(self) -> None:
        self._show_task_board()

    def action_open_finding_board(self) -> None:
        self._show_finding_board()

    def _session_rows(self) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for run in self.child_runs():
            rows.append(
                (
                    run.id,
                    self.translator.t(
                        "sessions.row",
                        run=run.id,
                        status=run.status.value,
                        task=run.task_id,
                        depth=run.depth,
                    ),
                )
            )
        return rows

    def _show_sessions(self) -> None:
        if self.operation is None:
            self._write_line("[sessions] " + self.translator.t("status.no-operation"))
            return
        self.push_screen(
            SessionsScreen(self.translator, self._session_rows(), self._stop_session),
            lambda outcome: self._show_session_detail(outcome) if outcome else None,
        )

    def _stop_session(self, run_id: str) -> None:
        if not self.stop_subagent(run_id):
            self._write_line(self.translator.t("sessions.not-running", run=run_id))
            return
        self._write_dim(self.translator.t("sessions.stopping", run=run_id))

    def _show_session_detail(self, run_id: str) -> None:
        run = next((item for item in self.child_runs() if item.id == run_id), None)
        if run is None:
            self._write_line(self.translator.t("sessions.unknown", run=run_id))
            return
        self.push_screen(
            SessionDetailScreen(
                self.translator,
                self.translator.t("sessions.detail-title", run=run.id, task=run.task_id),
                self._session_sections(run),
            ),
            lambda outcome: self._on_session_detail(outcome, run.id, run.task_id),
        )

    def _on_session_detail(self, outcome: str | None, run_id: str, task_id: str) -> None:
        if outcome == "stop":
            self._stop_session(run_id)
        elif outcome == "replay":
            self._replay_task(task_id)
        elif outcome == "inspect":
            self._inspect_last_child_run(run_id)

    def _inspect_last_child_run(self, run_id: str) -> None:
        run = next((item for item in self.child_runs() if item.id == run_id), None)
        if run is None:
            self._write_line(self.translator.t("sessions.unknown", run=run_id))
            return
        history = self._child_tool_runs(run)
        if not history:
            self._write_line(self.translator.t("sessions.no-tool-runs"))
            return
        self._show_inspector(history[-1].id)

    def _replay_task(self, task_id: str) -> None:
        self.release_task(task_id)
        self._write_dim(self.translator.t("sessions.replayed", task=task_id))

    def _child_tool_runs(self, run: AgentRun) -> list[ToolRun]:
        """Tool runs caused by this subagent, oldest first.

        Tool runs carry the plan task, not the agent run, so the task plus the
        subagent's start time is the attribution we have.
        """
        if self.operation is None:
            return []
        return [
            item
            for item in self.execution.list_runs(self.operation.id)
            if item.task_id == run.task_id and item.created_at >= run.created_at
        ]

    def _session_sections(self, run: AgentRun) -> list[tuple[str, list[str]]]:
        t = self.translator
        steps: list[str] = []
        notes: list[str] = []
        findings: list[str] = []
        if self.operation is not None:
            for event in self.service.events(self.operation.id):
                payload = event.payload
                if payload.get("run_id") != run.id:
                    continue
                if event.event_type == "agent.note":
                    notes.append(f"{payload.get('key')} = {str(payload.get('value'))[:200]}")
                elif event.event_type == "agent.step":
                    if payload.get("finding_id"):
                        findings.append(str(payload.get("title")))
                        continue
                    steps.append(str(payload.get("title") or payload.get("step")))
        calls = [item.id for item in self._child_tool_runs(run)]
        return [
            (
                t.t("sessions.section.summary"),
                [
                    t.t("sessions.status", status=run.status.value, depth=run.depth),
                    t.t("sessions.instruction", task=run.task_id),
                ],
            ),
            (t.t("sessions.section.steps"), steps),
            (t.t("sessions.section.calls"), calls),
            (t.t("sessions.section.notes"), notes),
            (t.t("sessions.section.findings"), findings),
        ]

    def action_copy_block(self, run_id: str | None, fallback: str) -> None:
        """Keyboard copy of a ToolBlock: original run parameters over display text."""
        text = fallback
        if run_id:
            try:
                run = self.execution.get_run(run_id)
                text = self._run_command_text(run) or fallback
            except Exception:  # noqa: BLE001 - the visible block is a safe fallback
                pass
        self._copy_text(text, self.translator.t("mouse.copied", chars=len(text)))

    def _copy_text(self, text: str, note: str) -> None:
        self.copy_to_clipboard(text)
        result = self._clipboard_result
        if result is None:  # compatibility with embedders' simple clipboard mocks
            self._write_dim(note)
            return
        message = (
            note
            if result.confirmed or result.backend == "headless"
            else (self.clipboard_status_text(result, len(text)))
        )
        self._write_dim(message)

    @staticmethod
    def _run_command_text(run: ToolRun) -> str:
        parameters = getattr(run, "parameters", {}) or {}
        if "command" in parameters:
            return str(parameters["command"])
        if "argv" in parameters:
            return " ".join(str(part) for part in parameters["argv"])
        if "url" in parameters:
            return str(parameters["url"])
        return ""

    def _start_shell_mode(self, command: str) -> None:
        self._shell_mode(command)

    def _inspector_sections(
        self, run: ToolRun, definition: ToolDefinition
    ) -> list[tuple[str, list[str]]]:
        t = self.translator
        lines: list[tuple[str, list[str]]] = []
        lines.append(
            (
                t.t("inspector.section.definition"),
                [
                    t.t(
                        "inspector.risk",
                        risk=definition.risk_class.value,
                        network=definition.network.value,
                        read_only=str(definition.read_only).lower(),
                    ),
                    t.t(
                        "inspector.status",
                        status=run.status.value,
                        code=run.exit_code,
                    ),
                    getattr(definition, "description", ""),
                ],
            )
        )
        parameters = getattr(run, "parameters", {}) or {}
        lines.append(
            (
                t.t("inspector.section.parameters"),
                [f"{key} = {value}" for key, value in parameters.items()],
            )
        )
        lines.append(
            (
                t.t("inspector.section.scope"),
                self._scope_lines(parameters),
            )
        )
        lines.append((t.t("inspector.section.approval"), self._run_approval_lines(run)))
        lines.append((t.t("inspector.section.egress"), self._run_egress_lines(run)))
        lines.append((t.t("inspector.section.artifacts"), self._run_artifact_lines(run)))
        output = self._run_output_lines(run)
        lines.append((t.t("inspector.section.output"), output))
        warnings = len(getattr(run, "injection_warnings", ()))
        lines.append(
            (
                t.t("inspector.section.trust"),
                [
                    t.t(
                        "inspector.trust-line",
                        trust=run.trust.value,
                        warnings=t.t("inspector.warnings", count=warnings) if warnings else "",
                    )
                ],
            )
        )
        return lines

    def _scope_lines(self, parameters: dict[str, object]) -> list[str]:
        targets: list[str] = []
        for key in ("targets", "url", "target"):
            value = parameters.get(key)
            if isinstance(value, list):
                targets.extend(str(item) for item in value)
            elif value:
                targets.append(str(value))
        if self.operation is None:
            return []
        lines: list[str] = []
        for target in targets:
            decision = self.operation.scope.evaluate(target)
            verdict = "allow" if decision.allowed else "deny"
            lines.append(f"{verdict} {target} — {decision.detail}")
        return lines

    def _run_approval_lines(self, run: ToolRun) -> list[str]:
        approval_id = getattr(run, "approval_id", None)
        if approval_id is None:
            return []
        approval = self.kernel.kernel.get_approval(approval_id)
        if approval is None:
            return [approval_id]
        return [
            self.translator.t(
                "inspector.approval-line",
                action=approval.action,
                status=approval.status.value,
                who=approval.decided_by or "-",
            )
        ]

    def _run_egress_lines(self, run: ToolRun) -> list[str]:
        operation = self.operation
        if operation is None:
            return []
        run_id = run.id
        lines: list[str] = []
        for event in self.service.repository.events(operation.id):
            if not event.event_type.startswith("tool.run."):
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            if payload.get("run_id") != run_id:
                continue
            host = payload.get("host")
            if host is None:
                continue
            lines.append(
                self.translator.t(
                    "inspector.egress-line",
                    verdict=payload.get("verdict", "?"),
                    host=host,
                    port=payload.get("port", "?"),
                    bytes=payload.get("bytes", 0),
                )
            )
        return lines

    def _run_artifact_lines(self, run: ToolRun) -> list[str]:
        operation = self.operation
        if operation is None:
            return []
        wanted = {
            getattr(run, "stdout_artifact_id", None),
            getattr(run, "stderr_artifact_id", None),
        }
        wanted.discard(None)
        lines: list[str] = []
        for artifact in self.kernel.kernel.list_artifacts(operation.id):
            if artifact.id not in wanted:
                continue
            lines.append(
                self.translator.t(
                    "inspector.artifact-line",
                    kind=artifact.kind.value,
                    id=artifact.id,
                    sha256=artifact.sha256,
                    size=artifact.size_bytes,
                )
            )
        return lines

    def _run_output_lines(self, run: ToolRun) -> list[str]:
        lines: list[str] = []
        for attr in ("stdout_artifact_id", "stderr_artifact_id"):
            artifact_id = getattr(run, attr, None)
            if artifact_id is None or self.operation is None:
                continue
            artifact = next(
                (
                    item
                    for item in self.kernel.kernel.list_artifacts(self.operation.id)
                    if item.id == artifact_id
                ),
                None,
            )
            if artifact is None:
                continue
            for line in self._read_artifact(artifact):
                lines.append(line)
        return lines

    def _read_artifact(self, artifact: Artifact, *, tail: int | None = 40) -> list[str]:
        text = ""
        if self.operation is not None:
            self.execution.context.record_artifact_read(self.operation.id, artifact.id)
            try:
                _record, data = self.kernel.read_artifact(
                    self.operation.id,
                    artifact.id,
                    max_bytes=max(1_048_576, artifact.size_bytes),
                )
                text = data.decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - fall back to the store path
                text = ""
        if not text:
            path = Path(artifact.path)
            if not path.is_absolute():
                root = self.kernel.kernel.artifact_root
                candidate = root.parent / path
                path = candidate if candidate.exists() else root / path
            try:
                text = path.read_text(errors="replace")
            except OSError:
                return []
        lines = text.rstrip().splitlines()
        return lines if tail is None else lines[-tail:]

    def _tool_block_full_lines(self, run_id: str) -> list[str] | None:
        """Governed full output, read only when a collapsed ToolBlock expands."""
        if self.operation is None:
            return None
        try:
            run = self.execution.get_run(run_id)
        except Exception:  # noqa: BLE001 - missing run keeps bounded display
            return None
        refs = {
            getattr(run, "stdout_artifact_id", None),
            getattr(run, "stderr_artifact_id", None),
        }
        refs.discard(None)
        lines: list[str] = []
        for artifact in self.kernel.kernel.list_artifacts(self.operation.id):
            if artifact.id not in refs:
                continue
            lines.extend(self._read_artifact(artifact, tail=None))
        return lines or None

    def _record_artifact_path_read(self, path: str) -> None:
        if self.operation is None:
            return
        artifact = next(
            (
                item
                for item in self.kernel.kernel.list_artifacts(self.operation.id)
                if item.path == path
            ),
            None,
        )
        if artifact is not None:
            self.execution.context.record_artifact_read(self.operation.id, artifact.id)

    def action_show_help(self) -> None:
        self._show_help()

    def _show_help(self) -> None:
        current = self.query_one("#views", ContentSwitcher).current
        context = "scope" if current == "view-scope" else ("running" if self._chat_busy else "idle")
        self.push_screen(HelpScreen(self.translator, self.keymap, context=context))

    def _cmd_exit(self) -> None:
        # ``_exit`` is already Textual's own hook, so the command differs
        self.exit()

    def _prompt_trust(self) -> None:
        self._maybe_prompt_trust(force=True)

    def _set_mode_ask(self) -> None:
        self._set_permission_mode(PermissionMode.ASK)

    def _set_mode_never(self) -> None:
        self._set_permission_mode(PermissionMode.NEVER)

    def _compact_now(self) -> None:
        runtime = self._active_runtime
        if runtime is not None:
            runtime.run_worker(runtime._compact_history(), exclusive=False, auxiliary=True)

    def _show_metrics(self) -> None:
        if not self.operation:
            self._write_line("[metrics] " + self.translator.t("status.no-operation"))
            return
        from samurai_ai.services.efficiency import (
            EfficiencyService,
            format_efficiency_report,
        )

        report = EfficiencyService(self.service).report(self.operation.id)
        for line in format_efficiency_report(report).splitlines():
            self._write_line(line)

    def _show_status(self) -> None:
        if not self.operation:
            self._write_line("[status] " + self.translator.t("status.no-operation"))
            return
        self.operation = self.service.get(self.operation.id)
        operation = self.operation
        summary = self.kernel.summary(operation.id)
        self._write_line(
            f"[status] {operation.id} | {operation.name} | {operation.mode.value} | "
            f"{operation.status.value} | version={operation.version}"
        )
        self._write_line(
            f"[kernel] tasks={summary.tasks_done}/{summary.tasks_total} | "
            f"gates={summary.gates_passed}/{summary.gates_total} | "
            f"pending-approvals={summary.pending_approvals} | "
            f"artifacts={summary.artifacts} | findings={summary.findings}"
        )
        for line in self._engine_status_lines(operation.id):
            self._write_line(f"[engine] {line}")
        self._refresh_chrome()

    def _engine_status_snapshot(
        self, operation_id: str | None = None
    ) -> tuple[Any, Any] | None:
        """One bounded read of writer + persisted progress for explicit Status views."""
        target = operation_id
        if target is None and self.operation is not None:
            target = self.operation.id
        if not target:
            return None
        try:
            writer = self.service.exploration_writer(target)
        except Exception:  # noqa: BLE001 - a stale/missing operation has no engine status
            return None
        progress = None
        cache_progress = True
        if writer.exploration_mode is ExplorationMode.ENGINE:
            try:
                progress = PlanningProgressRepository(
                    self.service.repository.database
                ).get(target)
            except Exception:  # noqa: BLE001 - status view stays readable on read failure
                progress = None
                cache_progress = False
        runtime = self._runtimes.get(target)
        if runtime is not None and cache_progress:
            lock = getattr(runtime, "_dirty_lock", None)
            if lock is not None:
                with lock:
                    runtime._engine_progress = progress
            else:
                runtime._engine_progress = progress
        return writer, progress

    def _engine_status_lines(self, operation_id: str | None = None) -> list[str]:
        snapshot = self._engine_status_snapshot(operation_id)
        if snapshot is None:
            return [self.translator.t("status.no-operation")]
        writer, progress = snapshot
        return engine_status_lines(self.translator, writer, progress)

    def _show_scope(self, target: str) -> None:
        if not self.operation:
            self._write_line("[scope] " + self.translator.t("status.no-operation"))
            return
        scope = self.operation.scope
        if not target:
            self._write_line(
                "[scope] " + self.translator.t("scope.includes", rules=", ".join(scope.includes))
            )
            excludes = ", ".join(scope.excludes) or self.translator.t("scope.none")
            self._write_line("[scope] " + self.translator.t("scope.excludes", rules=excludes))
            return
        verb, _, rest = target.partition(" ")
        if verb == "add" and rest.strip():
            self._scope_edit(add=rest.split())
            return
        if verb in ("rm", "remove") and rest.strip():
            self._scope_edit(remove=rest.split())
            return
        decision = scope.evaluate(target)
        level = "allow" if decision.allowed else "deny"
        self._write_line(
            f"[{level}] {decision.target}: {decision.reason.value} — {decision.detail}"
        )

    def _scope_edit(self, *, add: list[str] | None = None, remove: list[str] | None = None) -> None:
        """`/scope add …` and `/scope rm …`: the operator edits the contract inline."""
        assert self.operation is not None
        scope = self.operation.scope
        includes = list(scope.includes)
        for rule in add or []:
            if rule not in includes:
                includes.append(rule)
        # an explicit operator `/scope add` restores an excluded target; the
        # model-facing add_scope deliberately does not take this path
        excludes = tuple(rule for rule in scope.excludes if rule not in (add or []))
        for rule in remove or []:
            if rule in includes:
                includes.remove(rule)
        try:
            updated = ScopeContract(includes=tuple(includes), excludes=excludes, hosts=scope.hosts)
        except Exception as exc:  # noqa: BLE001 - a bad rule is reported, not crashed
            self._write_line(f"[scope] {exc}")
            return
        self.operation = self.service.replace_scope(self.operation.id, updated)
        self._forget_covered_refusals(updated)
        self._write_dim(
            self.translator.t(
                "scope.edited",
                added=", ".join(add or []) or "—",
                removed=", ".join(remove or []) or "—",
            )
        )
        self._refresh_chrome()

    def _plan_lines(self) -> list[str]:
        if not self.operation:
            return ["[plan] " + self.translator.t("status.no-operation")]
        operation = self.operation
        objective = operation.objective or self.translator.t("plan.objective-unset")
        plan = self.kernel.get_current_plan(operation.id)
        lines = [
            "[plan] "
            + self.translator.t("plan.stage", stage=operation.status.value, objective=objective)
        ]
        if plan is None:
            lines.append("[plan] " + self.translator.t("plan.no-plan"))
            return lines
        approved = self.translator.t("plan.approved" if plan.approved else "plan.not-approved")
        tasks_done = sum(
            1 for task in plan.tasks if task.status in (TaskStatus.DONE, TaskStatus.SKIPPED)
        )
        gates_passed = sum(1 for gate in plan.gates if gate.status == GateStatus.PASSED)
        lines.append(
            f"[plan] {plan.id} | {plan.title} | {approved} | version={plan.version} | "
            f"tasks={tasks_done}/{len(plan.tasks)} | gates={gates_passed}/{len(plan.gates)}"
        )
        return lines

    def _write_lines(self, lines: list[str]) -> None:
        for line in lines:
            self._write_line(line)

    def _show_plan(self) -> None:
        self._write_lines(self._plan_lines())

    def _task_lines(self) -> list[str]:
        if not self.operation:
            return ["[tasks] " + self.translator.t("status.no-operation")]
        plan = self.kernel.get_current_plan(self.operation.id)
        if plan is None or not plan.tasks:
            return ["[tasks] " + self.translator.t("tasks.empty")]
        lines: list[str] = []
        for task in plan.tasks:
            dependencies = ",".join(task.depends_on) or "-"
            requirements = ",".join(task.required_artifacts) or "-"
            lines.append(
                f"[task] {task.id} | {task.status.value} | risk={task.risk_class.value} | "
                f"deps={dependencies} | artifacts={requirements} | {task.title}"
            )
        return lines

    def _show_tasks(self) -> None:
        self._write_lines(self._task_lines())

    def _gate_lines(self) -> list[str]:
        if not self.operation:
            return ["[gates] " + self.translator.t("status.no-operation")]
        plan = self.kernel.get_current_plan(self.operation.id)
        if plan is None or not plan.gates:
            return ["[gates] " + self.translator.t("gates.empty")]
        lines: list[str] = []
        for gate in plan.gates:
            requirements = ",".join(gate.required_artifacts) or "-"
            lines.append(
                f"[gate] {gate.id} | {gate.status.value} | artifacts={requirements} | {gate.name}"
            )
        return lines

    def _show_gates(self) -> None:
        self._write_lines(self._gate_lines())

    def _finding_lines(self) -> list[Text]:
        if not self.operation:
            return [self._styled("[findings] " + self.translator.t("status.no-operation"))]
        findings = self.kernel.kernel.list_findings(self.operation.id)
        if not findings:
            return [self._styled("[findings] " + self.translator.t("findings.empty"))]
        groups = (
            (
                "findings.group.attention",
                frozenset({FindingStatus.CANDIDATE, FindingStatus.VALIDATING}),
            ),
            (
                "findings.group.confirmed",
                frozenset({FindingStatus.VALIDATED, FindingStatus.REPORTED}),
            ),
            (
                "findings.group.closed",
                frozenset(
                    {
                        FindingStatus.FIXED,
                        FindingStatus.FALSE_POSITIVE,
                        FindingStatus.DUPLICATE,
                    }
                ),
            ),
        )
        attention = sum(finding.status in groups[0][1] for finding in findings)
        confirmed = sum(finding.status in groups[1][1] for finding in findings)
        lines: list[Text] = [
            Text(
                self.translator.t(
                    "findings.summary",
                    total=len(findings),
                    attention=attention,
                    confirmed=confirmed,
                ),
                style=self.paint(self._DIM_STYLE),
            )
        ]
        severity_order = {
            "critical": 0,
            "high": 1,
            "medium": 2,
            "low": 3,
            "info": 4,
        }
        for label, statuses in groups:
            group = sorted(
                (finding for finding in findings if finding.status in statuses),
                key=lambda finding: (
                    severity_order[finding.severity.value],
                    -finding.updated_at.timestamp(),
                    finding.id,
                ),
            )
            if not group:
                continue
            lines.append(
                Text(
                    self.translator.t(label, count=len(group)),
                    style=self.paint("bold $accent-alt"),
                )
            )
            for finding in group:
                duplicate = (
                    f" | duplicate-of={finding.duplicate_of}" if finding.duplicate_of else ""
                )
                status = self.translator.t(f"ev.status.{finding.status.value}")
                lines.append(
                    Text.assemble(
                        ("  [finding] ", self.paint("accent-alt")),
                        entity_span(
                            finding.id,
                            "finding",
                            finding.id,
                            base_style=self.paint("accent"),
                        ),
                        (
                            f" | {finding.severity.value} | {status} | "
                            f"evidence={len(finding.evidence_ids)}{duplicate} | {finding.title}",
                            self.paint("$text"),
                        ),
                    )
                )
        return lines

    def _show_findings(self) -> None:
        journal = self.query_one("#journal", BlockJournal)
        for line in self._finding_lines():
            journal.write(line)

    def _evidence_lines(self) -> list[str | Text]:
        if not self.operation:
            return ["[evidence] " + self.translator.t("status.no-operation")]
        artifacts = self.kernel.kernel.list_artifacts(self.operation.id)
        if not artifacts:
            return ["[evidence] " + self.translator.t("evidence.empty")]
        lines: list[str | Text] = []
        for artifact in artifacts:
            lines.append(
                Text.assemble(
                    ("[artifact] ", self.paint("text-faint")),
                    entity_span(
                        artifact.id, "artifact", artifact.id, base_style=self.paint("accent")
                    ),
                    (
                        f" | {artifact.kind.value} | "
                        f"requirement={artifact.requirement or '-'} | "
                        f"links={_artifact_links(artifact)} | sha256={artifact.sha256[:12]} | "
                        f"{artifact.summary or artifact.path}",
                        self.paint("$text"),
                    ),
                )
            )
        return lines

    def _show_evidence(self) -> None:
        """`/evidence` opens the evidence-first board; the flat list stays too."""
        self._show_evidence_mode()
        journal = self.query_one("#journal", BlockJournal)
        for line in self._evidence_lines():
            journal.write(line)

    def _approval_lines(self) -> list[str | Text]:
        if not self.operation:
            return ["[approvals] " + self.translator.t("status.no-operation")]
        approvals = self.kernel.kernel.list_approvals(self.operation.id)
        if not approvals:
            return ["[approvals] " + self.translator.t("approvals.empty")]
        lines: list[str | Text] = []
        for approval in approvals:
            actor = approval.decided_by or "-"
            lines.append(
                Text.assemble(
                    ("[approval] ", self.paint("warning")),
                    entity_span(
                        approval.id, "approval", approval.id, base_style=self.paint("accent")
                    ),
                    (
                        f" | {approval.risk_class.value} | "
                        f"{approval.status.value} | auto={str(approval.auto).lower()} | "
                        f"actor={actor} | {approval.action}",
                        self.paint("$text"),
                    ),
                )
            )
        return lines

    def _show_approvals(self) -> None:
        journal = self.query_one("#journal", BlockJournal)
        for line in self._approval_lines():
            journal.write(line)

    def _show_snapshots(self) -> None:
        if not self.operation:
            self._write_line("[snapshots] " + self.translator.t("status.no-operation"))
            return
        snapshots = self.recovery.list_snapshots(self.operation.id)
        if not snapshots:
            self._write_line("[snapshots] " + self.translator.t("snapshots.empty"))
            return
        for snapshot in snapshots:
            self._write_line(
                f"[snapshot] {snapshot.id} | {snapshot.label or '-'} | "
                f"{snapshot.created_at.isoformat()}"
            )

    def _show_tools(self) -> None:
        definitions = self.execution.list_tools()
        if not definitions:
            self._write_line("[tools] " + self.translator.t("tools.empty"))
            return
        for definition in definitions:
            network = self.translator.t(f"tools.network.{definition.network.value}")
            self._write_line(
                f"[tool] {definition.id} | v{definition.version} | {definition.kind.value} | "
                f"risk={definition.risk_class.value} | {network} | {definition.description}"
            )

    def _show_runs(self) -> None:
        if not self.operation:
            self._write_line("[runs] " + self.translator.t("status.no-operation"))
            return
        runs = self.execution.list_runs(self.operation.id)
        if not runs:
            self._write_line("[runs] " + self.translator.t("runs.empty"))
            return
        for run in runs:
            artifacts = (
                ",".join(
                    artifact_id
                    for artifact_id in (run.stdout_artifact_id, run.stderr_artifact_id)
                    if artifact_id
                )
                or "-"
            )
            warnings = ",".join(run.injection_warnings) or "-"
            self._write_line(
                f"[run] {run.id} | {run.tool_id} v{run.tool_version} | {run.status.value} | "
                f"trust={run.trust.value} | warnings={warnings} | artifacts={artifacts}"
            )

    def _show_agents(self) -> None:
        if not self.operation:
            self._write_line("[agents] " + self.translator.t("status.no-operation"))
            return
        runs = self.agents.list_runs(self.operation.id)
        if not runs:
            self._write_line("[agents] " + self.translator.t("agents.empty"))
            return
        for run in runs:
            self._write_line(
                f"[agent] {run.id} | {run.task_id} | {run.status.value} | "
                f"depth={run.depth} | route={','.join(run.model_route)}"
            )

    def _show_swarms(self) -> None:
        if not self.operation:
            self._write_line("[swarm] " + self.translator.t("status.no-operation"))
            return
        swarms = self.swarms.list_swarms(self.operation.id)
        if not swarms:
            self._write_line("[swarm] " + self.translator.t("swarm.empty"))
            return
        for swarm in swarms:
            self._write_line(
                f"[swarm] {swarm.id} | {swarm.status.value} | workers={swarm.workers} | "
                f"tasks={','.join(swarm.task_ids)}"
            )
            for member in self.agents.list_swarm_members(swarm.id):
                self._write_line(
                    f"  [member] {member.task_id} | {member.id} | {member.status.value} | "
                    f"{member.specialization.value}"
                )

    def _handle_constraint_command(self, argument: str) -> None:
        """`/constraint [deny|allow|rm] <text|id>`, listing when bare."""
        if self.operation is None:
            self._write_line("[error] " + self.translator.t("palette.no-operation"))
            return
        plan = self.kernel.get_current_plan(self.operation.id)
        rows = self.constraints.in_operation(self.operation.id)
        parts = argument.split(maxsplit=1)
        action = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action in ("deny", "allow") and rest:
                if plan is None:
                    self._write_line(self.translator.t("constraint.no-plan"))
                    return
                constraint = self.constraints.add(
                    self.operation.id, str(plan.tasks[0].id), ConstraintKind(action), rest
                )
                self._write_dim(self.translator.t("constraint.added", text=constraint.text))
                self._refresh_chrome()
                return
            if action == "rm" and rest:
                self.constraints.remove(rest)
                self._write_dim(self.translator.t("constraint.removed", id=rest))
                self._refresh_chrome()
                return
        except Exception as exc:  # noqa: BLE001 - command feedback, never a crash
            self._write_line(f"[constraint] {exc}")
            return
        if not rows:
            self._write_dim(self.translator.t("constraint.empty"))
            return
        for row in rows:
            self._write_line(f"[constraint] {row.id} | {row.kind.value} | {row.text}")

    def _handle_retest_command(self, argument: str) -> None:
        """Start or close a retest with typed refs or an explicit override."""
        parts = argument.split(maxsplit=1)
        action = parts[0].strip().lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "verdict" and rest:
                fields = [part.strip() for part in rest.split("|")]
                head = fields[0].split(maxsplit=2)
                if len(head) < 3:
                    self._write_line(self.translator.t("retest.usage"))
                    return
                retest_id, verdict, summary = head[0], head[1], head[2]
                evidence = fields[1] if len(fields) > 1 else ""
                control = fields[2] if len(fields) > 2 else ""
                verification_refs: tuple[EvidenceRef, ...] = ()
                control_refs: tuple[EvidenceRef, ...] = ()
                cleanup_refs: tuple[EvidenceRef, ...] = ()
                override = ""
                if len(fields) > 3:
                    option = fields[3]
                    if option.startswith("override "):
                        override = option.removeprefix("override ").strip()
                    elif option.startswith("refs "):
                        parsed = tuple(EvidenceRef.parse(value) for value in option.split()[1:])
                        verification_refs = tuple(
                            ref for ref in parsed if ref.role is EvidenceRole.REPRODUCTION
                        )
                        control_refs = tuple(
                            ref for ref in parsed if ref.role is EvidenceRole.CONTROL
                        )
                        cleanup_refs = tuple(
                            ref for ref in parsed if ref.role is EvidenceRole.CLEANUP
                        )
                    else:
                        raise ValueError("last field must be 'override reason' or 'refs ...'")
                finished = self.retests.finish(
                    retest_id,
                    RetestVerdict(verdict),
                    summary,
                    evidence,
                    control,
                    verification_refs=verification_refs,
                    control_refs=control_refs,
                    cleanup_refs=cleanup_refs,
                    operator_override=override,
                    verifier="operator",
                )
                self._write_dim(
                    self.translator.t(
                        "retest.finished-pair" if finished.control_pair else "retest.finished",
                        id=finished.id,
                        verdict=verdict,
                        pair=finished.control_pair,
                    )
                )
                self._refresh_chrome()
                return
            if action:
                started = self.retests.start(action)
                self._write_line(self.translator.t("retest.rules"))
                self._write_dim(
                    self.translator.t("retest.started", id=started.id, finding=started.finding_id)
                )
                return
        except Exception as exc:  # noqa: BLE001 - command feedback, never a crash
            self._write_line(f"[retest] {exc}")
            return
        self._write_line(self.translator.t("retest.usage"))

    def _handle_traffic_command(self, argument: str) -> None:
        """`/traffic` lists captured pairs; `/traffic bind <pair> <finding> [role]` binds."""
        if self.operation is None:
            self._write_line("[error] " + self.translator.t("palette.no-operation"))
            return
        parts = argument.split()
        try:
            if parts and parts[0] == "bind" and len(parts) >= 3:
                role = TrafficRole(parts[3]) if len(parts) > 3 else TrafficRole.SUPPORTING
                finding = self.traffic.bind(parts[2], parts[1], role)
                self._write_dim(
                    self.translator.t(
                        "traffic.bound",
                        pair=parts[1],
                        finding=finding.id,
                        role=role.value,
                    )
                )
                return
        except Exception as exc:  # noqa: BLE001 - command feedback, never a crash
            self._write_line(f"[traffic] {exc}")
            return
        pairs = self.traffic.for_operation(self.operation.id)
        if not pairs:
            self._write_dim(self.translator.t("traffic.empty"))
            return
        for pair in pairs:
            self._write_line(
                f"[traffic] {pair.id} | {pair.method} {pair.url} | {pair.status}"
                f"{' | clipped' if pair.truncated else ''}"
            )

    def _handle_skills_gaps(self) -> None:
        rows = self.skills.gaps_report(self._memory_workspace())
        if not rows:
            self._write_dim(self.translator.t("skills.no-gaps"))
            return
        for row in rows:
            self._write_line(f"[gap] {row.skill} | misses={row.misses} | last={row.last_seen}")

    def _handle_lessons_command(self, argument: str) -> None:
        """`/lessons [extract|adopt <id>|reject <id>|mode <mode>]`, listing by default."""
        workspace = self._memory_workspace()
        parts = argument.split()
        action = parts[0].lower() if parts else ""
        target = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "extract":
                if self.operation is None:
                    self._write_line("[error] " + self.translator.t("palette.no-operation"))
                    return
                admitted = self.lessons.extract(self.operation.id, workspace)
                self._write_dim(self.translator.t("lessons.extracted", count=len(admitted)))
                return
            if action in ("adopt", "reject") and target:
                lesson = (
                    self.lessons.adopt(target) if action == "adopt" else self.lessons.reject(target)
                )
                self._write_dim(
                    self.translator.t(
                        "lessons.status", lesson=lesson.id, status=lesson.status.value
                    )
                )
                return
            if action == "mode" and target:
                self.lessons.set_mode(LessonMode(target))
                self._write_dim(self.translator.t("lessons.mode", mode=target))
                return
        except Exception as exc:  # noqa: BLE001 - command feedback, never a crash
            self._write_line(f"[lessons] {exc}")
            return
        lessons = self.lessons.all(workspace)
        if not lessons:
            self._write_dim(self.translator.t("lessons.empty"))
            return
        self._write_dim(self.translator.t("lessons.mode-line", mode=self.lessons.mode().value))
        for lesson in lessons:
            self._write_line(
                f"[lesson] {lesson.id} | {lesson.status.value} | {lesson.kind.value} | "
                f"{self.lessons.support(lesson.id)} | {lesson.cue} -> {lesson.action}"
            )

    def _log_shadow_lessons(self) -> None:
        """In shadow mode, record what `inject` would have shown — once per turn."""
        if self.operation is None or self.lessons.mode() is not LessonMode.SHADOW:
            return
        candidates = self.lessons.shadow_candidates(self._memory_workspace())
        if not candidates:
            return
        self.service.repository.append_event(
            OperationEvent(
                operation_id=self.operation.id,
                event_type="lesson.shadow",
                payload={"lesson_ids": list(candidates)},
            )
        )
        self._write_dim(self.translator.t("lessons.would-show", count=len(candidates)))

    def _show_memory(self, workspace: str) -> None:
        entries = self.memory.list_entries(workspace.strip() or None)
        if not entries:
            self._write_line("[memory] " + self.translator.t("memory.empty"))
            return
        for entry in entries:
            self._write_line(
                f"[memory] {entry.id} | {entry.workspace} | {entry.kind.value} | {entry.title}"
            )

    def _handle_rules_command(self, argument: str = "") -> None:
        """`/rules` lists; `/rules add <text>` and `/rules rm <text>` edit."""
        text = argument.strip()
        verb, _, rest = text.partition(" ")
        try:
            if verb == "add" and rest.strip():
                rule = self.settings.add_permission_rule(rest.strip())
                self._write_line(f"[rules] added {rule.format()}")
                return
            if verb == "rm" and rest.strip():
                removed = self.settings.remove_permission_rule(rest.strip())
                self._write_line(
                    f"[rules] {'removed' if removed else 'no such rule'} {rest.strip()}"
                )
                return
        except PermissionRuleError as exc:
            self._write_line(f"[rules] {exc}")
            return
        rules = self.settings.permission_rules()
        if not rules:
            self._write_line("[rules] no rules")
            return
        for rule in rules:
            self._write_line(f"[rules] {rule.format()}")

    def _show_skills(self, argument: str = "") -> None:
        stripped = argument.strip()
        if stripped.lower() == "gaps":
            self._handle_skills_gaps()
            return
        if stripped.lower().split()[:1] == ["learned"]:
            self._handle_learned_skills(stripped[len("learned") :].strip())
            return
        installed = self.skills.list_skills()
        if not installed:
            self._write_line("[skills] " + self.translator.t("skills.empty"))
            return
        for skill in installed:
            self._write_line(f"[skill] {skill.name} | v{skill.version}")

    def _handle_learned_skills(self, argument: str) -> None:
        """`/skills learned [extract|promote <id>|reject <id>|mode <m>|curate]`."""
        workspace = self._memory_workspace()
        parts = argument.split()
        action = parts[0].lower() if parts else ""
        target = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "extract":
                if self.operation is None:
                    self._write_line("[error] " + self.translator.t("palette.no-operation"))
                    return
                admitted = self.learned_skills.extract(self.operation.id, workspace)
                self._write_dim(self.translator.t("learned-skills.extracted", count=len(admitted)))
                return
            if action in ("promote", "reject") and target:
                skill = (
                    self.learned_skills.promote(target)
                    if action == "promote"
                    else self.learned_skills.reject(target)
                )
                self._write_dim(
                    self.translator.t(
                        "learned-skills.status", skill=skill.id, status=skill.status.value
                    )
                )
                return
            if action == "mode" and target:
                self.learned_skills.set_mode(LearnedSkillMode(target))
                self._write_dim(self.translator.t("learned-skills.mode", mode=target))
                return
            if action == "curate":
                retired = self.learned_skills.curate(workspace)
                self._write_dim(self.translator.t("learned-skills.curated", count=retired))
                return
        except Exception as exc:  # noqa: BLE001 - command feedback, never a crash
            self._write_line(f"[learned-skills] {exc}")
            return
        skills = self.learned_skills.all(workspace)
        if not skills:
            self._write_dim(self.translator.t("learned-skills.empty"))
            return
        self._write_dim(
            self.translator.t("learned-skills.mode-line", mode=self.learned_skills.mode().value)
        )
        for skill in skills:
            self._write_line(
                f"[learned] {skill.id} | {skill.status.value} | "
                f"reuses={skill.fitness.reuses} findings={skill.fitness.findings_after_reuse} | "
                f"{skill.cue}"
            )

    def _show_custom_playbooks(self) -> None:
        templates = self.playbooks.list_custom()
        if not templates:
            self._write_line("[playbooks] " + self.translator.t("playbooks.custom-empty"))
            return
        for template in templates:
            self._write_line(
                f"[playbook] {template.name} | {template.title} | "
                f"tasks={len(template.tasks)} gates={len(template.gates)}"
            )

    def _show_secrets(self) -> None:
        operation_id = self.operation.id if self.operation else None
        entries = self.vault.list_metadata(operation_id)
        if not entries:
            self._write_line("[secrets] " + self.translator.t("secrets.empty"))
            return
        for entry in entries:
            scope = entry.operation_id or self.translator.t("secrets.global")
            self._write_line(
                f"[secret] {entry.id} | {entry.name} | scope={scope} | "
                f"by={entry.created_by} | {entry.created_at.isoformat()}"
            )

    def _show_assets(self) -> None:
        if not self.operation:
            self._write_line("[assets] " + self.translator.t("status.no-operation"))
            return
        entries = self.playbooks.list_assets(self.operation.id)
        if not entries:
            self._write_line("[assets] " + self.translator.t("assets.empty"))
            return
        for entry in entries:
            self._write_line(
                f"[asset] {entry.id} | {entry.kind.value} | {entry.value} | {entry.source}"
            )

    def _show_reports(self) -> None:
        if not self.operation:
            self._write_line("[report] " + self.translator.t("status.no-operation"))
            return
        reports = self.reports.reports.list_reports(self.operation.id)
        if not reports:
            self._write_line("[report] " + self.translator.t("report.empty"))
            return
        for report in reports:
            self._write_line(
                f"[report] {report.id} | {report.format.value} | "
                f"findings={len(report.finding_ids)} | {report.created_at.isoformat()}"
            )

    def _show_hypotheses(self) -> None:
        if not self.operation:
            self._write_line("[hypotheses] " + self.translator.t("status.no-operation"))
            return
        hypotheses = self.ctf.list_hypotheses(self.operation.id)
        if not hypotheses:
            self._write_line("[hypotheses] " + self.translator.t("hypotheses.empty"))
            return
        for item in hypotheses:
            self._write_line(f"[hypothesis] {item.id} | {item.status.value} | {item.title}")

    def _show_flags(self) -> None:
        if not self.operation:
            self._write_line("[flags] " + self.translator.t("status.no-operation"))
            return
        flags = self.ctf.list_flags(self.operation.id)
        if not flags:
            self._write_line("[flags] " + self.translator.t("flags.empty"))
            return
        for flag in flags:
            self._write_line(f"[flag] {flag.id} | {flag.name} | {flag.value}")

    def _attack_path_lines(self) -> list[str | Text]:
        if not self.operation:
            return ["[attack-path] " + self.translator.t("status.no-operation")]
        steps = self.redteam.list_steps(self.operation.id)
        if not steps:
            return ["[attack-path] " + self.translator.t("attack-path.empty")]
        lines: list[str | Text] = [
            Text(
                self.translator.t("attack-path.title", count=len(steps)),
                style=self.paint("bold accent"),
            )
        ]
        for step in steps:
            detected = step.detection.value == "detected"
            marker = self.paint("error") if detected else self.paint("success")
            lines.append(
                Text.assemble(
                    ("[!]" if detected else "[✓]", marker),
                    (
                        f" {step.technique_id} {step.name} · "
                        f"{step.status.value} · {step.detection.value}"
                    ),
                )
            )
            if step.depends_on:
                dependencies = ", ".join(step.depends_on)
                lines.append(
                    "    "
                    + self.translator.t(
                        "attack-path.dependencies", dependencies=dependencies
                    )
                )
            if step.expected_telemetry:
                lines.append(
                    "    "
                    + self.translator.t(
                        "attack-path.telemetry", telemetry=step.expected_telemetry
                    )
                )
            if step.detection_criteria:
                lines.append(
                    "    "
                    + self.translator.t(
                        "attack-path.criteria", criteria=step.detection_criteria
                    )
                )
        return lines

    def _show_attack_path(self) -> None:
        journal = self.query_one("#journal", BlockJournal)
        for line in self._attack_path_lines():
            journal.write(line)

    def _show_debriefs(self) -> None:
        if not self.operation:
            self._write_line("[debrief] " + self.translator.t("status.no-operation"))
            return
        debriefs = self.redteam.list_debriefs(self.operation.id)
        if not debriefs:
            self._write_line("[debrief] " + self.translator.t("debrief.empty"))
            return
        for debrief in debriefs:
            self._write_line(
                f"[debrief] {debrief.id} | {debrief.format.value} | "
                f"steps={debrief.step_count} | gaps={len(debrief.open_gaps)} | "
                f"{debrief.created_at.isoformat()}"
            )

    def _show_test_cases(self) -> None:
        if not self.operation:
            self._write_line("[test-cases] " + self.translator.t("status.no-operation"))
            return
        cases = self.planning.list_test_cases(self.operation.id)
        if not cases:
            self._write_line("[test-cases] " + self.translator.t("test-cases.empty"))
            return
        for case in cases:
            marker = " | STOP" if case.stop_before else ""
            self._write_line(
                f"[test-case] {case.id} | {case.status.value} | "
                f"{case.technique_id} | {case.kill_chain_phase.value} | "
                f"{case.name}{marker}"
            )

    def _show_runbooks(self) -> None:
        if not self.operation:
            self._write_line("[runbook] " + self.translator.t("status.no-operation"))
            return
        runbooks = self.planning.list_runbooks(self.operation.id)
        if not runbooks:
            self._write_line("[runbook] " + self.translator.t("runbook.empty"))
            return
        for runbook in runbooks:
            self._write_line(
                f"[runbook] {runbook.id} | {runbook.format.value} | "
                f"cases={len(runbook.test_case_ids)} | stops={runbook.stop_points} | "
                f"{runbook.created_at.isoformat()}"
            )

    def reconcile_before_show(self) -> None:
        """Settle what a crash left in flight before its operation is displayed.

        Runs marked failed here are *not* retried: a command whose result is
        unknown shows as unknown, because re-running it is a second side effect.
        """
        if self.operation is None:
            return
        marked_runs = self.execution.reconcile_runs(self.operation.id, actor="operator")
        if not marked_runs:
            return
        self._write_dim(
            self.translator.t("reconcile.unknown", runs=", ".join(marked_runs)), process=False
        )

    def _show_phase(self, argument: str) -> None:
        """Show, override or clear the phase; an override needs a reason."""
        if self.operation is None:
            self._write_line("[phase] " + self.translator.t("status.no-operation"))
            return
        phases = self.phases.phases(self.operation.id)
        argument = argument.strip()
        if not argument:
            active = self.phases.active(self.operation.id)
            current = self._killchain().current
            self._write_line(
                "[phase] "
                + self.translator.t("phase.current", phase=current, phases=", ".join(phases))
            )
            if active:
                self._write_line("[phase] " + self.translator.t("phase.override", reason=active[1]))
            else:
                self._write_line("[phase] " + self.translator.t("phase.auto"))
            return
        if argument == "auto":
            self.phases.clear(self.operation.id)
            self._phase_override = None
            self._killchain_phase = ""
            self._write_dim(self.translator.t("phase.cleared"))
            self._refresh_chrome()
            return
        phase, _, reason = argument.partition(" ")
        try:
            self.phases.override(self.operation.id, phase, reason)
        except PhaseOverrideError as exc:
            self._write_line("[phase] " + self.translator.t("phase.bad", detail=str(exc)))
            return
        self._killchain_phase = ""
        self._write_dim(self.translator.t("phase.set", phase=phase, reason=reason.strip()))
        self._refresh_chrome()

    def _show_reconcile(self) -> None:
        if not self.operation:
            self._write_line("[reconcile] " + self.translator.t("status.no-operation"))
            return
        marked_runs = self.execution.reconcile_runs(self.operation.id, actor="operator")
        report = self.recovery.reconcile_operation(self.operation.id, actor="operator")
        none = self.translator.t("list.none")
        self._write_line(
            "[reconcile] "
            + self.translator.t(
                "reconcile.report",
                actions=", ".join(report.actions_marked_unknown) or none,
                runs=", ".join(marked_runs) or none,
                tasks=", ".join(report.resumable_tasks) or none,
                approvals=", ".join(report.pending_approvals) or none,
            )
        )

    def _show_lang(self, argument: str) -> None:
        if not argument:
            self._write_line(
                "[lang] " + self.translator.t("lang.current", locale=self.translator.locale)
            )
            return
        try:
            locale = self.settings.set_locale(argument)
        except InvalidLocaleError:
            self._write_line("[error] " + self.translator.t("lang.invalid", locale=argument))
            return
        self.translator.set_locale(locale)
        self.query_one("#command-input", Input).placeholder = self.translator.t("input.placeholder")
        self._retitle_tabs()
        self._write_line("[lang] " + self.translator.t("lang.changed", locale=locale))
        self._refresh_chrome()

    def _short_cwd(self) -> str:
        text = str(self._cwd)
        home = str(Path.home())
        if text.startswith(home):
            text = "~" + text[len(home) :]
        return text

    def _refresh_swarm_panel(self) -> None:
        """Every running member of the current swarm: task, tool, last note."""
        panel = self.query_one("#side-swarm", SideBlock)
        children = self.child_runs()
        if not children:
            if self.query_one("#views", ContentSwitcher).current == "view-swarm":
                self._switch_view("journal")
        else:
            swarm_lines: list[Text] = [
                line if isinstance(line, Text) else self._styled(line)
                for line in self._swarm_lines(children)
            ]
            self.query_one("#view-swarm", BlockJournal).set_lines(swarm_lines)
        self._apply_view_tab_fit()
        if self.operation is None:
            panel.update("")
            return
        runs = self._operation_agent_runs()
        active = [run for run in runs if run.status is AgentRunStatus.RUNNING]
        if not active:
            panel.entries = []
            panel.row_ids = []
            panel.update("")
            return
        panel.entries = [f"{run.id} · {self._agent_activity(run)}" for run in active]
        panel.row_ids = ["" for _ in active]
        lines = Text()
        lines.append(
            f"{self.translator.t('side.swarm')} · {len(active)}\n",
            style=self.paint("dim accent"),
        )
        if self._rail_compact:
            panel.update(lines)
            return
        for run in active[:6]:
            activity = self._agent_activity(run)
            lines.append("▶ ", style=self.paint("risk-mid"))
            lines.append(f"{activity[:26]}", style=self.paint("text"))
            lines.append("\n")
        if len(active) > 6:
            lines.append(f"+{len(active) - 6}\n", style=self.paint("dim text-faint"))
        panel.tooltip = "\n".join(
            f"{run.id} | {self._agent_activity(run)} | {run.status.value}"
            for run in active[:8]
        )
        panel.update(lines)

    def _agent_activity_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """One event scan per chrome generation, not one scan per member."""
        if self.operation is None:
            return {}, {}
        operation_id = self.operation.id

        def build() -> tuple[dict[str, str], dict[str, str]]:
            intent_ids: dict[str, str] = {}
            steps: dict[str, str] = {}
            for event in self.service.events(operation_id):
                if event.event_type == "agent.run.start":
                    intent_id = str(event.payload.get("intent_id") or "")
                    if intent_id:
                        intent_ids[str(event.payload.get("run_id"))] = intent_id
                elif event.event_type == "agent.step":
                    title = str(event.payload.get("title") or "")
                    if title:
                        steps[str(event.payload.get("run_id"))] = title
            return intent_ids, steps

        return self._chrome_cached("agent_activity", build)

    def _agent_activity(self, run: AgentRun) -> str:
        """Current tool, else the worker's intent or latest observed step."""
        tool = self._agent_now_tool(run.task_id or "")
        if tool:
            return tool
        if self.operation is None:
            return run.specialization.value
        intent_ids, steps = self._agent_activity_maps()
        selected_intent_id = intent_ids.get(run.id)
        if selected_intent_id:
            try:
                return str(self.graph.get(selected_intent_id).text())
            except Exception:  # noqa: BLE001 - stale projection
                pass
        return steps.get(run.id) or run.specialization.value

    def _swarm_lines(self, runs: list[AgentRun]) -> list[str | Text]:
        """Live and finished child sessions behind the dynamic SWARM tab."""
        active = sum(run.status is AgentRunStatus.RUNNING for run in runs)
        queued = 0
        completed = sum(run.status is AgentRunStatus.COMPLETED for run in runs)
        failed = sum(
            run.status in {AgentRunStatus.FAILED, AgentRunStatus.BUDGET_EXCEEDED}
            for run in runs
        )
        lines: list[str | Text] = [
            Text(
                self.translator.t("swarm.title", active=active, total=len(runs)),
                style=self.paint("bold $accent-alt"),
            ),
            Text(
                f"active={active} queued={queued} completed={completed} failed={failed}",
                style=self.paint(self._DIM_STYLE),
            ),
            Text(self.translator.t("swarm.interaction"), style=self.paint(self._DIM_STYLE)),
        ]
        notes: dict[str, str] = {}
        if self.operation is not None:
            for event in self.service.events(self.operation.id):
                if event.event_type != "agent.note":
                    continue
                run_id = str(event.payload.get("run_id", ""))
                notes[run_id] = (
                    f"{event.payload.get('key')}={str(event.payload.get('value'))[:160]}"
                )
        pinned = [run for run in runs if run.status is AgentRunStatus.RUNNING]
        history = [run for run in runs if run.status is not AgentRunStatus.RUNNING]
        hidden_history = max(0, len(history) - 8)
        visible = [*pinned, *history[-8:]]
        for run in visible:
            running = run.status is AgentRunStatus.RUNNING
            tool = self._agent_activity(run) if running else ""
            mark, token = status_mark(run.status.value)
            lines.append(
                Text.assemble(
                    (f"{mark} ", self.paint(token)),
                    entity_span(run.id, "agent", run.id, base_style=self.paint("accent")),
                    (
                        f" | {run.status.value} | {run.specialization.value} | {run.task_id}",
                        self.paint("text"),
                    ),
                    (f" · {tool[:24]}" if tool else "", self.paint("dim text-faint")),
                )
            )
            if notes.get(run.id):
                lines.append(Text(f"  {notes[run.id]}", style=self.paint(self._DIM_STYLE)))
        if hidden_history:
            lines.append(
                Text(f"+{hidden_history} earlier sessions", style=self.paint(self._DIM_STYLE))
            )
        return lines

    def _is_service_key(self, name: str) -> bool:
        """Provider and tool keys belong to settings, not to LOOT."""
        # OAuth logins and tool keys stored by env name are settings, not loot
        if name.endswith("-access-token") or name.endswith(("_api_key", "_api_token", "_org_id")):
            return True
        try:
            for provider in self.models.list_providers():
                if provider.get("secret_name") == name:
                    return True
        except Exception:  # noqa: BLE001 - providers are optional
            pass
        return name in {entry.env_name.lower() for entry in CATALOGUE}

    def _chrome_cached(self, key: str, loader: Callable[[], _ChromeT]) -> _ChromeT:
        """Reuse a per-operation chrome summary unless invalidation marked it dirty."""
        operation = self.operation
        if operation is None:
            return loader()
        return self._chrome_cached_for(operation.id, key, loader)

    def _chrome_cached_for(
        self, operation_id: str, key: str, loader: Callable[[], _ChromeT]
    ) -> _ChromeT:
        runtime = self._runtimes.get(operation_id)
        dirty = runtime is not None and runtime.has_dirty("chrome")
        cache = self._chrome_cache.setdefault(operation_id, {})
        if not dirty and key in cache:
            return cast(_ChromeT, cache[key])
        value = loader()
        cache[key] = value
        return value

    def _operation_agent_runs(self, operation_id: str | None = None) -> list[Any]:
        target = operation_id or (self.operation.id if self.operation is not None else "")
        if not target:
            return []
        return self._chrome_cached_for(
            target, "agent_runs", lambda: self.agents.list_runs(target)
        )

    def _successful_run_hosts(self) -> set[str]:
        """Hosts named by recent successful tools, across every parameter kind."""
        from samurai_ai.tui.killchain import hosts_in

        if self.operation is None:
            return set()
        operation_id = self.operation.id
        return self._chrome_cached(
            "run_hosts",
            lambda: hosts_in(
                json.dumps(run.parameters, ensure_ascii=False, default=str)
                for run in self.execution.list_runs(operation_id)[-40:]
                if run.exit_code == 0
            ),
        )

    def _refresh_side_blocks(self, *, force: bool = True) -> None:
        """TARGETS: responsive hosts with access levels. LOOT: flags and secrets."""
        from samurai_ai.tui.killchain import available_targets

        if force and self.operation is not None:
            cache = self._chrome_cache.setdefault(self.operation.id, {})
            for key in ("run_hosts", "access_rows", "loot_entries", "loot_signature"):
                cache.pop(key, None)
        scope_block = self.query_one("#side-access", SideBlock)
        loot_block = self.query_one("#side-creds", SideBlock)
        if self.operation is None:
            scope_block.entries = []
            loot_block.entries = []
            scope_block.update("")
            loot_block.update("")
            return
        targets = available_targets(self.operation.scope, self._successful_run_hosts())
        # A confirmed fact may report an access level for a reached host; that
        # level annotates the target row — it is situational context, not loot.
        levels = {row.host: row.level for row in self._access_rows()}
        scope_block.row_ids = [f"scope:{target}" for target in targets]
        scope_block.entries = list(targets)
        lines = Text()
        lines.append(self.translator.t("side.access") + "\n", style=self.paint("dim accent"))
        if self._rail_compact:
            lines.append(f"{len(targets)}\n", style=self.paint("bold $text"))
            scope_block.update(lines)
        elif not targets:
            lines.append(self.translator.t("side.access-empty"), style=self.paint("dim text-faint"))
        if not self._rail_compact:
            for target in targets[: SideBlock.LIMIT]:
                lines.append("● ", style=self.paint("success"))
                lines.append(target, style=self.paint("text"))
                level = levels.get(target)
                if level:
                    lines.append(f" · {level}", style=self.paint("dim"))
                lines.append("\n")
        if not self._rail_compact and len(targets) > SideBlock.LIMIT:
            lines.append(
                self.translator.t("side.more", left=len(targets) - SideBlock.LIMIT),
                style=self.paint("accent"),
            )
        scope_block.update(lines)

        entries = self._loot_entries()
        loot_block.row_ids = [entry.source_id for entry in entries]
        loot_block.entries = [entry.label for entry in entries]
        secrets = Text()
        secrets.append(self.translator.t("side.creds") + "\n", style=self.paint("dim accent"))
        if self._rail_compact:
            secrets.append(f"{len(entries)}\n", style=self.paint("bold $text"))
            loot_block.update(secrets)
            self._export_loot_files()
            return
        if not entries:
            secrets.append(
                self.translator.t("side.creds-empty"), style=self.paint("dim text-faint")
            )
        for entry in entries[: SideBlock.LIMIT]:
            mark = {"flag": "⚑ ", "secret": "· "}.get(entry.kind, "· ")
            secrets.append(mark, style=self.paint("success" if entry.kind == "flag" else "dim"))
            secrets.append(entry.label, style=self.paint("text"))
            if entry.used:
                secrets.append(" ✚", style=self.paint("success"))
            secrets.append("\n")
        if len(entries) > SideBlock.LIMIT:
            secrets.append(
                self.translator.t("side.more", left=len(entries) - SideBlock.LIMIT),
                style=self.paint("accent"),
            )
        loot_block.update(secrets)
        self._export_loot_files()

    def _export_loot_files(self) -> None:
        """Refresh the private on-disk snapshot only when LOOT changed."""
        if self.operation is None:
            return
        operation_id = self.operation.id
        self.loot_export.root = default_loot_root(self._cwd)
        signature = self._chrome_cached(
            "loot_signature", lambda: self.loot_export.signature(operation_id)
        )
        if signature == self._loot_exported_signature:
            return
        try:
            self.loot_export.export(self.operation.id)
        except Exception as exc:  # noqa: BLE001 - export must not stop the operation
            error = str(exc)
            if error != self._loot_export_error:
                self._loot_export_error = error
                self._write_dim(self.translator.t("loot.export-error", error=error))
            return
        self._loot_export_error = ""
        self._loot_exported_signature = signature

    def _access_rows(self) -> list[Any]:
        """Typed current access takes precedence over legacy fact keywords."""
        from samurai_ai.tui.killchain import access_rows_with_capabilities

        if self.operation is None:
            return []
        operation = self.operation
        return self._chrome_cached(
            "access_rows",
            lambda: access_rows_with_capabilities(
                [
                    (str(node.payload.get("summary") or node.text()), node.id)
                    for node in self.graph.for_operation(operation.id)
                    if node.kind is NodeKind.FACT
                    and node.state is NodeState.CONFIRMED
                ],
                operation.scope,
                self.phases.access_snapshot(operation.id),
            ),
        )

    def _loot_entries(self) -> list[LootEntry]:
        """LOOT as domain rows: flags and non-service secrets — nothing else.

        Reached hosts and access levels are situational context (they live on
        the TARGETS board and the kill chain), not loot, so they never enter
        this list. Each row carries the id of what proves it, so a click
        reaches the source instead of a copy of the shown string; secrets are
        listed by name and their value stays masked until copied.
        """

        if self.operation is None:
            return []
        operation = self.operation

        def build() -> list[LootEntry]:
            entries: list[LootEntry] = []
            if operation.mode is OperationMode.CTF_HTB:
                for flag in self.ctf.list_flags(operation.id):
                    entries.append(
                        LootEntry(
                            kind="flag",
                            label=flag.value,
                            source_id=f"artifact:{flag.proof_artifact_id}"
                            if flag.proof_artifact_id
                            else f"flag:{flag.id}",
                            at=flag.created_at.strftime("%H:%M"),
                            secret=True,
                        )
                    )
            for meta in self.vault.list_metadata(operation.id):
                if self._is_service_key(meta.name):
                    continue
                entries.append(
                    LootEntry(
                        kind="secret",
                        label=meta.name,
                        source_id=f"secret:{meta.name}",
                        at=meta.created_at.strftime("%H:%M"),
                        secret=True,
                        used=self._secret_used(meta.name),
                    )
                )
            return entries

        return self._chrome_cached("loot_entries", build)

    def _secret_used(self, name: str) -> bool:
        """Whether a run already consumed the secret — a used credential reads so."""
        if self.operation is None:
            return False
        needle = f"secret:{name}"
        events = self.service.repository.events(self.operation.id)
        return any(needle in str(event.payload) for event in events)

    def _open_loot_source(self, source_id: str) -> None:
        """Click on a LOOT row: open what proves it, not a copy of its text."""
        kind, _, ref = source_id.partition(":")
        if kind == "artifact":
            self.action_inspect_full("artifact", ref)
            return
        if kind == "fact":
            self.action_inspect_full("node", ref)
            return
        if kind == "flag":
            self._write_dim(self.translator.t("loot.flag", flag=ref))
            return
        if kind == "secret":
            self._write_dim(self.translator.t("loot.secret", name=ref))
            return
        self._write_dim(self.translator.t("inspect.unknown", kind=kind, ref=ref))

    def _show_side_list(self, target: str, entries: list[str]) -> None:
        """The full SCOPE or LOOT list behind the «ещё N…» row."""
        from samurai_ai.tui.screens import PickerScreen

        title_key = {
            "scope": "side.scope-title",
            "swarm": "side.swarm-title",
        }.get(target, "side.loot-title")
        picks = [(str(index), entry, "") for index, entry in enumerate(entries)]
        self.push_screen(
            PickerScreen(self.translator, title_key, "side.list-hint", "side.list-empty", picks)
        )

    def _killchain(self) -> Any:
        """The stage rail for the current operation; empty when there is none."""
        from samurai_ai.tui.killchain import KillChain

        if self.operation is None:
            return KillChain((), "", "", 0, 0)
        return self._chrome_cached("killchain", self._build_killchain)

    def _build_killchain(self) -> Any:
        from samurai_ai.tui.killchain import nodes_to_payloads, phase_for

        if self.operation is None:
            raise RuntimeError("operation missing")
        plan = self.kernel.get_current_plan(self.operation.id)
        tasks = list(plan.tasks) if plan else []
        gate_total = len(plan.gates) if plan else 0
        gate_passed = sum(1 for gate in plan.gates if gate.status.value == "passed") if plan else 0
        findings = self.kernel.kernel.list_findings(self.operation.id)
        verified = sum(1 for f in findings if f.evidence_ids)
        flags = self.ctf.list_flags(self.operation.id)
        challenge = self._challenge_flag_total()
        facts = nodes_to_payloads(self.graph.for_operation(self.operation.id))
        levels = self._impact_levels(self.operation.id)
        intent_texts = [
            node.text()
            for node in self.graph.for_operation(self.operation.id)
            if node.kind is NodeKind.INTENT and node.state in (NodeState.OPEN, NodeState.RUNNING)
        ]
        chain = phase_for(
            self.operation.mode,
            tasks,
            fact_payloads=facts,
            impact_levels=levels,
            intent_texts=intent_texts,
            flag_count=len(flags),
            flag_total=challenge,
            verified_findings=verified,
            gate_passed=gate_passed,
            gate_total=gate_total,
        )
        chain = replace(
            chain,
            achieved_phase=self.phases.achieved_phase(self.operation.id, chain.phases),
            reported_phase=self.phases.reported_phase(self.operation.id, chain.phases),
        )
        self._phase_override = self.phases.active(self.operation.id)
        if self._phase_override and self._phase_override[0] in chain.phases:
            return replace(chain, current=self._phase_override[0])
        return chain

    def _challenge_flag_total(self) -> int:
        """How many flags the challenge has, when the operation is one."""
        try:
            challenge = self.ctf.get_challenge(self.operation.id)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - a non-CTF operation has none
            return 0
        return 2 if challenge is not None else 0

    def _impact_levels(self, operation_id: str) -> list[str]:
        return [
            str(event.payload.get("level"))
            for event in self.service.events(operation_id)
            if event.event_type == "impact.attempt" and event.payload.get("level")
        ]

    def _phase_label(self, phase: str) -> str:
        """Stage names stay English in every locale — they are terms of art."""
        return phase.replace("-", " ")

    def _show_operations(self) -> None:
        """`/operations`: the full list — switch, rename or delete any of them.

        Only the latest operation opens as a tab on startup, so earlier ones are
        otherwise unreachable; this is the keyboard way in (no mouse needed).
        """
        current = self.operation.id if self.operation else None
        rows: list[dict[str, Any]] = []
        for operation in self.service.list_all():
            busy = any(
                run.status is AgentRunStatus.RUNNING for run in self.agents.list_runs(operation.id)
            )
            rows.append(
                {
                    "id": operation.id,
                    "label": operation.name or operation.id,
                    "busy": busy,
                    "open": operation.id in self._open_tabs,
                }
            )
        if not rows:
            self._write_dim(self.translator.t("operations.empty"), process=False)
            return
        self.push_screen(
            OperationsScreen(self.translator, rows, current), self._on_operations_choice
        )

    def _on_operations_choice(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            return
        action, operation_id = choice
        if action == "open":
            if operation_id not in self._open_tabs:
                self._open_tabs.append(operation_id)
            self._open_operation(operation_id)
            self._refresh_operations_strip()
            return
        if action == "delete":
            self._request_delete_operation(operation_id)
            return
        if action == "rename":
            self.run_worker(self._rename_operation(operation_id), exclusive=False)

    def _tab_menu(self, operation_id: str, label: str) -> None:
        """Right-click on a tab: rename it, or close it (alone or with others)."""
        self.push_screen(
            TabMenuScreen(self.translator, label, others=len(self._open_tabs) > 1),
            lambda choice: self._on_tab_menu(choice, operation_id),
        )

    def _on_tab_menu(self, choice: str | None, operation_id: str) -> None:
        if choice is None:
            return
        from samurai_ai.tui.screens.tab_menu import CLOSE, CLOSE_OTHERS, DELETE, RENAME

        if choice == RENAME:
            self.run_worker(self._rename_operation(operation_id), exclusive=False)
            return
        if choice == CLOSE:
            self._close_operation_by_id(operation_id)
            return
        if choice == DELETE:
            self._request_delete_operation(operation_id)
            return
        if choice == CLOSE_OTHERS:
            targets = [other for other in self._open_tabs if other != operation_id]
            if any(other in self._runtimes and self._runtimes[other].is_busy for other in targets):
                self._write_dim(self.translator.t("chat.close-busy"))
                return
            for other in targets:
                runtime = self._runtimes.pop(other, None)
                if runtime is not None:
                    self._discard_runtime(runtime)
                self._tab_states.pop(other, None)
                self._operation_tab_cache.pop(other, None)
            self._open_tabs = [operation_id]
            if self.operation is None or self.operation.id != operation_id:
                self._open_operation(operation_id)
            self._refresh_operations_strip()

    async def _rename_operation(self, operation_id: str) -> None:
        """Give the operation (and its tab) a new name."""
        answer = await self.push_screen_wait(
            ArgumentScreen(self.translator, self.translator.t("tabmenu.name-prompt"))
        )
        if not answer or not answer.strip():
            return
        try:
            self.service.rename(operation_id, answer.strip())
        except Exception as exc:  # noqa: BLE001 - shown, not raised
            self._write_line(f"[rename] {exc}")
            return
        if self.operation is not None and self.operation.id == operation_id:
            self.operation = self.service.get(operation_id)
        self._invalidate_operation_tab(operation_id)
        self._refresh_chrome()

    def _invalidate_operation_tab(self, operation_id: str) -> None:
        self._operation_tab_cache.pop(operation_id, None)

    def _ensure_strip_widgets(self, strip: Horizontal) -> None:
        if self._strip_widgets_ready:
            return
        draft = OperationTab("", self.translator.t("home.draft"), current=True)
        draft.add_class("operation-tab")
        draft.add_class("operation-tab-current")
        self.perf.record_operation_tab_created()
        strip.mount(draft)
        self.perf.record_operation_tab_mounted()
        draft.display = False
        self._strip_draft_tab = draft
        overflow = OperationOverflow("", classes="operation-overflow")
        overflow.tooltip = self.translator.t("operations.title")
        strip.mount(overflow)
        overflow.display = False
        self._strip_overflow = overflow
        self._strip_widgets_ready = True

    def _refresh_operations_strip(
        self, *, width: int | None = None, lightweight: bool = False
    ) -> None:
        """Recent operations and a draft, updated through keyed persistent tabs."""
        self.perf.record_strip_refresh()
        container = self.query_one("#operations-strip", Horizontal)
        strip = self.query_one("#operation-tabs", Horizontal)
        if self.operation is not None and self.operation.id not in self._open_tabs:
            self._open_tabs.append(self.operation.id)
        container.display = True
        self._ensure_strip_widgets(strip)
        current_id = self.operation.id if self.operation else ""
        width = (self.size.width or 120) if width is None else width
        label_width = 18 if width < 80 else 24
        open_ids = list(self._open_tabs)
        for stale_id in [item for item in self._operation_tabs if item not in open_ids]:
            stale = self._operation_tabs.pop(stale_id)
            self._operation_tab_cache.pop(stale_id, None)
            try:
                stale.remove()
            except Exception:  # noqa: BLE001 - already detached during teardown
                pass
        entries: list[tuple[OperationTab, int, str]] = []
        for op_id in open_ids:
            runtime = self._runtimes.get(op_id)
            dirty_strip = runtime is not None and runtime.has_dirty("strip")
            cache = self._operation_tab_cache.get(op_id)
            if cache is None:
                cwd: str | None = None
                if op_id == current_id and self.operation is not None:
                    name = self.operation.name or op_id
                    cwd = str(runtime._cwd) if runtime is not None else None
                elif runtime is not None and runtime.operation is not None:
                    name = runtime.operation.name or op_id
                    cwd = str(runtime._cwd)
                elif lightweight:
                    continue
                else:
                    try:
                        operation = self.service.get(op_id)
                    except OperationNotFoundError:
                        continue
                    name = operation.name or op_id
                cache = _OperationTabCache(name=name, cwd=cwd)
                self._operation_tab_cache[op_id] = cache
            else:
                if op_id == current_id and self.operation is not None:
                    current_name = self.operation.name or op_id
                    if current_name != cache.name:
                        cache.name = current_name
                    if runtime is not None:
                        cache.cwd = str(runtime._cwd)
                elif dirty_strip and runtime is not None and runtime.operation is not None:
                    runtime_name = runtime.operation.name or op_id
                    if runtime_name != cache.name:
                        cache.name = runtime_name
            if lightweight:
                if cache.cwd is None and runtime is not None:
                    cache.cwd = str(runtime._cwd)
            else:
                if cache.cwd is None:
                    cache.cwd = self.settings.get_value(f"tui.operation.cwd.{op_id}") or ""
                if cache.agent_busy is None or dirty_strip:
                    runs = self._operation_agent_runs(op_id)
                    cache.agent_busy = any(
                        run.status is AgentRunStatus.RUNNING for run in runs
                    )
                if dirty_strip and runtime is not None:
                    runtime.clear_dirty({"strip"})
            full_label = cache.name
            label_text = Text(full_label)
            label_text.truncate(label_width, overflow="ellipsis")
            running = bool(cache.agent_busy) or bool(runtime and runtime._chat_busy)
            approvals = runtime.approval_count if runtime is not None else 0
            unread_completion = bool(runtime and runtime._unread_completion)
            unread_error = bool(runtime and runtime._unread_error)
            notice = ""
            if approvals:
                notice = self.translator.t("tabmenu.approval", count=approvals)
            elif unread_error:
                notice = self.translator.t("tabmenu.error")
            elif unread_completion:
                notice = self.translator.t("tabmenu.new")
            activity = (
                runtime._current_tool[:24]
                if running and runtime is not None and width >= 100
                else ""
            )
            tab = self._operation_tabs.get(op_id)
            if tab is None:
                tab = OperationTab(
                    op_id,
                    str(label_text),
                    busy=running,
                    current=op_id == current_id,
                    approvals=approvals,
                    unread_completion=unread_completion,
                    unread_error=unread_error,
                    activity=activity,
                    notice=notice,
                )
                tab.add_class("operation-tab")
                if op_id == current_id:
                    tab.add_class("operation-tab-current")
                self._operation_tabs[op_id] = tab
                self.perf.record_operation_tab_created()
                strip.mount(tab)
                self.perf.record_operation_tab_mounted()
            else:
                if tab.update_summary(
                    str(label_text),
                    busy=running,
                    current=op_id == current_id,
                    approvals=approvals,
                    unread_completion=unread_completion,
                    unread_error=unread_error,
                    activity=activity,
                    notice=notice,
                ):
                    self.perf.record_operation_tab_updated()
            cwd = cache.cwd or ""
            tooltip = "\n".join(
                part
                for part in (full_label, cwd, self.translator.t("tabmenu.hint"))
                if part
            )
            if tab.tooltip != tooltip:
                tab.tooltip = tooltip
            entries.append(
                (tab, tab.render_label(str(label_text)).cell_len + 4, op_id)
            )

        draft = self._strip_draft_tab
        overflow = self._strip_overflow
        assert draft is not None and overflow is not None
        draft_label = self.translator.t("home.draft")
        if draft.label != draft_label:
            draft.label = draft_label
            draft.update(draft.render_label(draft_label))
        show_draft = self.operation is None
        if draft.display != show_draft:
            draft.display = show_draft
        draft_width = draft.render_label(draft_label).cell_len + 4 if show_draft else 0

        # Reserve room for + and a possible overflow picker. The active tab is
        # pinned; inactive tabs yield first instead of disappearing off-screen.
        used = draft_width + 12
        visible: set[str] = set()
        for tab, tab_width, op_id in entries:
            if tab.current:
                used += tab_width
                visible.add(op_id)
        hidden = 0
        for tab, tab_width, op_id in entries:
            if tab.current:
                continue
            if used + tab_width <= width:
                used += tab_width
                visible.add(op_id)
            else:
                hidden += 1
        for tab, _tab_width, op_id in entries:
            show = op_id in visible
            if tab.display != show:
                tab.display = show
        overflow_label = f"+{hidden} ▾" if hidden else ""
        if overflow.display != bool(hidden):
            overflow.display = bool(hidden)
        if overflow.tooltip != self.translator.t("operations.title"):
            overflow.tooltip = self.translator.t("operations.title")
        if overflow_label != self._strip_overflow_label:
            self._strip_overflow_label = overflow_label
            if overflow_label:
                overflow.update(overflow_label)
        order_ids: list[str] = []
        ordered_widgets: list[Widget] = []
        if show_draft:
            order_ids.append("")
            ordered_widgets.append(draft)
        for tab, _tab_width, op_id in entries:
            if op_id in visible:
                order_ids.append(op_id)
                ordered_widgets.append(tab)
        order = tuple(order_ids)
        if order != self._strip_visible_order:
            self._strip_visible_order = order
            for widget in ordered_widgets:
                strip.move_child(widget, before=overflow)

    def _close_operation_by_id(self, operation_id: str) -> None:
        self._unload_operation_by_id(operation_id, delete=False)

    def _request_delete_operation(self, operation_id: str) -> None:
        """Open the destructive boundary; a close never reaches service.delete."""
        runtime = self._runtimes.get(operation_id)
        if runtime is not None and runtime.is_busy:
            self._write_dim(self.translator.t("chat.close-busy"))
            return
        try:
            operation = self.service.get(operation_id)
        except OperationNotFoundError:
            self._open_tabs = [op for op in self._open_tabs if op != operation_id]
            self._refresh_operations_strip()
            return
        self.push_screen(
            DeleteOperationScreen(self.translator, operation.name or operation.id),
            lambda confirmed: self._on_delete_confirmed(operation_id, confirmed),
        )

    def _on_delete_confirmed(self, operation_id: str, confirmed: bool) -> None:
        if not confirmed:
            self.restore_focus()
            return
        self._unload_operation_by_id(operation_id, delete=True)

    def _unload_operation_by_id(self, operation_id: str, *, delete: bool) -> None:
        """Atomically unload one idle tab, deleting its record only on request."""
        runtime = self._runtimes.get(operation_id)
        # Recheck after the confirm: a background turn may have started meanwhile.
        if runtime is not None and runtime.is_busy:
            self._write_dim(self.translator.t("chat.close-busy"))
            return
        active = self.operation is not None and self.operation.id == operation_id
        journal = runtime.journal if runtime is not None else None
        cwd = runtime._cwd if runtime is not None else self._cwd
        if runtime is not None:
            persist_results = getattr(runtime, "_persist_background_results", None)
            if callable(persist_results):
                persist_results()
        self._tab_states.pop(operation_id, None)
        self._operation_tab_cache.pop(operation_id, None)
        self._runtimes.pop(operation_id, None)
        self._open_tabs = [op for op in self._open_tabs if op != operation_id]
        if delete:
            try:
                self.service.delete(operation_id)
            except OperationNotFoundError:
                pass
        if runtime is not None:
            self._discard_runtime(runtime, remove_journal=bool(self._open_tabs))
        message = self.translator.t("chat.deleted" if delete else "chat.closed", name=operation_id)
        if active and self._open_tabs:
            remaining = self.service.get(self._open_tabs[-1])
            self._activate_runtime(self._ensure_runtime(remaining))
            self._write_dim(message, process=False)
            self._refresh_chrome()
            return
        if active:
            # Reuse the idle DOM journal for the single empty draft runtime.
            fresh = OperationRuntime(self, None, cwd)
            if journal is not None:
                self._bind_runtime_journal(fresh, journal)
                journal.clear()
            self._active_runtime = fresh
            fresh._write_welcome()
            self._switch_view("journal")
        self._write_dim(message, process=False)
        self._refresh_chrome()

    def _evidence_summary(self) -> EvidenceSummary:
        """Current proof facts only; no phase ownership is invented for findings."""
        from samurai_ai.tui.killchain import summarize_evidence

        if self.operation is None:
            return summarize_evidence((), artifact_count=0)
        operation_id = self.operation.id

        def build() -> EvidenceSummary:
            findings = list(self.kernel.kernel.list_findings(operation_id))
            stale = {
                finding.id
                for finding in findings
                if finding.evidence_ids and self._evidence_stale(finding.id)
            }
            return summarize_evidence(
                findings,
                artifact_count=len(self.kernel.kernel.list_artifacts(operation_id)),
                stale_finding_ids=stale,
            )

        return self._chrome_cached("evidence", build)

    def _evidence_rail_parts(
        self, summary: EvidenceSummary, *, short: bool = False
    ) -> tuple[Text, list[tuple[str, str]]]:
        """Proof links remain present even when phase labels must shrink."""
        line = Text()
        entries: list[tuple[str, str]] = []
        if not (summary.candidates or summary.validated or summary.artifacts):
            return line, entries
        separator = self._glyph("separator")
        if short:
            line.append(" ")
        else:
            line.append(f" {self._glyph('rail')} ", style=self.paint("border"))
        findings = self.kernel.kernel.list_findings(self.operation.id) if self.operation else []
        if summary.candidates:
            candidate = next(
                finding
                for finding in findings
                if finding.status in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING)
            )
            line.append_text(
                entity_span(
                    ("" if short else "? ")
                    + self.translator.t(
                        "rail.candidate-short" if short else "rail.candidate",
                        count=summary.candidates,
                    ),
                    "finding",
                    candidate.id,
                    base_style=self.paint("warning"),
                )
            )
            entries.append(("finding", candidate.id))
        if summary.validated:
            validated = next(
                finding
                for finding in findings
                if finding.status
                in (FindingStatus.VALIDATED, FindingStatus.REPORTED, FindingStatus.FIXED)
            )
            line.append_text(
                entity_span(
                    ("" if short else f" {separator} {self._glyph('complete')} ")
                    + (" " if short else "")
                    + self.translator.t(
                        "rail.validated-short" if short else "rail.validated",
                        count=summary.validated,
                    ),
                    "finding",
                    validated.id,
                    base_style=self.paint("success"),
                )
            )
            entries.append(("finding", validated.id))
        if summary.artifacts and self.operation is not None:
            artifact = self.kernel.kernel.list_artifacts(self.operation.id)[0]
            line.append_text(
                entity_span(
                    (" " if short else f" {separator} ")
                    + self.translator.t("rail.artifacts", count=summary.artifacts),
                    "artifact",
                    artifact.id,
                    base_style=self.paint("accent-alt"),
                )
            )
            entries.append(("artifact", artifact.id))
        if summary.stale:
            marker = self._glyph("stale")
            line.append(
                (" " if short else f" {separator} {marker}{' ' if marker else ''}")
                + self.translator.t("rail.stale"),
                style=self.paint("warning"),
            )
        return line, entries

    def _compact_phase_line(
        self,
        views: Any,
        counter: Text,
        summary: EvidenceSummary,
        current: Any,
    ) -> Text:
        """Shrink phase prose, never proof, blockers or evidence drill-down."""
        line = Text()
        short = self.size.width < 100
        evidence, _ = self._evidence_rail_parts(summary, short=short)
        marker_names = {
            PhaseState.COMPLETE: "complete",
            PhaseState.ACTIVE: "active",
            PhaseState.BLOCKED: "blocked",
            PhaseState.READY: "ready",
            PhaseState.NOT_STARTED: "pending",
        }
        for view in views:
            style = {
                PhaseState.COMPLETE: "success",
                PhaseState.ACTIVE: "bold risk-mid",
                PhaseState.BLOCKED: "bold danger",
                PhaseState.READY: "bold success",
                PhaseState.NOT_STARTED: "dim text-faint",
            }[view.state]
            phase = self._phase_label(view.phase)
            marker = self._glyph(marker_names[view.state])
            label = f"{marker}{phase[:1].upper()}" if short else f"{marker} {phase}"
            line.append_text(entity_span(label, "phase", view.phase, base_style=self.paint(style)))
            line.append(" ")
        if not evidence or not short:
            line.append_text(counter)
        if current is not None and current.state is PhaseState.BLOCKED:
            line.append(
                " " + self.translator.t("rail.blocked-short")
                if short
                else f" · blocked: {current.reason}",
                style=self.paint("danger"),
            )
        if current is not None and current.missing:
            line.append(
                " " + self.translator.t("rail.missing-short") if short else " · missing",
                style=self.paint("warning"),
            )
        line.append_text(evidence)
        line.truncate(max(1, self.size.width - 2), overflow="crop")
        return line

    def _refresh_killchain(self, *, force: bool = True) -> None:
        """Draw the rail from proven state, with the current phase's exit gap."""
        from samurai_ai.tui.killchain import phase_views

        if force and self.operation is not None:
            cache = self._chrome_cache.setdefault(self.operation.id, {})
            for key in (
                "killchain",
                "killchain_tasks",
                "killchain_gates",
                "artifact_names",
                "coverage",
                "evidence",
            ):
                cache.pop(key, None)
        widget = self.query_one("#killchain", EvidenceRail)
        rail_entries: list[tuple[str, str]] = []
        chain = self._killchain()
        if not chain or self.size.width < 60:
            widget.display = False
            widget.set_entries([])
            return
        widget.display = True
        views = phase_views(
            chain,
            self._killchain_tasks(),
            gates=self._killchain_gates(),
            artifacts=self._artifact_names(),
        )
        current_phase = chain.current
        if current_phase != self._stage_label:
            self._stage_label = current_phase
            self._stage_since = time.monotonic()
            goal = self._current_goal()
            self._stage_steps = goal.spent_steps if goal is not None else 0
            self._stage_nudged = False
        compact = self.size.width < self._COMPACT_WIDTH
        line = Text()
        separator = self._glyph("separator")
        for view in views:
            style = {
                PhaseState.COMPLETE: "success",
                PhaseState.ACTIVE: "bold risk-mid",
                PhaseState.BLOCKED: "bold danger",
                PhaseState.READY: "bold success",
                PhaseState.NOT_STARTED: "dim text-faint",
            }[view.state]
            marker_name = {
                PhaseState.COMPLETE: "complete",
                PhaseState.ACTIVE: "active",
                PhaseState.BLOCKED: "blocked",
                PhaseState.READY: "ready",
                PhaseState.NOT_STARTED: "pending",
            }[view.state]
            label = f"{self._glyph(marker_name)} {self._phase_label(view.phase)} "
            line.append_text(entity_span(label, "phase", view.phase, base_style=self.paint(style)))
            rail_entries.append(("phase", view.phase))
            if view.state in (PhaseState.ACTIVE, PhaseState.READY) and not compact:
                hint = self.translator.t(f"killchain.exit.{view.phase}")
                if hint != f"killchain.exit.{view.phase}":
                    line.append(f"{separator} {hint} ", style=self.paint("dim text-faint"))
                if view.goal:
                    line.append(f"{separator} {view.goal} ", style=self.paint("dim text-faint"))
        current = next((view for view in views if view.phase == chain.current), None)
        if current is not None and current.state is PhaseState.BLOCKED:
            line.append(
                f"{separator} {self._glyph('blocked')} {current.reason} ",
                style=self.paint("danger"),
            )
        if current is not None and current.missing:
            line.append(
                f"{separator} "
                + self.translator.t("killchain.missing", items=", ".join(current.missing)),
                style=self.paint("dim warning"),
            )
        coverage = None if compact else self._coverage_counts()
        if coverage is not None and coverage[1]:
            line.append(
                f" {self._glyph('rail')} "
                + self.translator.t("killchain.coverage", done=coverage[0], total=coverage[1]),
                style=self.paint("dim text-faint"),
            )
        summary = self._evidence_summary()
        evidence, evidence_entries = self._evidence_rail_parts(summary)
        line.append_text(evidence)
        rail_entries.extend(evidence_entries)
        counter = Text()
        if chain.counter_label:
            total = f"/{chain.counter_total}" if chain.counter_total else ""
            line.append(self._glyph("rail") + " ")
            counter = Text(
                f"{self.translator.t('killchain.counter.' + chain.counter_label)} "
                f"{chain.counter_done}{total}",
                style=self.paint("accent"),
            )
            line.append_text(counter)
        if not compact:
            if chain.achieved_phase:
                line.append(f" · achieved={chain.achieved_phase}", style=self.paint("success"))
            if chain.reported_phase:
                line.append(f" · reported={chain.reported_phase}", style=self.paint("accent-alt"))
        if line.cell_len > self.size.width - 2:
            line = self._compact_phase_line(views, counter, summary, current)
        widget.update(line)
        widget.set_entries(rail_entries)
        if chain.current and chain.current != self._killchain_phase:
            previous, self._killchain_phase = self._killchain_phase, chain.current
            if previous:
                self._killchain_moved(previous, chain.current)

    def _open_evidence_rail_entry(self, kind: str, ref: str) -> None:
        """Keyboard and mouse share the same existing read-only drill-down."""
        if kind == "phase":
            self._open_phase_board(ref)
            return
        self.action_inspect_full(kind, ref)

    def _coverage_counts(self) -> tuple[int, int] | None:
        """(covered, total) over surface and check classes, for the rail."""
        from samurai_ai.tui.coverage import (
            check_rows,
            domain_snapshot,
            summarise,
            surface_rows,
        )
        from samurai_ai.tui.killchain import scope_rows

        if self.operation is None:
            return None
        operation = self.operation

        def build() -> tuple[int, int] | None:
            snapshot = domain_snapshot(self)
            if snapshot is not None:
                return snapshot.covered, snapshot.total
            touched = self._successful_run_hosts()
            rules = scope_rows(operation.scope, touched)
            targets = [
                *[row.rule for row in rules if not row.excluded and not row.note],
                *operation.scope.excludes,
            ]
            excluded = list(operation.scope.excludes)
            rows = [
                *surface_rows(targets, touched, excluded),
                *check_rows(self._killchain_tasks()),
            ]
            return summarise(rows)

        return self._chrome_cached("coverage", build)

    def _killchain_moved(self, previous: str, current: str) -> None:
        """A phase change is a domain fact: it is journaled, not just drawn."""
        if self.operation is not None:
            self.service.repository.append_event(
                OperationEvent(
                    operation_id=self.operation.id,
                    event_type="killchain.phase",
                    payload={"from": previous, "to": current, "source": "evidence"},
                )
            )
        self._write_dim(
            self.translator.t(
                "killchain.moved",
                **{"from": self._phase_label(previous), "to": self._phase_label(current)},
            ),
            process=False,
        )

    def _killchain_tasks(self) -> list[Any]:
        if self.operation is None:
            return []
        operation_id = self.operation.id

        def build() -> list[Any]:
            plan = self.kernel.get_current_plan(operation_id)
            return list(plan.tasks) if plan else []

        return self._chrome_cached("killchain_tasks", build)

    def _killchain_gates(self) -> list[tuple[str, str]]:
        """Gate names with their status, for the phase blocked by a failed one."""
        if self.operation is None:
            return []
        operation_id = self.operation.id

        def build() -> list[tuple[str, str]]:
            plan = self.kernel.get_current_plan(operation_id)
            if plan is None:
                return []
            return [(gate.name, gate.status.value) for gate in plan.gates]

        return self._chrome_cached("killchain_gates", build)

    def _artifact_names(self) -> list[str]:
        """Requirement strings already satisfied by an artifact of the operation."""
        if self.operation is None:
            return []
        operation_id = self.operation.id

        def build() -> list[str]:
            names: list[str] = []
            for artifact in self.kernel.kernel.list_artifacts(operation_id):
                if artifact.requirement:
                    names.append(artifact.requirement)
                names.append(artifact.kind.value)
            return names

        return self._chrome_cached("artifact_names", build)

    def _refresh_welcome(self, *, width: int | None = None, height: int | None = None) -> None:
        welcome = self.query_one("#welcome", Static)
        body = self.query_one("#body", Horizontal)
        command_input = self.query_one("#command-input", Input)
        if self.operation is not None:
            welcome.display = False
            body.display = True
            command_input.placeholder = self.translator.t("input.placeholder")
            return
        welcome.display = True
        body.display = False
        command_input.placeholder = self.translator.t("input.home-placeholder")
        directory = f"{self._short_cwd()} · {self.translator.t('home.current-directory')}"
        welcome.update(
            startup_home(
                width=self.size.width if width is None else width,
                height=self.size.height if height is None else height,
                ascii_only=self._ascii_enabled(),
                version=__version__,
                cwd=directory,
                note=self.translator.t("home.note"),
                paint=self.paint,
            )
        )

    def _refresh_composer_metadata(
        self, *, width: int | None = None, warm: bool = False
    ) -> None:
        model: str | None
        if self._route_model:
            model = self._route_model
        elif warm and self._default_model_loaded:
            model = self._default_model_value
        else:
            self._default_model_value = self.models.default_model()
            self._default_model_loaded = True
            model = self._default_model_value
        if not warm or not self._default_reasoning_loaded:
            self._default_reasoning_value = self.models.default_reasoning_effort()
            self._default_reasoning_loaded = True
        provider = ""
        if model:
            provider = model.split("/", 1)[0] if "/" in model else ""
        health = self._provider_health.get(provider, "unchecked") if provider else "unchecked"
        health_label = self.translator.t(f"connect.health-{health}") if provider and health else ""
        self.query_one("#composer-meta", Static).update(
            composer_metadata(
                width=max(0, (self.size.width if width is None else width) - 4),
                model_id=model,
                reasoning=self._default_reasoning_value or "off",
                health=health,
                health_label=health_label,
                no_model_label=self.translator.t("status.no-model"),
                paint=self.paint,
            )
        )

    def _open_latest_operation(self) -> None:
        latest = self.service.latest()
        if latest is None:
            self._write_line(self.translator.t("welcome.no-last"))
            return
        self._activate_runtime(self._ensure_runtime(latest))

    def _refresh_hint_bar(self) -> None:
        """The keys that matter in this screen and run state, from the live map."""
        bar = self.query_one("#hint-bar", Static)
        context = context_for(self.screen, chat_busy=self._chat_busy)
        if context != "modal" and self.query_one("#views", ContentSwitcher).current == "view-scope":
            context = "scope"
        modal_hints = getattr(self.screen, "HINT_KEYS", None)
        bar.update(
            render_hints(
                context,
                self.keymap,
                self.translator.t,
                width=max(0, self.size.width - 2),
                modal_hints=modal_hints or GENERIC_MODAL_HINTS,
                shell_running=bool(self._shell_running),
            )
        )

    def _cost_text(self) -> str:
        """Spend per model; a route with no tariff on file shows `n/a`."""
        parts = [
            f"{model_id.split('/')[-1].split('@')[0]} ${amount:.4f}"
            for model_id, amount in self._run_costs.items()
            if amount or model_id not in self._run_cost_unknown
        ]
        for model_id in sorted(self._run_cost_unknown):
            name = model_id.split("/")[-1].split("@")[0]
            parts.append(f"{name} n/a")
        return " · ".join(parts)

    def action_show_status_inspector(self) -> None:
        """F2: secondary telemetry without crowding the primary status line."""
        model = self._active_chat_model() or self.translator.t("status.no-model")
        reasoning = self.models.default_reasoning_effort() or "off"
        operation = self.operation
        operation_lines = (
            [
                f"id: {operation.id}",
                f"name: {operation.name}",
                f"mode: {operation.mode.value}",
                f"status: {operation.status.value}",
            ]
            if operation is not None
            else [self.translator.t("status.no-operation")]
        )
        usage_lines = [
            f"cwd: {self._short_cwd()}",
            f"model: {model}",
            f"reasoning: {reasoning}",
            f"context: {self._ctx_tokens}/{self._context_limit() or '—'}",
            f"cache: {self._cache_share:.0%}",
            f"tokens: {self._glyph('up')}{self._sent_tokens} "
            f"{self._glyph('down')}{self._recv_tokens} Σ{self._run_tokens}",
            f"cost: {self._cost_text() or '—'}",
            f"version: {__version__}",
        ]
        engine_lines = self._engine_status_lines(operation.id if operation else None)
        self.push_screen(
            InspectorScreen(
                self.translator,
                self.translator.t("status.inspector-title"),
                [
                    (self.translator.t("status.inspector-operation"), operation_lines),
                    (self.translator.t("status.inspector-engine"), engine_lines),
                    (self.translator.t("status.inspector-usage"), usage_lines),
                ],
                {},
            )
        )

    def _next_action(self) -> NextAction | None:
        """Read current objects only; this selector never advances domain state."""
        if self.operation is None:
            return None
        operation_id = self.operation.id
        candidates: list[NextAction] = []
        for approval in self.kernel.kernel.list_approvals(
            operation_id, status=ApprovalStatus.PENDING
        ):
            candidates.append(NextAction("approval", approval.id, approval.action))
        for blocker in self.reviewers.open_blockers(operation_id):
            candidates.append(NextAction("blocker", blocker.id, blocker.text))
        for finding in self.kernel.kernel.list_findings(operation_id):
            if finding.status in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
                candidates.append(NextAction("validation", finding.id, finding.title))
        plan = self.kernel.get_current_plan(operation_id)
        if plan is not None:
            for task in plan.tasks:
                if task.status is TaskStatus.BLOCKED:
                    candidates.append(NextAction("blocker", f"task:{task.id}", task.title))
            for gate in plan.gates:
                if gate.status is GateStatus.PENDING and all(
                    self.kernel.kernel.artifact_exists(operation_id, requirement, gate_id=gate.id)
                    for requirement in gate.required_artifacts
                ):
                    candidates.append(NextAction("gate", gate.id, gate.name))
        for index, (title, status) in enumerate(self._turn_todo):
            if status != "done":
                candidates.append(NextAction("todo", f"turn:{index}", title))
        intents = [
            node
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.INTENT
        ]
        for state in (NodeState.RUNNING, NodeState.OPEN):
            intent = next((node for node in reversed(intents) if node.state is state), None)
            if intent is not None:
                title = str(intent.payload.get("next_test") or intent.text())
                candidates.append(NextAction("intent", intent.id, title))
        if plan is not None:
            for task in plan.tasks:
                if task.status not in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS):
                    continue
                if self.operation.goal and task.title.strip() == self.operation.goal.strip():
                    continue
                candidates.append(NextAction("todo", f"task:{task.id}", task.title))
        return choose_next_action(candidates)

    def action_next_action(self) -> None:
        self._open_next_action()

    def _open_next_action(self) -> None:
        action = self._next_action()
        if action is None:
            self._write_dim(self.translator.t("next.none"))
            return
        if action.kind == "approval":
            self._inspect_full("approval", action.ref)
            return
        if action.kind == "validation":
            self._inspect_full("finding", action.ref)
            return
        if action.kind == "gate":
            self._open_phase_board(action.ref)
            return
        if action.kind == "intent":
            self.action_inspect_full("node", action.ref)
            return
        if action.ref.startswith("task:"):
            self._show_task_board(action.ref.removeprefix("task:"))
            return
        if action.kind == "todo":
            self._switch_view("view-hunt")
            return
        self.push_screen(
            InspectorScreen(
                self.translator,
                action.title,
                [(self.translator.t("next.blocker"), [action.title])],
                {},
            )
        )

    def _refresh_next_action(self) -> None:
        item = self.query_one("#strip-next", Static)
        action = self._chrome_cached("next_action", self._next_action)
        item.display = action is not None
        if action is None:
            return
        item.update(
            Text(
                self.translator.t("next.label", label=action.title),
                style=self.paint("bold accent-alt"),
            )
        )
        item.tooltip = self.translator.t("next.open-hint")

    def _refresh_chrome(self, *, render_view: bool = True, warm: bool = False) -> None:
        if not warm and self.operation is not None:
            self._chrome_cache.pop(self.operation.id, None)
        self._sync_thinking()
        self._refresh_activity_bar()
        self._refresh_hint_bar()
        self._refresh_queue_bar()
        self._refresh_operations_strip()
        self._refresh_killchain(force=not warm)
        self._refresh_welcome()
        self.query_one("#brand", Static).update(self._brand_text())
        self.query_one("#tab-chat", Tab).label = self._chat_tab_label()
        current_view = self._logical_view(
            str(self.query_one("#views", ContentSwitcher).current or "journal")
        )
        self._mark_current_view(current_view)
        workspace = Text.assemble(
            (self.translator.t("side.workspace"), self.paint("dim text-faint")),
            ("\n" + self._short_cwd(), self.paint("accent")),
        )
        if not self._directory_trusted():
            workspace.append(self.translator.t("trust.untrusted-marker"), self.paint("warning"))
        self.query_one("#side-workspace", Static).update(workspace)
        self._refresh_swarm_panel()
        self._refresh_side_blocks(force=not warm)
        self._refresh_composer_metadata(warm=warm)
        self._render_status_bar(tick=warm)
        self._refresh_ops_strip()
        self._refresh_hunt_tab()
        switcher = self.query_one("#views", ContentSwitcher)
        current = self._logical_view(str(switcher.current or "journal"))
        if render_view and current != "journal":
            self._render_view(current)
        if self._active_runtime is not None:
            self._active_runtime.clear_dirty()

    def _render_status_bar(self, *, tick: bool = False) -> None:
        """Render primary status; the 1 Hz tick reuses cached static values."""
        if not tick:
            self._status_mode = self._permission_mode
            self._status_plan_mode = self._plan_mode
            self._status_autonomy = self._autonomy_enabled()
            self._status_context_limit = self._context_limit()
            self._status_ascii = self._ascii_enabled()
        mode = self._status_mode
        compact = self.size.width < self._NARROW_WIDTH
        ascii_enabled = self._status_ascii

        def g(name: str) -> str:
            return glyph(name, ascii_only=ascii_enabled)

        segments: list[StatusSegment] = []
        mode_text = Text()
        mode_text.append(
            g("dot"),
            style=self.paint(
                {
                    PermissionMode.ASK: "success",
                    PermissionMode.YOLO: "risk-mid",
                    PermissionMode.NEVER: "danger",
                }[mode]
            ),
        )
        mode_text.append(f" {mode.value}")
        if self._status_plan_mode:
            mode_text.append(" · plan", style=self.paint("$accent"))
        if self._status_autonomy:
            mode_text.append(" · auto", style=self.paint("bold risk-mid"))
        segments.append(StatusSegment(mode_text, 20))
        limit = self._status_context_limit
        if limit:
            ratio = self._ctx_tokens / limit
            token = "success" if ratio < 0.6 else ("risk-mid" if ratio < 0.85 else "danger")
            if compact:
                context_text = f"ctx {ratio:.0%}"
            else:
                filled = min(10, round(ratio * 10))
                cells = [g("bar-full")] * filled + [g("bar-empty")] * (10 - filled)
                if tick and self._motion_enabled and self._ctx_tokens:
                    edge = min(filled, 9)
                    cells[edge] = (
                        "~" if ascii_enabled else "▒"
                    ) if self._status_frame % 2 else cells[edge]
                context_text = (
                    "".join(cells)
                    + f" {format_tokens(self._ctx_tokens)}/{format_tokens(limit)}"
                )
            segments.append(StatusSegment(Text(context_text, style=self.paint(token)), 10))
        elif self._ctx_tokens:
            context_text = f"ctx {self._ctx_tokens}" if compact else f"ctx {self._ctx_tokens} tok"
            segments.append(StatusSegment(Text(context_text), 10))
        engine_progress = getattr(self, "_engine_progress", None)
        if engine_progress is not None:
            bar_text = engine_bar_text(self.translator, engine_progress)
            if bar_text:
                state_value = str(getattr(engine_progress.state, "value", ""))
                state_token = {
                    "stalled": "risk-mid",
                    "needs_attention": "danger",
                    "completed": "success",
                }.get(state_value, "$accent")
                if tick and state_value == "active":
                    bar_text = (
                        spinner(self._engine_spin_frame, ascii_only=ascii_enabled)
                        + " "
                        + bar_text
                    )
                segments.append(
                    StatusSegment(
                        Text(bar_text, style=self.paint(state_token)), 25, min_width=8
                    )
                )
                if not compact:
                    hud = (
                        f"r{getattr(engine_progress, 'round_number', 0)} "
                        f"q{getattr(engine_progress, 'ready_count', 0)} "
                        f"▶{getattr(engine_progress, 'running_count', 0)} "
                        f"!{getattr(engine_progress, 'failure_count', 0)}"
                    )
                    segments.append(
                        StatusSegment(Text(hud, style=self.paint("dim text-dim")), 0)
                    )
        if self._turn_started is not None:
            elapsed = int(time.monotonic() - self._turn_started)
            segments.append(
                StatusSegment(
                    Text(
                        f"{g('clock')} {elapsed // 60}:{elapsed % 60:02d}",
                        style=self.paint("$accent"),
                    ),
                    0,
                )
            )
            if self._running_tools > 1:
                segments.append(
                    StatusSegment(
                        Text(
                            f"{g('tool')} {self._running_tools}{g('parallel')}",
                            style=self.paint("dim $text-dim"),
                        ),
                        0,
                    )
                )
            elif self._current_tool:
                tool_length = 16 if compact else 32
                segments.append(
                    StatusSegment(
                        Text(
                            f"{g('tool')} {self._current_tool[:tool_length]}",
                            style=self.paint("dim $text-dim"),
                        ),
                        0,
                    )
                )
        notices = len(self.query_one("#journal", BlockJournal).notices)
        if notices:
            segments.append(
                StatusSegment(
                    Text(f"{g('notice')} {notices}", style=self.paint("bold $accent-alt")),
                    0,
                )
            )
        segments.append(StatusSegment(Text("/help"), 40))
        bar = render_status(segments, max(0, self.size.width - 2))
        self.query_one("#status-bar", Static).update(bar)

    def _status_tick(self) -> None:
        """While a turn or engine runs the bar stays alive without SQLite polls."""
        if self._active_runtime is not None:
            self._present_pending_prompt(self._active_runtime)
        if self._turn_started is not None:
            self._status_frame += 1
            self._render_status_bar(tick=True)
            self._refresh_operations_strip(lightweight=True)
            self._watch_stage_stall()
            return
        progress = getattr(self._active_runtime, "_engine_progress", None)
        if progress is not None and str(getattr(progress.state, "value", "")) == "active":
            self._engine_spin_frame += 1
            self._status_frame += 1
            self._render_status_bar(tick=True)

    def _watch_stage_stall(self) -> None:
        """A stage that does not move while steps burn needs a re-plan, not patience."""
        if self._stage_nudged or not self._stage_label or self._stage_since == 0:
            return
        if time.monotonic() - self._stage_since < self._STAGE_STALL_SECONDS:
            return
        goal = self._current_goal()
        if goal is None or goal.spent_steps - self._stage_steps < self._STAGE_STALL_STEPS:
            return
        self._stage_nudged = True
        minutes = int((time.monotonic() - self._stage_since) / 60)
        self._write_dim(
            self.translator.t(
                "killchain.stalled",
                stage=self._stage_label,
                minutes=minutes,
                steps=goal.spent_steps - self._stage_steps,
            )
        )
        self._steer_queue.append(
            SteerItem(self.translator.t("killchain.stalled-note", stage=self._stage_label))
        )

    def _refresh_hunt_tab(self) -> None:
        """Primary operation views plus an adaptive specialized selector."""
        # the scope tab edits the contract, so it only shows with an operation
        self.query_one("#tab-scope", Tab).display = self.operation is not None
        # loot (findings, creds, flags) is per-operation too
        self.query_one("#tab-loot", Tab).display = self.operation is not None
        self._apply_view_tab_fit()

    def _refresh_goal_strip(self, item: Static) -> None:
        goal = self._current_goal()
        if goal is None:
            item.display = False
            return
        item.update(
            Text(
                self.translator.t(
                    f"goal.strip.{goal.state.value}",
                    steps=f"{goal.spent_steps}/{goal.budget_steps}",
                    seconds=f"{goal.spent_seconds}/{goal.budget_seconds}",
                ),
                style=self.paint("$accent"),
            )
        )
        item.tooltip = goal.objective
        item.display = True

    def _current_goal(self) -> Goal | None:
        if self.operation is None:
            return None
        return self.goals.current(self.operation.id)

    def _agent_now_text(self, task_id: str) -> str:
        """What the active agent does right now: its latest tool in flight."""
        tool = self._agent_now_tool(task_id)
        if not tool:
            return ""
        return str(self.translator.t("strip.agent-now", tool=tool))

    def _agent_now_tool(self, task_id: str) -> str:
        """Latest tool id in flight for one agent task, without formatting."""
        if self.operation is None:
            return ""
        runs = [
            run
            for run in self.execution.list_runs(self.operation.id)
            if run.task_id == task_id and run.status.value in ("running", "queued")
        ]
        if not runs:
            return ""
        return str(runs[-1].tool_id or "")

    def _context_limit(self) -> int:
        """The active model's context window, or 0 when unknown.

        An operator override wins: a registered limit can lag behind the real
        deployment (a 65k entry on a 1M model). The model is the one the chat
        is actually on: after a handoff or /model that is not the default."""
        model_id = self._active_chat_model()
        if not model_id:
            return 0
        override = self.settings.get_value(f"model.context_limit.{model_id}")
        if override:
            try:
                return max(0, int(override))
            except ValueError:
                pass
        try:
            model, _ = self.models.resolve_model(model_id)
        except Exception:  # noqa: BLE001 - an unknown model has no gauge
            return 0
        return model.context_limit

    def _refresh_ops_strip(self) -> None:
        agents_item = self.query_one("#strip-agents", Static)
        todo_item = self.query_one("#strip-todo", Static)
        task_item = self.query_one("#strip-task", Static)
        goal_item = self.query_one("#strip-goal", Static)
        next_item = self.query_one("#strip-next", Static)
        self._refresh_next_action()
        if not self.operation:
            for item in (agents_item, todo_item, task_item, goal_item, next_item):
                item.display = False
            return
        if self.operation.goal:
            # the goal fills what the other strip items left, not a fixed 60
            limit = max(30, self.size.width - 60)
            goal_text = self.operation.goal
            shown = goal_text if len(goal_text) <= limit else goal_text[: limit - 1] + "…"
            goal_item.update(Text("◎ " + shown, style=self.paint("$accent")))
            goal_item.tooltip = self.operation.goal
            goal_item.display = True
        else:
            self._refresh_goal_strip(goal_item)
        operation_id = self.operation.id
        runs = self._operation_agent_runs(operation_id)
        if runs:
            active = self._active_spawn(operation_id)
            running = sum(1 for run in runs if run.status == AgentRunStatus.RUNNING)
            if active is not None:
                agents_item.update(
                    Text(
                        self.translator.t("strip.subagent", run=active.run_id, task=active.task_id)
                        + self._agent_now_text(active.task_id),
                        style=self.paint("$accent-alt"),
                    )
                )
            else:
                agents_item.update(
                    Text(
                        self.translator.t("strip.agents", running=running, total=len(runs)),
                        style=self.paint("$accent-alt"),
                    )
                )
            agents_item.tooltip = "\n".join(
                f"{run.id} | {run.task_id} | {run.status.value}" for run in runs[-8:]
            )
            agents_item.display = True
        else:
            agents_item.display = False
        checklist = getattr(self, "_turn_todo", [])
        if checklist:
            done_steps = sum(1 for _, status in checklist if status == "done")
            current_step = next(
                (title for title, status in checklist if status == "in_progress"),
                next((title for title, status in checklist if status != "done"), ""),
            )
            todo_item.update(
                Text(
                    self.translator.t("strip.checklist", done=done_steps, total=len(checklist))
                    + (f" · {current_step}" if current_step else ""),
                    style=self.paint("$accent"),
                )
            )
            todo_item.add_class("strip-checklist")
            todo_item.tooltip = "\n".join(f"{s} | {title}" for title, s in checklist)
            todo_item.display = True
        tasks = self._killchain_tasks()
        if not tasks:
            todo_item.display = False
            task_item.display = False
            return
        if not checklist:
            done = sum(1 for task in tasks if task.status in (TaskStatus.DONE, TaskStatus.SKIPPED))
            todo_item.update(
                Text(
                    self.translator.t("strip.todo", done=done, total=len(tasks)),
                    style=self.paint("$accent"),
                )
            )
            todo_item.remove_class("strip-checklist")
            todo_item.tooltip = "\n".join(
                f"{task.id} | {task.status.value} | {task.title}" for task in tasks
            )
            todo_item.display = True
        running_intent = next(
            (
                node
                for node in reversed(self.graph.for_operation(operation_id))
                if node.kind is NodeKind.INTENT and node.state is NodeState.RUNNING
            ),
            None,
        )
        current = next((task for task in tasks if task.status == TaskStatus.IN_PROGRESS), None)
        if running_intent is not None:
            action = str(running_intent.payload.get("next_test") or running_intent.text())
            tool = self._agent_now_tool(running_intent.task_id)
            label = f"{tool} · {action}" if tool else action
            task_item.update(Text(f"▸ {label[:90]}", style=self.paint("$warning")))
            task_item.tooltip = f"{running_intent.id} | {running_intent.text()}"
            task_item.display = True
        elif current is not None:
            task_item.update(Text(f"▸ {current.title}", style=self.paint("$warning")))
            task_item.tooltip = f"{current.id} | risk={current.risk_class.value}"
            task_item.display = True
        else:
            task_item.display = False

    def _show_settings(self) -> None:
        """Provider keys for tools: stored once here, injected by env name."""
        from samurai_ai.services.tool_keys import CATALOGUE, key_state, set_key

        states = {entry.env_name: key_state(self.vault, entry.env_name) for entry in CATALOGUE}
        self.push_screen(
            SettingsScreen(
                self.translator,
                states,
                lambda env_name, value: set_key(self.vault, env_name, value, by=self._actor()),
                lambda env_name: set_key(self.vault, env_name, ""),
                max_tool_rounds=self._max_tool_rounds(),
                on_save_limit=self._save_max_tool_rounds,
            )
        )
        self._write_line("[settings] " + self.translator.t("settings.opened"))

    def _save_max_tool_rounds(self, raw: str) -> None:
        """The rounds ceiling from /settings; a bad value is a note, not a crash."""
        try:
            value = int(raw)
        except ValueError:
            self._write_dim(self.translator.t("settings.rounds-bad", value=raw))
            return
        self.settings.set_value("tui.max_tool_rounds", str(value))
        self._write_dim(self.translator.t("settings.rounds-set", value=self._max_tool_rounds()))

    def _provider_oauth(self, provider_id: str) -> None:
        """`/oauth <provider>`: device-code login, token lands in the vault."""
        provider_id = provider_id.strip()
        if not provider_id:
            self._write_dim(self.translator.t("oauth.usage"))
            return
        issuer = self.settings.get_value(f"model.oauth.{provider_id}.issuer") or ""
        client_id = self.settings.get_value(f"model.oauth.{provider_id}.client_id") or ""
        if not issuer or not client_id:
            self._write_dim(self.translator.t("oauth.not-configured", provider=provider_id))
            return
        self.run_worker(self._run_oauth(provider_id, issuer, client_id), exclusive=False)

    async def _run_oauth(self, provider_id: str, issuer: str, client_id: str) -> None:
        from samurai_ai.services import provider_oauth

        def transport(url: str, form: dict[str, str]) -> tuple[int, dict[str, object]]:
            import json as _json
            import urllib.parse
            import urllib.request

            body = urllib.parse.urlencode(form).encode()
            request = urllib.request.Request(url, data=body, headers={"Accept": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.status, _json.loads(response.read() or b"{}")
            except urllib.error.HTTPError as exc:
                return exc.code, _json.loads(exc.read() or b"{}")

        prompt = await asyncio.to_thread(provider_oauth.begin, transport, issuer, client_id)
        self._write_line(self.translator.t("oauth.open", url=prompt.verification_url))
        self._write_line(self.translator.t("oauth.code", code=prompt.user_code))
        try:
            token = await asyncio.to_thread(
                provider_oauth.wait_for_token, transport, issuer, client_id, prompt
            )
        except provider_oauth.DeviceFlowError as exc:
            self._write_line(f"[oauth] {exc}")
            return
        self.vault.add(f"{provider_id}-access-token", token, created_by=self._actor())
        self._write_dim(self.translator.t("oauth.saved", provider=provider_id))
        self._refresh_chrome()

    def _show_model_picker(self) -> None:
        """`/model`: switch inside the active/default provider without a catalog detour."""
        current = self._active_chat_model()
        try:
            provider_id = parse_model_id(current)[0] if current else ""
        except ModelError:
            provider_id = ""
        if provider_id:
            try:
                self.models.registry.get_provider(provider_id)
            except ModelNotFoundError:
                provider_id = ""
        if not provider_id:
            self._show_connect()
            return
        self.run_worker(
            self._open_model_picker(provider_id, return_to_connect=False),
            exclusive=True,
        )

    def _show_connect(self) -> None:
        """`/connect`: manage providers and credentials."""
        self.run_worker(self._open_connect(), exclusive=True)

    async def _open_connect(self, status_text: str = "") -> None:
        """Step one of /connect: pick a provider (or a custom endpoint)."""
        providers = self.models.list_providers()
        for provider in providers:
            provider["custom"] = bool(
                self.models.endpoints is not None
                and self.models.endpoints.get(str(provider["id"])) is not None
            )
        self._key_secret_by_provider = {
            provider["id"]: provider["secret_name"]
            for provider in providers
            if provider["secret_name"]
        }
        current = self._active_chat_model()
        try:
            current_provider = parse_model_id(current)[0] if current else None
        except ModelError:
            current_provider = None
        self.push_screen(
            ConnectScreen(
                self.translator,
                providers,
                current_provider,
                status_text=status_text,
                health_by_provider=dict(self._provider_health),
                on_test=self._start_provider_health,
                on_edit=self._edit_provider,
                on_remove=self._remove_provider,
            ),
            self._on_provider_chosen,
        )

    def _begin_provider_health(self, provider_id: str) -> int:
        generation = self._provider_health_generation.get(provider_id, 0) + 1
        self._provider_health_generation[provider_id] = generation
        self._provider_health[provider_id] = "checking"
        self.call_after_refresh(self._refresh_composer_metadata)
        return generation

    def _settle_provider_health(self, provider_id: str, generation: int, state: str) -> bool:
        if self._provider_health_generation.get(provider_id) != generation:
            return False
        self._provider_health[provider_id] = state
        self.call_after_refresh(self._refresh_composer_metadata)
        if isinstance(self.screen, ConnectScreen):
            self.screen.update_provider_health(provider_id, state)
        return True

    def _reset_provider_health(self, provider_id: str) -> None:
        generation = self._provider_health_generation.get(provider_id, 0) + 1
        self._provider_health_generation[provider_id] = generation
        self._settle_provider_health(provider_id, generation, "unchecked")

    def _start_provider_health(self, provider_id: str) -> None:
        if self._provider_health.get(provider_id) == "checking":
            return
        generation = self._begin_provider_health(provider_id)
        if isinstance(self.screen, ConnectScreen):
            self.screen.update_provider_health(provider_id, "checking")
        self.run_worker(self._run_provider_health(provider_id, generation), exclusive=False)

    async def _run_provider_health(self, provider_id: str, generation: int) -> None:
        error = ""
        try:
            result = await asyncio.to_thread(self.models.health, provider_id)
            state = "healthy" if result["healthy"] else "unavailable"
        except asyncio.CancelledError:
            self._settle_provider_health(provider_id, generation, "unchecked")
            return
        except Exception as exc:  # noqa: BLE001 - health is an operator diagnostic
            state = "unavailable"
            error = discovery_error_text(self.translator, exc)
        if not self._settle_provider_health(provider_id, generation, state):
            return
        if isinstance(self.screen, ConnectScreen):
            self.screen.set_status(error)

    def _on_provider_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice is None:
            self.query_one("#command-input", Input).focus()
            return
        action, provider_id = choice
        if action == "custom":
            if self._custom_endpoint_screen is None or self._custom_endpoint_screen.editing:
                self._custom_endpoint_screen = CustomEndpointScreen(
                    self.translator, self.models, self.vault, self.settings
                )
            self.push_screen(
                self._custom_endpoint_screen,
                self._on_custom_endpoint_done,
            )
            return
        if action == "key":
            self.run_worker(self._ask_provider_key(provider_id), exclusive=False)
            return
        self.run_worker(self._open_model_picker(provider_id), exclusive=True)

    def _edit_provider(self, provider_id: str) -> None:
        if self.models.endpoints is None:
            return
        endpoint = self.models.endpoints.get(provider_id)
        if endpoint is None:
            return
        if isinstance(self.screen, ConnectScreen):
            self.screen.dismiss(None)
        screen = self._custom_endpoint_screen
        if screen is None or not screen.editing or screen.initial_provider_id != provider_id:
            screen = CustomEndpointScreen(
                self.translator,
                self.models,
                self.vault,
                self.settings,
                initial=endpoint,
            )
            self._custom_endpoint_screen = screen
        self.push_screen(screen, self._on_custom_endpoint_done)

    def _remove_provider(self, provider_id: str) -> None:
        if self.models.endpoints is None:
            return
        endpoint = self.models.endpoints.get(provider_id)
        if endpoint is None:
            return
        default_model = self.models.default_model()
        route_model = self._route_model

        def belongs_to_provider(model_id: str | None) -> bool:
            try:
                return bool(model_id and parse_model_id(model_id)[0] == provider_id)
            except ModelError:
                return False

        repair_default = belongs_to_provider(default_model)
        reset_route = belongs_to_provider(route_model)
        picks: list[tuple[str, str, str]] = []
        actions: dict[str, str | None] = {}
        if repair_default:
            replacements = [
                model.id for model in self.models.list_models() if model.provider_id != provider_id
            ]
            for index, model_id in enumerate(replacements):
                pick_id = f"replacement-{index}"
                actions[pick_id] = model_id
                picks.append(
                    (
                        pick_id,
                        self.translator.t("connect.remove-replace", model=model_id),
                        "",
                    )
                )
            actions["reset"] = None
            picks.append(("reset", self.translator.t("connect.remove-reset"), ""))
        else:
            actions["confirm"] = None
            picks.append(
                (
                    "confirm",
                    self.translator.t("connect.remove-confirm", id=provider_id),
                    "",
                )
            )

        def on_choice(choice: str | None) -> None:
            if choice is not None and choice in actions:
                self._confirm_remove_provider(
                    provider_id,
                    repair_default=repair_default,
                    reset_route=reset_route,
                    replacement=actions[choice],
                )

        self.push_screen(
            PickerScreen(
                self.translator,
                "connect.remove-title",
                "connect.remove-hint",
                "connect.remove-empty",
                picks,
            ),
            on_choice,
        )

    def _confirm_remove_provider(
        self,
        provider_id: str,
        *,
        repair_default: bool,
        reset_route: bool,
        replacement: str | None,
    ) -> None:
        try:
            self.models.remove_endpoint_cascade(
                provider_id,
                repair_default=repair_default,
                replacement=replacement,
            )
        except Exception as exc:  # noqa: BLE001 - the transaction leaves the snapshot intact
            if isinstance(self.screen, ConnectScreen):
                self.screen.set_status(self.translator.t("connect.remove-failed", error=str(exc)))
            return
        if reset_route:
            self._reset_model_route("provider_removed")
        self._reset_provider_health(provider_id)
        if isinstance(self.screen, ConnectScreen):
            active_model = self._active_chat_model()
            try:
                self.screen.current_provider = (
                    parse_model_id(active_model)[0] if active_model else None
                )
            except ModelError:
                self.screen.current_provider = None
            self.screen.remove_provider(provider_id)
            self.screen.set_status(self.translator.t("connect.removed", id=provider_id))
        self._write_dim(self.translator.t("connect.removed", id=provider_id))
        self._refresh_chrome()

    async def _open_model_picker(self, provider_id: str, *, return_to_connect: bool = True) -> None:
        """Open one provider's models immediately, then finish cancellable discovery."""
        known_models = list(self.models.list_models(provider_id))
        curated_ids = {model.id for model in self.models.registry.static_models}
        curated_models = [model for model in known_models if model.id in curated_ids]
        model_ids = [model.id for model in known_models]
        configured_current = self._active_chat_model()
        try:
            same_provider = bool(
                configured_current and parse_model_id(configured_current)[0] == provider_id
            )
        except ModelError:
            same_provider = False
        current = configured_current if same_provider else None
        if current and current not in model_ids:
            model_ids.append(current)
        reasoning_by_model = {
            model_id: stored
            for model_id in model_ids
            if (stored := self.settings.get_value(f"model.reasoning_effort.{model_id}"))
            in REASONING_LEVELS
        }
        reasoning = (
            reasoning_by_model.get(current or "") or self.models.default_reasoning_effort() or "off"
        )
        default_reasoning = self.models.default_reasoning_effort() or "off"
        provider_family = self.models.registry.get_provider(provider_id).api_family.value
        health_generation = self._begin_provider_health(provider_id)
        screen = ModelPickerScreen(
            self.translator,
            model_ids,
            current,
            reasoning,
            current_marker=self.translator.t("model.current-marker"),
            reasoning_by_model=reasoning_by_model,
            provider_id=provider_id,
            allow_back=return_to_connect,
            discovery_pending=True,
            model_details={model.id: model for model in curated_models},
            default_reasoning=default_reasoning,
            provider_family=provider_family,
        )
        self.push_screen(screen, self._on_model_chosen)
        try:
            screen.cancel_discovery = get_current_worker().cancel
        except NoActiveWorker:
            pass

        discovery_notice = ""
        try:
            discovered = await asyncio.to_thread(self.models.discover_models, provider_id)
            self._discovered_models[provider_id] = frozenset(model.id for model in discovered)
            self._settle_provider_health(provider_id, health_generation, "healthy")
            for model in discovered:
                if model.id not in model_ids:
                    model_ids.append(model.id)
        except asyncio.CancelledError:
            self._settle_provider_health(provider_id, health_generation, "unchecked")
            return
        except Exception as exc:  # noqa: BLE001 - discovery is best-effort
            self._settle_provider_health(provider_id, health_generation, "unavailable")
            discovery_notice = discovery_error_text(self.translator, exc)

        if screen not in self.screen_stack:
            return
        if not model_ids and return_to_connect and self.screen is screen:
            self._write_line("[model] " + self.translator.t("model.empty"))
            screen.dismiss(None)
            await self._open_connect(discovery_notice)
            return
        if not model_ids:
            self._write_line("[model] " + self.translator.t("model.empty"))
            discovery_notice = discovery_notice or self.translator.t("model.empty")
        screen.apply_discovery(model_ids, discovery_notice)

    def _active_chat_model(self) -> str | None:
        return self._route_model or self.models.default_model()

    def _reset_model_route(self, reason: str) -> None:
        if self.operation is not None:
            self.model_routing.reset(self.operation.id, reason=reason)
        self._route_model = None

    def _handle_experiment_command(self, argument: str) -> None:
        action = argument.strip()
        if self.operation is None:
            self._write_dim(self.translator.t("experiment.no-operation"), process=False)
            return
        operation_id = self.operation.id
        if not action:
            state = self.experiments.state(operation_id)
            if state is None:
                self._write_dim(self.translator.t("experiment.none"), process=False)
                return
            self._write_dim(self._experiment_status_text(state), process=False)
            return
        if action == "off":
            try:
                self.experiments.pause(operation_id)
            except ExperimentError as exc:
                self._write_line(f"[error] {exc}")
                return
            self._write_dim(self.translator.t("experiment.paused"), process=False)
            return
        if self._chat_busy:
            self._write_dim(self.translator.t("experiment.busy"), process=False)
            return
        if action == "resume":
            try:
                self.experiments.resume(operation_id)
            except ExperimentError as exc:
                self._write_line(f"[error] {exc}")
                return
            self._start_chat(self.translator.t("experiment.resume-prompt"))
            return
        if not action.startswith("start "):
            self._write_dim(self.translator.t("experiment.usage"), process=False)
            return
        head, separator, command = action[6:].partition(" | ")
        parts = head.strip().split()
        if not separator or len(parts) != 3 or not command.strip():
            self._write_dim(self.translator.t("experiment.usage"), process=False)
            return
        metric, raw_direction, raw_limit = parts
        try:
            direction = MetricDirection(raw_direction)
            limit = int(raw_limit)
            if not 1 <= limit <= 20:
                raise ValueError("limit must be 1-20")
        except ValueError as exc:
            self._write_line(f"[error] {exc}")
            return
        self.run_worker(self._start_experiment(metric, direction, limit, command), exclusive=False)

    async def _start_experiment(
        self, metric: str, direction: MetricDirection, limit: int, command: str
    ) -> None:
        if self.operation is None:
            return
        operation_id = self.operation.id
        allowed = await self.push_screen_wait(
            AccessPromptScreen(self.translator, f"shell.exec: {command}", "r3")
        )
        if not allowed:
            return
        try:
            approval = self.kernel.request_approval(
                operation_id, "tool.run shell.exec", RiskClass.R3
            )
            self.kernel.approve(approval.id, decided_by=self._actor())
            config = self.experiments.start(
                operation_id,
                metric=metric,
                direction=direction,
                limit=limit,
                command=command,
            )
        except (ExperimentError, KernelError) as exc:
            self._write_line(f"[error] {exc}")
            return
        self._write_dim(
            self.translator.t(
                "experiment.started",
                metric=config.metric,
                direction=config.direction.value,
                limit=config.limit,
            ),
            process=False,
        )
        self._start_chat(self.translator.t("experiment.begin-prompt"))

    def _experiment_status_text(self, state: ExperimentState) -> str:
        pending = state.pending_run.id if state.pending_run else "—"
        best = str(state.best_metric) if state.best_metric is not None else "—"
        return str(
            self.translator.t(
                "experiment.status",
                status=state.status.value,
                metric=state.config.metric,
                best=best,
                runs=state.logged_count,
                limit=state.config.limit,
                pending=pending,
                gene=state.best_gene_id or "—",
            )
        )

    def _handle_reviewer_command(self, argument: str) -> None:
        action = argument.strip()
        if self.operation is None:
            self._write_dim(self.translator.t("reviewer.no-operation"), process=False)
            return
        operation_id = self.operation.id
        if not action:
            config = self.reviewers.config(operation_id)
            if config is None:
                self._write_dim(self.translator.t("reviewer.off"), process=False)
            else:
                self._write_dim(
                    self.translator.t(
                        "reviewer.status",
                        model=config.model,
                        fallback=config.fallback or "—",
                    ),
                    process=False,
                )
            blockers = self.reviewers.open_blockers(operation_id)
            if blockers:
                self._write_dim(
                    self.translator.t(
                        "reviewer.open",
                        items="; ".join(f"{b.id}: {b.text[:80]}" for b in blockers),
                    ),
                    process=False,
                )
            return
        if action.startswith("dismiss"):
            # the operator outranks the reviewer: closing a blocker needs a
            # reason on the record, not the agent's agreement
            parts = action.split(maxsplit=2)
            if len(parts) < 3:
                self._write_dim(self.translator.t("reviewer.usage"), process=False)
                return
            try:
                self.reviewers.resolve(operation_id, parts[1], parts[2], actor="operator")
            except ValueError as exc:
                self._write_line(f"[error] {exc}")
                return
            self._write_dim(self.translator.t("reviewer.dismissed", id=parts[1]), process=False)
            return
        if self._chat_busy:
            self._write_dim(self.translator.t("reviewer.busy"), process=False)
            return
        if action == "off":
            disabled = self.reviewers.disable(operation_id)
            runtime = self._reviewer_runtimes.pop(operation_id, None)
            if runtime is not None and runtime.task is not None:
                runtime.task.cancel()
            self._write_dim(
                self.translator.t("reviewer.off" if disabled else "reviewer.already-off"),
                process=False,
            )
            return
        parts = action.split()
        if len(parts) not in (2, 3) or parts[0] != "on":
            self._write_dim(self.translator.t("reviewer.usage"), process=False)
            return
        try:
            config = self.reviewers.enable(
                operation_id,
                ReviewerConfig(parts[1], parts[2] if len(parts) == 3 else None),
            )
        except (ModelError, ModelNotFoundError) as exc:
            self._write_line(f"[error] {exc}")
            return
        runtime = self._reviewer_runtimes.pop(operation_id, None)
        if runtime is not None and runtime.task is not None:
            runtime.task.cancel()
        self._write_dim(
            self.translator.t("reviewer.on", model=config.model, fallback=config.fallback or "—"),
            process=False,
        )

    def _handle_guard_command(self, argument: str) -> None:
        action = argument.strip()
        if self.operation is None:
            self._write_dim(self.translator.t("guard.no-operation"), process=False)
            return
        if not action:
            rules = self.stream_rules.rules(self.operation.id)
            if not rules:
                self._write_dim(self.translator.t("guard.empty"), process=False)
                return
            for rule in rules:
                self._write_dim(
                    self.translator.t(
                        "guard.item",
                        name=rule.name,
                        scope=rule.scope.value,
                        mode=rule.mode.value,
                        pattern=rule.pattern,
                        reminder=rule.reminder,
                    ),
                    process=False,
                )
            return
        if self._chat_busy:
            self._write_dim(self.translator.t("guard.busy"), process=False)
            return
        if action.startswith("rm "):
            name = action[3:].strip()
            if self.stream_rules.remove(self.operation.id, name):
                self._write_dim(self.translator.t("guard.removed", name=name), process=False)
            else:
                self._write_dim(self.translator.t("guard.missing", name=name), process=False)
            return
        if not action.startswith("add "):
            self._write_dim(self.translator.t("guard.usage"), process=False)
            return
        head, separator, reminder = action[4:].partition(" | ")
        parts = head.strip().split(maxsplit=3)
        if not separator or len(parts) != 4 or not reminder.strip():
            self._write_dim(self.translator.t("guard.usage"), process=False)
            return
        name, raw_scope, raw_mode, pattern = parts
        try:
            rule = self.stream_rules.add(
                self.operation.id,
                StreamRule(
                    name=name,
                    pattern=pattern,
                    reminder=reminder,
                    scope=RuleScope(raw_scope),
                    mode=RuleMode(raw_mode),
                ),
            )
        except (StreamRuleError, ValueError) as exc:
            self._write_line(f"[error] {exc}")
            return
        self._write_dim(self.translator.t("guard.added", name=rule.name), process=False)

    def _handle_handoff_command(self, argument: str) -> None:
        action = argument.strip()
        if not action:
            active = self._active_chat_model() or "—"
            execution = self.model_routing.execution_model() or "—"
            self._write_line(
                "[handoff] "
                + self.translator.t("handoff.status", active=active, execution=execution)
            )
            return
        if self._chat_busy:
            self._write_dim(self.translator.t("handoff.busy"), process=False)
            return
        if action == "off":
            self.model_routing.clear_execution_model()
            self._reset_model_route("disabled")
            self._write_dim(self.translator.t("handoff.off"), process=False)
        elif action == "restart":
            if self.operation is None:
                self._write_dim(self.translator.t("handoff.no-operation"), process=False)
                return
            self._reset_model_route("operator_restart")
            self._write_dim(self.translator.t("handoff.restarted"), process=False)
        else:
            try:
                model_id = self.model_routing.set_execution_model(action)
            except (ModelError, ModelNotFoundError) as exc:
                self._write_line(f"[error] {exc}")
                return
            self._reset_model_route("execution_changed")
            self._write_dim(self.translator.t("handoff.set", model=model_id), process=False)
        self._refresh_chrome()

    def _on_model_chosen(self, choice: tuple[str, str] | None) -> None:
        if choice == MODEL_BACK:
            self.run_worker(self._open_connect(), exclusive=True)
            return
        if choice is None:
            self.query_one("#command-input", Input).focus()
            return
        model_id, reasoning = choice
        self.settings.set_value("model.default", model_id)
        self._default_model_value = model_id
        self._default_model_loaded = True
        self._reset_model_route("model_selected")
        self.settings.set_value("model.reasoning_effort", reasoning)
        self.settings.set_value(f"model.reasoning_effort.{model_id}", reasoning)
        self._default_reasoning_value = reasoning
        self._default_reasoning_loaded = True
        self._write_line(
            "[model] " + self.translator.t("model.selected", model=model_id, reasoning=reasoning)
        )
        self._refresh_chrome()
        self.query_one("#command-input", Input).focus()

    async def _ask_provider_key(self, provider_id: str) -> None:
        """Take the provider's key once, store it masked, then open its models."""
        secret = getattr(self, "_key_secret_by_provider", {}).get(provider_id)
        if secret is None:
            return
        answer = await self.push_screen_wait(
            ArgumentScreen(
                self.translator,
                self.translator.t("model.key-prompt", provider=provider_id),
                secret=True,
            )
        )
        if not answer:
            await self._open_connect()
            return
        self.vault.add(secret, answer.strip(), created_by=self._actor())
        self._provider_health[provider_id] = "unchecked"
        self._write_dim(self.translator.t("model.key-saved", provider=provider_id))
        self._refresh_chrome()
        await self._open_model_picker(provider_id)

    def _on_custom_endpoint_done(self, model_id: str | None) -> None:
        if model_id:
            self._custom_endpoint_screen = None
            self._reset_provider_health(parse_model_id(model_id)[0])
            self._reset_model_route("model_selected")
            reasoning = self.models.default_reasoning_effort() or "off"
            self._write_line(
                "[model] "
                + self.translator.t("model.selected", model=model_id, reasoning=reasoning)
            )
            self._refresh_chrome()
            self.query_one("#command-input", Input).focus()
            return
        self.run_worker(self._open_connect(), exclusive=True)


def _first_code_block(text: str) -> str | None:
    blocks = code_blocks(text)
    return blocks[0] if blocks else None


def _artifact_links(artifact: Artifact) -> str:
    links: list[str] = []
    if artifact.task_id:
        links.append(f"task={artifact.task_id}")
    if artifact.gate_id:
        links.append(f"gate={artifact.gate_id}")
    if artifact.finding_id:
        links.append(f"finding={artifact.finding_id}")
    return ",".join(links) or "-"
