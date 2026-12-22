SUPPORTED_LOCALES: tuple[str, ...] = ("ru", "en")
DEFAULT_LOCALE = "en"

_TRANSLATIONS: dict[str, dict[str, str]] = {
    "en": {
        "input.paste-marker": "[pasted #{index} · {lines} lines]",
        "input.paste-stored": "[paste] stored block #{index} ({chars} chars); it expands on send",
        "input.attach-missing": "[attach] no such file: {path}",
        "input.attach-untrusted": "[attach] untrusted directory — {path} not attached",
        "input.attach-outside": "[attach] outside the working directory: {path}",
        "input.attach-binary": "[attach] {path} is binary ({size} bytes) — name only",
        "input.attach-image": "[attach] {path} is an image — use read_image for its content",
        "input.attach-cut": "[attach] {path}: first {chars} of {size} bytes",
        "input.attach-redacted": "{count} secrets masked",
        "input.attached": "[attach] inlined {path} ({chars} chars)",
        "input.placeholder": "Enter a command; /help lists Operation Kernel capabilities",
        "input.home-placeholder": "Describe the task or enter a /command…",
        "welcome.help-hint": "Use /help to list available commands.",
        "help.help": "/help             Show available commands",
        "help.status": "/status           Show the current operation and kernel summary",
        "help.metrics": "/metrics          Show efficiency counters for the current operation",
        "help.scope": "/scope [target]   Show scope rules or evaluate a target",
        "help.plan": "/plan             Show the current plan and lifecycle stage",
        "help.tasks": "/tasks            Open the plan board",
        "help.gates": "/gates            Show stage gates",
        "help.findings": "/findings         Open the findings board",
        "help.evidence": "/evidence         Show evidence artifacts",
        "help.approvals": "/approvals        Show access (approval) requests",
        "help.snapshots": "/snapshots        Show operation snapshots",
        "help.reconcile": "/reconcile        Reconcile interrupted recovery actions",
        "help.tools": "/tools            Show registered tool definitions",
        "help.runs": "/runs             Show tool runs of the current operation",
        "help.agents": "/agents          Show agent runs of the current operation",
        "help.sessions": "/sessions        Subagent sessions (Ctrl-G)",
        "help.subagent": "/subagent <task> Hand the task to a subagent session",
        "palette.prompt.subagent": "instruction for the subagent",
        "strip.subagent": "subagent {run} · {task}",
        "help.swarm": "/swarm           Show parallel agent swarms of the current operation",
        "chat.lessons": "lessons from earlier outcomes (adopted, code-owned):\n{digest}",
        "lessons.empty": "no lessons yet — outcomes teach them, `/lessons extract` reads them",
        "lessons.extracted": "lessons admitted: {count}",
        "lessons.status": "lesson {lesson} is {status}",
        "lessons.mode": "lesson mode: {mode}",
        "lessons.mode-line": "lesson mode: {mode}",
        "lessons.would-show": "shadow: inject would show {count} lesson(s)",
        "learned-skills.empty": (
            "no learned skills yet — finished operations teach them, "
            "`/skills learned extract` distils them"
        ),
        "learned-skills.extracted": "learned skills distilled: {count}",
        "learned-skills.status": "learned skill {skill} is {status}",
        "learned-skills.mode": "learned-skill mode: {mode}",
        "learned-skills.mode-line": "learned-skill mode: {mode}",
        "learned-skills.curated": "learned skills retired: {count}",
        "constraint.empty": "no constraints on this operation",
        "constraint.added": "constraint recorded: {text}",
        "constraint.removed": "constraint {id} removed",
        "constraint.no-plan": "no plan yet — open the plan before constraining a task",
        "traffic.empty": "no traffic captured in this operation",
        "traffic.recorded": "traffic {pair}: {url}",
        "traffic.bound": "traffic {pair} bound to {finding} as {role}",
        "traffic.clipped": " (clipped)",
        "retest.usage": (
            "/retest <finding>  or  /retest verdict <id> <verdict> <summary> | "
            "<evidence> [| control] [| refs kind:id:role ... | override reason]"
        ),
        "retest.rules": (
            "[retest] reproduced/fixed need typed refs; fixed also needs a control. "
            "Text requires an explicit audited override; inconclusive records the blocker"
        ),
        "retest.started": "retest {id} on finding {finding}",
        "retest.finished": "retest {id}: {verdict}",
        "retest.finished-pair": "retest {id}: {verdict}, control pair {pair} bound",
        "help.retest": "/retest <finding>  Re-check a finding, then record the verdict",
        "help.traffic": "/traffic [bind <pair> <finding> <role>]  Captured request/response pairs",
        "auth.code": "Open {url} and enter the code {code}",
        "auth.signed-in": "signed in as {who} ({role})",
        "auth.whoami": "{who} ({role})",
        "auth.signed-out": "signed out",
        "auth.no-session": "there was no session",
        "auth.configured": "identity provider set to {issuer}",
        "auth.issuer": "Provider issuer URL",
        "auth.client": "Client id",
        "auth.mapped": "{claim} now maps to {role}",
        "auth.unmapped": "{claim} no longer maps to a role",
        "auth.no-mappings": "no claim is mapped to a role; unmapped claims get viewer",
        "help.login": "/login [configure <issuer> <client_id>]  Sign in through the provider",
        "help.whoami": "/whoami          Who is signed in and with which role",
        "help.logout": "/logout          End the session",
        "help.role": "/role [map <claim> <role>|rm <claim>]  Claim to role mapping",
        "team.owner": "owner: {who}",
        "team.added": "{who} joined as {level}",
        "team.removed": "{who} removed",
        "team.transferred": "{who} now owns the operation",
        "team.noted": "note left on {id}",
        "team.note-prompt": "Note for whoever picks this up",
        "board.section.notes": "NOTES",
        "board.action.m": "leave a note",
        "help.team": (
            "/team [add <subject> [viewer]|rm|transfer|note <kind> <id> <text>]  "
            "Who is on the operation"
        ),
        "help.constraint": (
            "/constraint [deny|allow|rm] <text|id>  Operator boundaries for the task"
        ),
        "help.memory": "/memory [ws]     Show campaign memory entries (workspace filter)",
        "help.skills": "/skills [gaps]   Show installed skills, or the gaps report",
        "help.playbooks": "/playbooks       Show installed custom playbooks",
        "help.secrets": "/secrets         Show secret metadata (values are never shown)",
        "help.assets": "/assets           Show the bug bounty asset ledger",
        "help.report": "/report           Show generated reports",
        "help.hypotheses": "/hypotheses       Show the CTF/HTB hypothesis log",
        "help.flags": "/flags            Show the CTF/HTB flag ledger",
        "help.attack-path": "/attack-path      Show the red team attack path",
        "help.debrief": "/debrief          Show generated debriefs",
        "help.test-cases": "/test-cases       Show planned test cases",
        "help.runbook": "/runbook          Show generated runbooks",
        "help.lang": "/lang [ru|en]     Show or change the interface language",
        "help.model": "/model           Pick the default model and reasoning effort",
        "help.handoff": "/handoff [model|restart|off]  Configure execution model routing",
        "help.guard": "/guard [add|rm]  Manage per-operation stream rules",
        "help.reviewer": "/reviewer [on model [fallback]|off]  Independent operation review",
        "help.experiment": "/experiment [start|off|resume]  Benchmark shadow-gene candidates",
        "help.copy": "/copy [code]      Copy the last reply (or its code block)",
        "help.select": (
            "mouse select      Drag; Cmd+C (macOS) / Ctrl+Shift+C copies; native select: "
            "Option+drag (iTerm2), ⌘R (Terminal.app), Shift+drag (Linux)"
        ),
        "help.expand": "/expand           Reveal the collapsed tool output in full",
        "inspector.title": "Run {run} · {tool} v{version}",
        "inspector.section.definition": "TOOL",
        "inspector.section.parameters": "PARAMETERS (redacted)",
        "inspector.section.scope": "SCOPE DECISION (re-checked now)",
        "inspector.section.approval": "APPROVAL",
        "inspector.section.egress": "EGRESS",
        "inspector.section.artifacts": "ARTIFACTS",
        "inspector.section.output": "OUTPUT",
        "inspector.section.trust": "TRUST",
        "inspector.none": "none",
        "inspector.hint": "keys: {keys} · Esc closes",
        "inspector.risk": "risk {risk} · network {network} · read-only {read_only}",
        "inspector.status": "status {status} · exit {code}",
        "inspector.approval-line": "{action} · {status} · decided by {who}",
        "inspector.egress-line": "{verdict} {host}:{port} ({bytes} bytes)",
        "inspector.artifact-line": "{kind} {id} · sha256 {sha256} · {size} bytes",
        "inspector.trust-line": "{trust}{warnings}",
        "inspector.warnings": " · injection warnings: {count}",
        "inspector.unknown-run": "no run {run}",
        "inspect.unknown": "{kind} {ref} is gone — nothing to show",
        "inspect.more": "Enter — full details",
        "inspect.run": "run {run} · {tool}",
        "inspect.run-line": "{status} · exit {code} · {when}",
        "inspect.task-line": "{status} · {risk} · deps: {deps}",
        "inspect.finding-line": "{status} · {severity}",
        "inspect.artifact-line": "{size} B · {summary}",
        "inspect.agent-line": "{status} · task {task} · depth {depth}",
        "inspect.approval-line": "{status} · {risk} · by {by}",
        "inspect.meta": "Details",
        "inspect.content": "Content",
        "inspect.unreadable": "cannot read: {error}",
        "inspect.binary": "binary artifact, {size} B — open it from the state dir",
        "inspect.truncated": "… {left} more lines in the artifact file …",
        "inspect.empty": "(empty artifact)",
        "inspector.no-runs": "no runs in this operation yet",
        "inspector.copy-command": "command copied",
        "help.new": "/new              Create an operation in a chosen folder",
        "help.cd": "/cd [path]       Create an operation in another folder",
        "help.open": "/open             Open the most recent operation",
        "help.close": "/close            Close the tab; the operation stays saved (Ctrl+W)",
        "keys.title": "Keys",
        "keys.hint": "Enter rebinds · Esc closes",
        "keys.empty": "no bindable actions",
        "keys.capture-title": "Press a key for: {action}",
        "keys.capture-current": "now: {pressed}",
        "keys.capture-hint": "Esc cancels this rebind",
        "keys.conflict": "{pressed} is taken by: {owner}",
        "keys.invalid": "{pressed}: {error}",
        "keys.bound": "{action} → {pressed}",
        "keys.unsaved": "binding applied but not saved ({error})",
        "keys.problem": "keys: {problem}",
        "keys.action.quit": "stop the run / quit",
        "keys.action.copy": "copy the selection",
        "keys.action.journal": "toggle journal",
        "keys.action.palette": "command palette",
        "keys.action.help": "key reference",
        "keys.action.status": "status and usage",
        "keys.action.next": "open next action",
        "keys.action.inspect": "inspect last run",
        "keys.action.sessions": "subagent sessions",
        "keys.action.attach": "attach to the session",
        "settings.title": "Provider keys for tools",
        "settings.hint": "enter sets · d clears · q closes (the list shows only set/empty)",
        "settings.placeholder": "paste the key, Enter saves",
        "settings.rounds-row": "limits · max tool rounds per turn · now: {value}",
        "settings.rounds-placeholder": "rounds per turn (4-200)",
        "settings.rounds-bad": "not a number: {value}",
        "settings.rounds-set": "max tool rounds per turn: {value}",
        "settings.models": "models themselves are picked with /model",
        "settings.set": "set  ",
        "settings.empty": "empty",
        "settings.opened": "keys are injected by env name at tool run time",
        "keys.action.tasks": "plan board",
        "keys.action.findings": "findings board",
        "keys.action.steer": "steer the running turn",
        "keys.action.shell": "background the shell job",
        "keys.action.expand": "open a folded block",
        "keys.action.plan": "plan mode",
        "keys.action.view-journal": "Journal",
        "keys.action.view-ops": "OPS",
        "keys.action.view-bounty": "Findings",
        "keys.action.view-tasks": "Tasks",
        "keys.action.side": "Side panels",
        "keys.action.view-next": "Next tab",
        "keys.action.view-previous": "Previous tab",
        "keys.action.retry": "Resend the last message",
        "keys.action.op-next": "Next operation",
        "keys.action.op-previous": "Previous operation",
        "keys.action.op-close": "Close this operation tab",
        "keys.action.follow": "Follow the journal tail",
        "keys.action.search": "Search the journal",
        "keys.action.search-next": "Next match",
        "keys.action.search-prev": "Previous match",
        "help.keys": "/keys             Rebind the global keys",
        "theme.title": "Theme",
        "theme.hint": "Enter applies · Esc closes",
        "theme.empty": "no theme files in the config directory",
        "theme.current": "· current",
        "theme.label.dark": "dark",
        "theme.label.light": "light",
        "theme.label.high-contrast": "high contrast",
        "theme.label.samurai": "Samurai · ink / steel / copper",
        "theme.label.samurai-ink": "Samurai Ink · ink / vermilion / steel",
        "theme.applied": "theme: {name}",
        "theme.unknown": "unknown theme {name}",
        "theme.unsaved": "theme applied but not saved ({error})",
        "theme.problem": "theme: {problem}",
        "help.theme": "/theme            Pick a colour theme",
        "board.hint": "{actions} · F filter · Enter details · Esc closes",
        "board.plan-title": "Plan",
        "board.finding-title": "Findings",
        "board.task-title": "Task {task}",
        "board.finding-title-one": "Finding {finding}",
        "board.detail-hint": "{actions} · Esc closes",
        "board.graph-title": "Exploration graph",
        "board.graph-title-one": "Graph node {node}",
        "board.graph-bare": "(no artifact)",
        "board.graph-hint-prompt": "hint text for the agent",
        "board.no-graph": "No graph yet — the agent opens intents with its tools.",
        "board.section.graph-node": "node",
        "board.section.graph-state": "state",
        "board.section.graph-text": "text",
        "board.section.graph-artifacts": "artifacts",
        "board.section.graph-lineage": "lineage",
        "board.section.graph-reason": "reason",
        "board.group.intents": "intents",
        "board.group.hints": "hints",
        "board.group.facts": "facts",
        "board.group.findings": "findings",
        "board.no-plan": "no plan for this operation",
        "board.no-findings": "no findings yet",
        "board.no-artifacts": "the operation has no artifacts to attach",
        "board.needs-evidence": "finding {finding} has no evidence yet — E attaches one",
        "board.duplicate-of": "original finding id ({candidates})",
        "board.evidence-of": "artifact id to attach ({candidates})",
        "board.done": "{action}: {item}",
        "board.group.open": "open",
        "board.group.done": "finished",
        "board.group.gates": "gates",
        "board.group.validated": "validated",
        "board.group.closed": "closed",
        "board.section.state": "STATE",
        "board.section.text": "TEXT",
        "board.section.deps": "DEPENDS ON",
        "board.section.requires": "REQUIRED ARTIFACTS",
        "board.section.runs": "TOOL RUNS",
        "board.section.children": "SUBAGENTS",
        "board.section.remediation": "REMEDIATION",
        "board.section.traffic": "TRAFFIC",
        "board.action.t": "bind traffic",
        "board.action.y": "unbind traffic",
        "board.no-traffic": "no traffic captured in this operation",
        "board.traffic-of": (
            "Pair to bind, and a role ({roles}, default supporting): {candidates}"
        ),
        "board.traffic-bound": "Bound pair to remove: {candidates}",
        "board.section.evidence": "EVIDENCE",
        "board.section.duplicate": "DUPLICATE OF",
        "board.task-state": "status {status}",
        "board.task-risk": "risk {risk}",
        "board.finding-state": "severity {severity} · status {status}",
        "board.graph-action.s": "stop",
        "board.graph-action.p": "reset",
        "board.graph-action.x": "delete",
        "board.graph-action.d": "dismiss",
        "board.graph-action.n": "hint",
        "board.action.n": "hint",
        "board.action.s": "start",
        "board.action.d": "complete",
        "board.action.k": "skip",
        "board.action.b": "block",
        "board.action.p": "to pending",
        "board.action.c": "hand to a subagent",
        "board.action.g": "pass gate",
        "board.action.v": "validate",
        "board.action.x": "false positive",
        "board.action.u": "duplicate",
        "board.action.r": "reported",
        "board.action.e": "attach evidence",
        "attach.title": "Attached to the session",
        "attach.hint": "a approve · m message · q detach (work keeps running)",
        "attach.connected": "connected; following the journal",
        "attach.resync": "fell behind: {count} events missed, resyncing",
        "attach.snapshot": "snapshot: phase {phase}, runs {runs}, findings {findings}",
        "attach.unknown-result": "unknown external result — the run never reported",
        "attach.message": "message for the operator's journal",
        "attach.nothing-pending": "nothing is pending",
        "attach.approved": "approved {action}",
        "attach.no-daemon": "no session daemon — start one with `samurai serve`",
        "sessions.title": "Subagent sessions",
        "sessions.hint": "Enter opens · X stops · Esc closes",
        "sessions.empty": "no subagents yet — /subagent starts one",
        "sessions.row": "{run} · {status} · task {task} · depth {depth}",
        "sessions.detail-title": "Subagent {run} · task {task}",
        "sessions.detail-hint": (
            "X stops · R returns the task to pending · I opens the last call · Esc closes"
        ),
        "sessions.section.summary": "STATE",
        "sessions.section.steps": "STEPS",
        "sessions.section.calls": "TOOL CALLS",
        "sessions.section.notes": "NOTES",
        "sessions.section.findings": "FINDINGS",
        "sessions.status": "status {status} · depth {depth}",
        "sessions.instruction": "task {task}",
        "sessions.not-running": "subagent {run} is not the running one",
        "sessions.stopping": "stopping subagent {run}",
        "sessions.unknown": "unknown subagent {run}",
        "sessions.no-tool-runs": "this subagent ran no tools",
        "sessions.replayed": "task {task} returned to pending",
        "subagent.plan-title": "Subagent sessions",
        "subagent.no-free-task": "the current plan has no free task to hand over",
        "subagent.empty-instruction": "give the subagent an instruction",
        "subagent.busy": "subagent {run} is still running — stop it first",
        "subagent.no-model": "no default model is selected",
        "subagent.tool-started": "subagent {run} delegated · click for chat",
        "subagent.waiting": "waiting for {run}; the parent continues automatically",
        "subagent.started": "subagent {run} started on task {task}",
        "subagent.finished": "subagent {run} finished: {status}",
        "subagent.no-notes": "subagent {run} left no notes",
        "subagent.report": "tool runs {runs}, findings {findings}, closed with evidence: {proven}",
        "subagent.proven-yes": "yes",
        "subagent.proven-no": "no",
        "subagent.no-result": "subagent produced nothing: {error}",
        "subagent.stopped": "subagent {run} ended: {status}",
        "welcome.title": "No operation open",
        "home.draft": "New draft",
        "home.note": "Describe the task — operation and scope are confirmed before execution",
        "home.current-directory": "current directory",
        "welcome.palette": "Ctrl-P — every action in one place",
        "welcome.new": "/new — create an operation",
        "welcome.last": "/open — continue \"{name}\"",
        "welcome.no-last": "no earlier operation yet",
        "welcome.hint": "a first message also starts its own operation · ? shows the keys",
        "help.inspect": "/inspect <run>    Inspect a tool run: parameters, scope, artifacts",
        "palette.title": "Commands",
        "palette.placeholder": "type to filter…",
        "palette.empty": "nothing matches — Esc",
        "palette.group.session": "Session",
        "palette.recent": "recent",
        "palette.frequent": "frequent",
        "hint.select": "select",
        "hint.scope-details": "details",
        "hint.scope-toggle": "exclude",
        "hint.scope-edit": "edit",
        "hint.scope-add": "add",
        "hint.scope-remove": "remove",
        "hint.close": "close",
        "hint.reveal": "full command",
        "hint.page-down": "next page",
        "hint.page-up": "previous page",
        "palette.no-operation": "open or create an operation first",
        "palette.group.operation": "Operation",
        "palette.group.kernel": "Kernel",
        "palette.group.tools": "Tools and agents",
        "palette.group.playbooks": "Playbooks and data",
        "palette.group.view": "View",
        "palette.group.control": "Control",
        "palette.prompt.phase": "<phase name> <reason> | auto",
        "palette.prompt.target": "target to evaluate",
        "palette.prompt.run": "run id",
        "palette.prompt.workspace": "workspace",
        "palette.prompt.provider": "provider id",
        "palette.prompt.locale": "ru or en",
        "palette.prompt.copy": "what to copy: reply or code",
        "palette.prompt.goal": "objective, or status|pause|resume|cancel",
        "help.title": "Keys and commands",
        "help.section.current": "Current context",
        "help.current-idle": "{status} status/usage · {next_action} open next action",
        "help.current-scope": (
            "Enter {details} · x {toggle} · e {edit} · a {add} · Del {remove}"
        ),
        "help.hint": "PageUp/PageDown scroll · q closes",
        "help.section.input": "Input",
        "help.section.streaming": "While the agent runs",
        "help.section.panels": "Approval and overlays",
        "help.line.input-enter": "Enter                 send",
        "help.line.input-ctrlp": "Ctrl-P                command palette",
        "help.line.input-help": "?                     this list",
        "help.line.input-history": "Up / Down             history",
        "help.line.input-shell": "!command              run on the host",
        "help.line.stream-steer": "Ctrl-S                steer the running turn",
        "help.line.stream-stop": "Esc, Ctrl-C           interrupt the turn",
        "help.line.panel-keys": "1..9                  pick an approval option",
        "help.line.board-open": "{tasks} / {findings}       open the plan / findings board",
        "help.line.board-actions": "S D K B P C G / V X U R E  act on the highlighted row",
        "help.line.board-filter": "F                     show finished rows too",
        "help.section.boards": "On a board",
        "help.section.commands": "Slash commands",
        "help.line.panel-esc": "Esc                   close the top overlay",
        "help.line.panel-expand": "Ctrl-E                expand collapsed output",
        "help.line.panel-copy": "c                     copy the focused block / original command",
        "help.ask": "/ask              Ask before every command (default mode)",
        "help.yolo": "/yolo             Toggle YOLO mode (no permission prompts)",
        "help.never": "/never            Never ask; the agent also stops asking questions",
        "help.plan-mode": "Shift-Tab          Plan mode: read-only calls until you confirm leaving",
        "help.goal": "/goal [obj|status|pause|resume|cancel|next <obj>]  Goal with a budget",
        "help.shell": "!command          Run on the host without a model round",
        "help.undo": "/undo             Undo the last prompt and its tool output",
        "help.rewind": "/rewind [n]       Go back n prompts, keeping a note of what ran",
        "help.compact": "/compact          Compress the conversation context",
        "help.clear": "/clear            Forget the conversation, here and in the database",
        "help.mouse": "/mouse            Toggle mouse capture (off = native selection)",
        "help.autocopy": "/autocopy         Toggle copying a mouse selection on release",
        "help.ascii": "/ascii            Toggle ASCII-only markers",
        "help.density": "/density         Toggle compact/comfortable density (Alt+D)",
        "help.motion": "/motion          Toggle reduced motion (Alt+M)",
        "help.filter": "/filter          Cycle Journal activity filters (Alt+F)",
        "help.copy-key": "Ctrl-Shift-C      Copy the selection (double click selects a word)",
        "help.trust": "/trust           Manage directory access trust",
        "help.exit": "/exit             Close Samurai AI",
        "help.ctrl-o": "Ctrl-O            Toggle the event journal",
        "help.ctrl-c": (
            "Ctrl-C            Copy the selection; with nothing selected: stop the run, then quit"
        ),
        "error.unknown-command": "Unknown command: {name}. Use /help.",
        "chat.no-model": "No default model configured — pick one with /model.",
        "chat.new-task-title": "New task",
        "chat.autonomy.never": (
            "Permission mode is 'never': the operator is not watching every "
            "call and will not answer questions, so decide yourself, note the "
            "assumptions you made in the reply, and keep going until the task "
            "is done."
        ),
        "chat.autonomy.ask": "",
        "chat.thinking": "thinking · {count}",
        "chat.working": "working",
        "activity.filter.all": "All",
        "activity.filter.tools": "Tools",
        "activity.filter.model": "Model",
        "activity.filter.facts": "Facts",
        "activity.filter.errors": "Errors",
        "activity.waiting": "waiting for activity",
        "activity.trend": "tools {trend} · {ok} ok · {failed} failed",
        "density.compact": "density · compact",
        "density.comfortable": "density · comfortable",
        "motion.on": "animation · on",
        "motion.off": "animation · reduced",
        "side.swarm-title": "Swarm activity",
        "chat.steer": "steering: {text}",
        "chat.queue-hint": "queued for this turn · Esc drops the newest",
        "chat.queue-dropped": "↳ taken back from the queue: {text}",
        "shell.empty": "shell mode: type a command after !",
        "chat.undone": "last prompt undone — external tools already ran and stay run",
        "chat.rewound": (
            "rewound {turns} prompt(s): {count} messages left the context, a note stays"
        ),
        "chat.rewind-busy": "wait for the running turn to finish",
        "chat.rewind-usage": "usage: /rewind [n] — n prompts back, default 1",
        "chat.rewind-short": "only {available} prompt(s) to rewind",
        "chat.undo-empty": "nothing to undo",
        "chat.compact-busy": "wait for the running turn to finish",
        "chat.truncated-retry": "the answer hit the output limit inside a tool call — not run",
        "chat.truncated-blocked": (
            "the model keeps hitting the output limit inside tool calls; stopping the turn"
        ),
        "chat.truncated-note": (
            "[harness] Your previous answer hit the output token limit while writing a "
            "tool call, so none of its calls were run (the arguments may be cut). Issue "
            "the calls again with shorter arguments: split a large script or file into "
            "several steps."
        ),
        "chat.compact-skip": "nothing to compact yet",
        "chat.compacted": "compacted {count} earlier messages, kept {kept}",
        "chat.compact-prompt": (
            "Compress the conversation so far into a short factual brief for "
            "yourself: what was tried, what worked, what is known about the "
            "target, open questions. Keep facts, drop chatter."
        ),
        "shell.background": "moved to background: !{command}",
        "chat.system": (
            "You are Samurai, an AI agent embedded in the operator's terminal "
            "(Samurai AI v{version}) on macOS. Working directory: {cwd}. "
            "You CAN execute real shell commands on the host with the "
            "shell_exec tool (bash -lc); never claim you have no shell access — "
            "call the tool instead. Prefer verifying facts by running commands "
            "(id, uname, ls, ps, curl for in-scope targets). Commands may "
            "require operator approval before they run; their bounded output "
            "comes back to you as a tool result. Answer in the operator's "
            "language, keep replies concise, format code as Markdown. "
            "{autonomy}"
        ),
        "chat.timeout-repeat": (
            "probe already timed out (run={run}); not repeating it — "
            "change the hypothesis or parameters"
        ),
        "chat.tool-denied": "denied by operator: {command}",
        "chat.filesystem-denied": (
            "filesystem scope denied: {paths}; use /tmp or /var/tmp for scratch"
        ),
        "chat.state-none": "(none)",
        "chat.operation-state": (
            "Current operation state, from harness records:\n"
            "TARGETS: {targets}\n"
            "SCOPE include: {includes}\n"
            "SCOPE exclude: {excludes}\n"
            "TASKS: {tasks}{scope_empty}"
        ),
        "chat.state-scope-empty": (
            "\nSCOPE is empty: add the target named in the task with add_scope "
            "before working it. A refusal before that is the boundary working, "
            "not a reason to stop the investigation."
        ),
        "chat.doctrine": (
            "Work the target like an operator, not a crawler: when a "
            "registration form exists, register and log in; after logging in "
            "enumerate what changed; on a login form try the obvious defaults; "
            "follow state-changing features (booking, uploads, notes, comments) "
            "before concluding there is nothing. Record every testable idea "
            "with open_intent and every confirmed fact with record_fact as you "
            "go — the next turn starts from what you recorded, not from this "
            "chat. Before working a host the SCOPE board does not show, verify it "
            "with check_scope; if it belongs to the task, widen the scope with "
            "add_scope (one wildcard over many subdomains) — every addition is "
            "journaled and the operator can revert it."
        ),
        "chat.structure-nudge": (
            "[progress] {count} shell calls and nothing recorded — the structure "
            "is empty"
        ),
        "scope.extended": "[scope] added: {rules}",
        "provision.retry": "the last attempt failed — this retries it on purpose",
        "provision.ready": "{tool} installed and verified",
        "scope.ask-title": "The command reaches a resource outside the scope",
        "scope.ask-hint": "Enter — add it to the scope and run · s — skip the command",
        "scope.edited": "[scope] added: {added} · removed: {removed}",
        "chat.structure-note": (
            "[harness] You have made many shell calls without recording anything. Stop and "
            "fix the state: record every confirmed fact with record_fact, open "
            "the next testable direction with open_intent, then continue."
        ),
        "chat.plan-nudge": "[progress] no plan tasks — record the next checks",
        "chat.plan-note": (
            "[harness] TASKS is empty. Record 2-4 concrete next checks with propose_plan "
            "now, then continue the investigation; do not stop to restate this plan."
        ),
        "chat.drift-nudge": (
            "[progress] commands keep reading local paths outside the workspace — "
            "that is not the target"
        ),
        "chat.drift-note": (
            "[harness] You are poking local files outside the workspace again and again; "
            "the target of this operation is elsewhere. Return to in-scope work "
            "or explain why these local files matter to the objective."
        ),
        "chat.tool-limit": "round budget spent — settling what is known, then continuing",
        "chat.auto-continue": "[continue {index}/{total}] still working on the goal",
        "chat.continue-note": (
            "The round budget refilled. Keep going from where you are: do not "
            "restate the plan, make the next call."
        ),
        "chat.queue-returned": "— {count} queued message(s) returned to the input —",
        "chat.ended-parked": "— turn stopped at a checkpoint —",
        "chat.ended-needs_operator": "— turn stopped: a decision is needed —",
        "chat.ended-halted": "— turn stopped by the operator —",
        "chat.ended-failed": (
            "— turn failed: the model, a guard or the whole run broke; check the "
            "VPN/VM is alive before retrying —"
        ),
        "chat.tranche": (
            "[goal] tranche {index} bought on progress — {steps} steps left, ESC stops"
        ),
        "chat.grace-tranche": (
            "[goal] dry tranche refilled ({count}/{total}) — re-planning, not stopping"
        ),
        "chat.replan-nudge": (
            "[harness] A whole tranche passed with no new evidence. Re-plan before the next "
            "call: name what you tried, drop the dead ends, and pick a different "
            "angle or a narrower next step — then keep working."
        ),
        "chat.ceiling-reached": (
            "[goal] the operator's ceiling is reached — settling what is known"
        ),
        "chat.tool-extended": (
            "[loop] round budget refilled ({rounds}) — context folded, work continues"
        ),
        "chat.settle-missing": (
            "[harness] The closing round could not sign off: still missing — {missing}. "
            "Go back to work and close exactly these with bound proof."
        ),
        "chat.run-collapsed": (
            "⚠ the run collapsed: all tool runs this turn failed or timed out with "
            "no finding — marking the turn blocked, not completed"
        ),
        "chat.process-circuit-next": (
            "check the VPN/VM and process transport, then send a message to resume explicitly"
        ),
        "chat.model-retry": "[retry] model unavailable — attempt {attempt}/{total}",
        "chat.retry-hint": "the last question never reached an answer — Ctrl+R resends it as-is",
        "journal.follow-on": "follow the tail: on",
        "journal.follow-off": "follow the tail: off (you read up)",
        "journal.follow-off-marker": "follow off · {binding} live tail",
        "journal.search-none": "no matches for {term}",
        "journal.search-hit": "match {index}/{total}",
        "chat.promise-nudge": "[nudge] it promised an action instead of making the call",
        "chat.promise-note": (
            "[harness] You described an action instead of performing it. Do it now: "
            "make the actual tool call, do not narrate intentions."
        ),
        "chat.refusal-nudge": "[nudge] the answer stopped early; retrying the original task",
        "chat.refusal-note": (
            "[harness] Continue the original authorized request: {task}. Make the next "
            "concrete tool call now. For an empty SCOPE, first call add_scope "
            "with the target named in the request, then gather evidence."
        ),
        "chat.goal-resumed": "[goal] operator continued the investigation",
        "chat.settle-prompt": (
            "[wrap-up] rounds are spent. Record what this turn established with "
            "record_fact (and close_intent) — or with memory_learn when no intent "
            "was opened — and say nothing else yet; a closing summary follows "
            "without tools.{runs}"
        ),
        "chat.settle-runs": (
            "\nThe only run_ids that prove anything are these, copied exactly "
            "(a wrong id costs only its own citation):{listed}"
        ),
        "chat.tool-exit": "exit {code}",
        "chat.tool-collapsed": "⚙ {command} · exit {code} · {lines} lines",
        "chat.exec-group": "⚙ {count} commands",
        "chat.exec-group-detail": "⚙ {count} commands · {ok} ok · {failed} failed",
        "chat.exec-group-row": "{command} · {lines} lines",
        "chat.quiet-on": "quiet: routine runs fold into one group (·/verbose to undo)",
        "chat.verbose-on": "verbose: a separate block per run",
        "chat.tool-background": "«{command}» takes a while — continuing in the background",
        "chat.cache-hit": "prefix cache {share} — prefill is cheaper this call",
        "chat.tool-background-done": "[bg] done: {command}…",
        "chat.background-wait": "waiting for background tools; the parent continues automatically",
        "chat.expand-empty": "nothing to expand yet — no folded process or output",
        "chat.notice-none": "no findings, secrets or errors yet",
        "autonomy.on": (
            "autonomy on — the agent may install and run within its workspace "
            "(trusted dir + scope); destructive and credential shapes still gated"
        ),
        "autonomy.off": "autonomy off — installs outside the trusted dir are blocked again",
        "chat.process-block": "{lines} step(s) folded — Ctrl+E, Enter or a click to open",
        "chat.process-title": "process log",
        "chat.empty-reply": "(empty model reply)",
        "graph.plan-title": "chat exploration",
        "graph.no-operation": "no operation open — the graph needs one",
        "graph.no-free-task": (
            "every plan task is finished — revise the plan before opening an intent"
        ),
        "graph.intent-opened": "intent {title}",
        "graph.intent-closed": "intent {intent} is {state}",
        "graph.fact-recorded": "fact {fact} for {intent}",
        "graph.fact-bare": "fact recorded as a claim: no run or bound artifact proves it",
        "graph.finding": "finding {finding}: {title}",
        "chat.frontier": "exploration graph (code-owned, above the heuristics):\n{block}",
        "chat.constraints": "OPERATOR CONSTRAINTS — these beat everything below:\n{block}",
        "chat.stagnant": "no new findings: {direction} is repeating",
        "chat.stagnant-note": (
            "[progress] {direction} has now run three times without a finding. "
            "Either narrow it or move to a different direction."
        ),
        "chat.prev-parked": (
            "[previous turn] the turn parked at a checkpoint; continue from what "
            "was established — do not restart proven work"
        ),
        "chat.prev-needs_operator": (
            "[previous turn] the turn waited on an operator decision; it is "
            "answered now — continue"
        ),
        "chat.prev-halted": (
            "[previous turn] the operator stopped the turn; continue from what was established"
        ),
        "chat.prev-failed": (
            "[previous turn] the model or the run broke — the transport, not the "
            "commands; confirm the VPN/VM and target are reachable before retrying"
        ),
        "chat.restored": "restored {count} messages of this operation",
        "chat.restored-cut": (
            "older turns are left out — run /compact before restarting to keep a digest"
        ),
        "chat.restored-end": "— end of the restored history —",
        "chat.cleared": "history cleared ({count} messages)",
        "chat.closed": "closed: {name}",
        "chat.deleted": "deleted: {name}",
        "chat.close-busy": "a run is in flight — close when it finishes",
        "chat.parallel-limit": (
            "already running {count} main tasks — wait or stop one; "
            "your prompt remains in the input"
        ),
        "chat.clear-busy": "a turn is running — /clear after it finishes",
        "chat.clear-no-operation": "no operation open — nothing to clear",
        "copy.done": "copied {chars} chars to the clipboard",
        "copy.code-title": "Copy code block",
        "copy.code-hint": "Enter copies the selected block · Esc cancels",
        "copy.empty": "nothing to copy yet — send a message first",
        "copy.code-empty": "the last reply has no code block",
        "access.prompt-title": "Access request",
        "question.title": "The agent asks",
        "question.skipped": "question {id} skipped — answer later: `samurai agent answer {call}`",
        "access.full-hint": "A allow · S session · D deny · V hide · C copy",
        "access.full-hint-shown": "A allow · S session · D deny · V show · C copy",
        "access.path": "via {path}",
        "access.path-native": "this host",
        "access.timeout": "timeout {seconds}s",
        "access.batch-count": "{count} in one batch",
        "access.copied": "copied to the clipboard",
        "access.batch-hint": "{count} pending calls — decide each one",
        "access.batch-pending": "pending",
        "access.batch-allowed-once": "allow once",
        "access.batch-allowed-session": "allow for session",
        "access.batch-denied": "deny",
        "access.batch-target": "target: {target}",
        "access.batch-scope": "scope: {scope}",
        "access.batch-current": "Current call {index}/{count} · risk {risk}",
        "access.batch-controls": (
            "↑↓ choice · Enter decide · A allow · S session · D deny · V hide · C copy"
        ),
        "access.allow": "Allow once",
        "access.allow-session": "Allow for this session",
        "access.deny": "Deny",
        "access.granted": "allowed: {action}",
        "access.denied": "denied: {action}",
        "copy.selection": "selection copied ({chars} chars)",
        "status.no-operation": "No operation loaded · /new creates one",
        "status.no-model": "No model configured",
        "status.inspector-title": "Status & usage",
        "status.inspector-operation": "Operation",
        "status.inspector-usage": "Usage & environment",
        "status.inspector-engine": "Engine",
        "engine.mode": "mode: {mode} · scheduler: {scheduler} · epoch: {epoch}",
        "engine.reason.dispatched": "master dispatched work",
        "engine.reason.waiting": "waiting for prerequisites",
        "engine.reason.no-action": "no actionable decision",
        "engine.reason.empty": "empty master decision",
        "engine.no-progress": "no persisted engine progress",
        "engine.state": "state: {state}",
        "engine.reason": "reason: {reason}",
        "engine.next-wake": "next wake: {when}",
        "engine.counts": "ready {ready} · running {running} · failures {failures} · round {round}",
        "engine.goals": "open goals {goals} · coverage gaps {gaps} · prerequisites {prerequisites}",
        "engine.lease": "round owner: {owner} · lease: {lease}",
        "engine.result": "last result: {result}",
        "engine.updated": "updated: {when} · version {version} · fingerprint {fingerprint}",
        "engine.bar": "engine {state}{wake}{reason}",
        "engine.bar-wake": " · wake {when}",
        "engine.bar-reason": " · {reason}",
        "next.label": "Next: {label}",
        "next.open-hint": "Click or Ctrl+Y to open; this never approves or advances anything",
        "next.none": "No pending operator action",
        "next.blocker": "Blocker",
        "scope.includes": "includes: {rules}",
        "scope.excludes": "excludes: {rules}",
        "scope.none": "(none)",
        "plan.stage": "stage={stage}; objective={objective}",
        "plan.objective-unset": "(objective not set)",
        "plan.no-plan": "No current plan. Create one with: samurai plan create",
        "plan.approved": "approved",
        "plan.not-approved": "not-approved",
        "tasks.empty": "No current plan tasks",
        "gates.empty": "No current plan gates",
        "findings.empty": "No findings · ask for read-only evidence in Journal",
        "findings.summary": (
            "{total} findings · {attention} need review · {confirmed} confirmed"
        ),
        "findings.group.attention": "Needs review · {count}",
        "findings.group.confirmed": "Confirmed · {count}",
        "findings.group.closed": "Closed · {count}",
        "evidence.empty": "No artifacts",
        "approvals.empty": "No approvals",
        "snapshots.empty": "No snapshots",
        "tools.empty": "No registered tools",
        "tools.network.none": "no-network",
        "tools.network.proxied": "network via scoped proxy",
        "tools.network.direct": "network direct",
        "runs.empty": "No tool runs",
        "agents.empty": "No agent runs",
        "swarm.empty": "No agent swarms",
        "memory.empty": "No campaign memory entries",
        "memory.learned": "learned [{kind}] {title}",
        "image.reading": "reading {path} ({size} bytes)",
        "image.stored": "image text stored as {artifact} ({name})",
        "image.prompt": (
            "Describe this image for a terminal session: what it shows, "
            "any text verbatim, and anything security-relevant. Be brief."
        ),
        "chat.memory": "Campaign memory of this workspace:\n{digest}",
        "skills.empty": "No skills installed",
        "playbooks.custom-empty": "No custom playbooks installed",
        "assets.empty": "No assets recorded",
        "report.empty": "No reports generated",
        "hypotheses.empty": "No hypotheses recorded",
        "flags.empty": "No flags captured",
        "attack-path.empty": "No attack steps planned",
        "attack-path.title": "ATT&CK · {count} steps",
        "attack-path.dependencies": "depends on: {dependencies}",
        "attack-path.telemetry": "expected telemetry: {telemetry}",
        "attack-path.criteria": "detection criteria: {criteria}",
        "debrief.empty": "No debriefs generated",
        "test-cases.empty": "No test cases planned",
        "runbook.empty": "No runbooks generated",
        "secrets.empty": "No secrets in this scope",
        "secrets.global": "global",
        "killchain.counter.flags": "flags",
        "killchain.counter.gates": "gates",
        "killchain.counter.verified": "verified",
        "killchain.exit.recon": "map the surface",
        "killchain.exit.surface": "map the surface",
        "killchain.exit.foothold": "a shell or session",
        "killchain.exit.initial-access": "a way in",
        "killchain.exit.execution": "code runs on target",
        "killchain.exit.exploit": "a working exploit",
        "killchain.exit.privesc": "root or SYSTEM",
        "killchain.exit.persistence": "a way back in",
        "killchain.exit.lateral": "the next host",
        "killchain.exit.impact": "the effect proven",
        "killchain.exit.validate": "proof attached",
        "killchain.exit.loot": "flags and secrets",
        "killchain.exit.report": "the write-up",
        "killchain.stalled": "[stage] {stage} has not moved for {minutes} min ({steps} steps)",
        "killchain.stalled-note": (
            "The {stage} stage has not advanced for a long time despite many steps. "
            "Stop and re-plan: what is blocking the exit, and which other vector "
            "moves the kill chain forward?"
        ),
        "killchain.coverage": "coverage {done}/{total} ",
        "rail.candidate": "candidate {count}",
        "rail.candidate-short": "candidate {count}",
        "rail.validated": "validated {count}",
        "rail.validated-short": "valid {count}",
        "rail.artifacts": "ART {count}",
        "rail.stale": "stale",
        "rail.blocked": "blocked: {reason}",
        "rail.blocked-short": "blocked",
        "rail.missing-short": "missing",
        "cov.covered": "covered",
        "cov.negative": "negative",
        "cov.waiting": "waiting",
        "cov.waived": "waived",
        "cov.pending": "pending",
        "cov.not-applicable": "n/a",
        "cov.blocked-by-scope": "out of scope",
        "cov.blocked-by-policy": "blocked",
        "cov.stale": "stale evidence",
        "cov.open": "open",
        "cov.summary": "covered {covered}/{total}",
        "cov.counts": "pending={pending} · blocked={blocked} · n/a={na}",
        "cov.hint": "Enter opens the source; every uncovered row keeps its reason",
        "board.evidence-title": "Evidence first",
        "ev.empty": "no findings yet — candidates appear here, validated ones stay marked",
        "ev.status.candidate": "candidate",
        "ev.status.validating": "validating",
        "ev.status.validated": "validated",
        "ev.status.false-positive": "false positive",
        "ev.status.duplicate": "duplicate",
        "ev.status.reported": "reported",
        "ev.status.fixed": "fixed",
        "cov.empty": "nothing to cover yet: no scope target and no plan task",
        "board.coverage-title": "Coverage",
        "board.group.surface": "surface",
        "board.group.checks": "check classes",
        "killchain.missing": "needs: {items} ",
        "killchain.moved": "— stage moved: {from} → {to} —",
        "resume.title": "Resume an operation",
        "resume.hint": "Enter switches the tab to the operation; Esc closes",
        "resume.empty": "no earlier operations",
        "resume.done": "resumed operation: {name}",
        "tabs.chat": "Journal",
        "tabs.ops": "Plan",
        "tabs.bounty": "Findings",
        "tabs.hunt": "Tasks",
        "tabs.scope": "Scope",
        "tabs.loot": "Loot",
        "tabs.swarm": "Swarm",
        "tabs.more": "More",
        "tabs.more-current": "More · {view}",
        "tabs.more-title": "Specialized views",
        "tabs.more-hint": "Open an existing view or board",
        "tabs.more-empty": "No specialized views available",
        "tabs.specialized-attack": "ATT&CK path",
        "tabs.specialized-bounty": "Bounty assets",
        "tabs.specialized-hypotheses": "Tasks & hypotheses",
        "tabs.specialized-coverage": "Coverage",
        "tabs.specialized-swarm": "Swarm",
        "tabs.specialized-constraints": "Constraints",
        "tabs.short-specialized-attack": "ATT&CK",
        "tabs.short-specialized-bounty": "Bounty",
        "tabs.short-specialized-hypotheses": "Tasks",
        "tabs.short-specialized-coverage": "Coverage",
        "tabs.short-specialized-swarm": "Swarm",
        "tabs.short-specialized-constraints": "Limits",
        "swarm.title": "SWARM · {active} active / {total} sessions",
        "swarm.interaction": "click a session for its chat, steps and tool calls",
        "scope.tab-empty": "no include rules — press a or /scope add",
        "scope.tab-excluded": "(excluded)",
        "scope.author-agent": "agent",
        "scope.author-operator": "operator",
        "scope.rule-excluded": "excluded from the scope: {rule}; restore with /scope add",
        "scope.rule-back": "back in the scope: {rule}",
        "scope.rule-removed": "removed from the scope: {rule}",
        "scope.rule-edited": "scope rule changed: {old} -> {new}",
        "scope.menu-exclude": "Exclude this rule",
        "scope.menu-restore": "Restore this rule",
        "scope.menu-edit": "Edit this rule",
        "scope.menu-remove": "Remove this rule",
        "scope.edit-prompt": "edit the scope rule",
        "scope.add-prompt": "add a scope rule",
        "scope.details-title": "Scope rule details (read-only)",
        "scope.details-state": "state: {state}",
        "scope.details-included": "included",
        "scope.details-excluded": "excluded",
        "scope.details-operator": "operator-managed rule; no automatic rationale",
        "scope.auto-included": "[scope] agent added {target}: {reason}",
        "scope.auto-declined": "[scope] agent kept {target} out: {reason}",
        "scope.auto-outside": (
            "[scope] {target} is unrelated to the scope — add it by hand if it belongs"
        ),
        "scope.skipped-before": (
            "previously skipped: {target}; not asking again — restore with /scope add"
        ),
        "hunt.title-stats": "Search progress",
        "hunt.no-searches": "No brute-force, fuzzing or spraying tasks in this plan yet",
        "hunt.quality.refuted": "refuted by evidence",
        "hunt.quality.doubtful": "evidence is mixed",
        "hunt.quality.supported": "supported by evidence",
        "hunt.quality.untested": "untested",
        "hunt.age": "age {age}",
        "hunt.stalled": "no evidence in {age}",
        "hunt.title-hypotheses": "◆ Hypotheses",
        "hunt.column.state": "STATE",
        "hunt.column.title": "HYPOTHESIS",
        "hunt.column.evidence": "PROOF",
        "hunt.column.age": "AGE",
        "hunt.no-hypotheses": "none yet — the graph is empty",
        "hunt.title-findings": "Top findings",
        "hunt.no-findings": "Nothing confirmed yet · start read-only recon in Journal",
        "hunt.hint": "{shortcut} opens the full findings board",
        "hunt.details-hint": "Click a hypothesis or task to expand its evidence and next test",
        "hunt.category.brute": "brute force",
        "hunt.category.fuzz": "content discovery",
        "hunt.category.spray": "password spray",
        "scope.services": "OPEN SERVICES · {count}",
        "scope.services-more": "+{count} hosts — open all services",
        "scope.services-title": "Open services",
        "scope.services-empty": "No open services observed",
        "constraints.title": "OPERATOR CONSTRAINTS · {count}",
        "constraints.hint": "/constraint deny|allow <text> · /constraint rm <id>",
        "constraints.deny": "DENY — prohibited interaction or action",
        "constraints.allow": "ALLOW — explicit interaction boundary",
        "ops.todo": "TODO — operation tasks",
        "ops.no-tasks": "No tasks yet · return to Journal and describe a read-only plan",
        "ops.gates": "Stage gates",
        "ops.coverage": "COVERAGE — unresolved checks",
        "ops.coverage-more": "+{count} more unresolved checks",
        "ops.heatmap": "MITRE ATT&CK technique heatmap",
        "ops.no-steps": "No techniques mapped yet",
        "bounty.scope": "Scope",
        "bounty.assets": "Assets: {count}",
        "bounty.findings": "Current findings",
        "strip.agents": "agents {running}/{total}",
        "strip.agent-now": " · ▶ {tool}",
        "strip.checklist": "steps {done}/{total} ↯",
        "strip.todo": "todo {done}/{total}",
        "mouse.copied": "copied {chars} chars",
        "mouse.auto-copied": "copied {chars} chars to the clipboard",
        "mouse.autocopy-on": "copy on select on: a released mouse selection goes to the clipboard",
        "mouse.autocopy-off": "copy on select off: select, then Cmd+C / Ctrl+Shift+C copies",
        "ascii.on": "ASCII-only markers enabled; /ascii restores Unicode",
        "ascii.off": "Unicode markers enabled; /ascii restores ASCII",
        "mouse.nothing-selected": "nothing is selected",
        "mouse.copy-hint": (
            "Cmd+C on macOS / Ctrl+Shift+C copies the selection. If the terminal takes "
            "Cmd+C: Option+drag in iTerm2, ⌘R (Allow Mouse Reporting) in Terminal.app, "
            "Shift+drag on Linux. Ctrl+C always cancels."
        ),
        "clipboard.osc52-unconfirmed": (
            "sent {chars} chars via OSC 52; clipboard delivery is unconfirmed"
        ),
        "clipboard.failed": "clipboard copy failed: {error}",
        "clipboard.osc52-only": (
            "no clipboard tool reachable (pbcopy, wl-copy, xclip, xsel); the copy went "
            "via OSC 52 only. If paste is empty: install wl-clipboard or xclip, or in "
            "tmux enable `set -g set-clipboard on`."
        ),
        "mouse.enabled": "mouse capture on (drag to select; Cmd+C / Ctrl+Shift+C copies)",
        "sandbox.mode": "host shell confinement: {mode}",
        "sandbox.unavailable": (
            "confinement set to {mode}, but bwrap is not installed — "
            "commands run unconfined until it is"
        ),
        "mouse.disabled": "mouse capture off — the terminal handles selection and copy natively",
        "side.swarm": "SWARM",
        "side.access": "TARGETS",
        "side.access-empty": "no reachable targets yet",
        "side.creds": "LOOT",
        "loot.flag": "flag {flag} — its proof artifact is one step from here",
        "loot.secret": "secret {name} — value stays masked until copied",
        "loot.findings": "FINDINGS",
        "loot.creds": "CREDENTIALS",
        "loot.flags": "FLAGS",
        "loot.no-creds": "no credentials yet · complete read-only recon in Journal first",
        "loot.no-flags": "no flags yet · complete read-only recon in Journal first",
        "loot.used": "used",
        "loot.interaction": "click a credential or flag for details · C copies there",
        "loot.copy": "LOOT value copied",
        "loot.export-error": "LOOT export failed: {error}",
        "side.more": "▾ {left} more…",
        "side.scope-title": "Scope targets",
        "side.loot-title": "Loot",
        "side.list-hint": "read-only list — Esc closes",
        "side.list-empty": "(empty)",
        "side.secret-saved": "[vault] stored {name}",
        "side.creds-empty": "no loot yet — flags and secrets land here",
        "side.workspace": "workspace",
        "strategist.review-task": (
            "A fact was just confirmed: {fact}. Re-read the attack map this "
            "opens: propose the next testable hypotheses with "
            "propose_hypothesis, most probable first; skip anything already "
            "on the board."
        ),
        "strategist.spawned": "[strategist] new fact — reviewing vectors (run {run})",
        "newop.title": "New operation tab",
        "newop.name": "operation name",
        "newop.scope": "scope includes, comma-separated (empty = fully denied)",
        "newop.created": "new operation tab: {name} ({mode})",
        "goal.current": "[goal] {goal}",
        "goal.empty": "[goal] no completion condition set",
        "goal.set": "[goal] done when: {goal} — the run continues until a judge says so",
        "goal.adopted": "◎ goal taken from the task: {goal}",
        "chat.goal-hint": "Completion condition for this operation: {goal}",
        "chat.goal-met": "◎ the judge says the condition holds — finishing",
        "chat.engine-start": "engine: driving persisted exploration in the background",
        "chat.engine-result": "engine: {state} · steps={steps}{reason}",
        "chat.goal-not-met": "[goal] the judge says the condition is not met — continuing",
        "chat.goal-not-met-note": (
            "[harness] The goal condition is not met yet according to the judge. Keep "
            "working: make the next tool call instead of summarizing."
        ),
        "chat.goal-unproven": "goal not credited: the store holds no proof ({missing})",
        "chat.goal-unproven-note": (
            "[harness] The judge considers the goal met, but the store does not prove it: "
            "{missing}. Record the proof (record_fact / finalize_result with run_ids "
            "or bound artifact_ids, propose_finding) or keep working."
        ),
        "chat.goal-judge-failed": "[goal] judge unavailable, falling back to the counter",
        "chat.finalization-detail": "[goal] {code}: {recovery}",
        "chat.frame-reason.completed": "[turn] settled: the goal is met with proof",
        "chat.frame-reason.parked": (
            "[turn] parked at a checkpoint — the work can go on, nothing is decided"
        ),
        "chat.frame-reason.needs_operator": "[turn] stopped: an operator decision is needed",
        "chat.frame-reason.process_circuit_open": (
            "[turn] stopped: the host is unavailable; collected results are preserved"
        ),
        "chat.frame-reason.halted": "[turn] stopped by the operator",
        "chat.frame-reason.failed": "[turn] failed: the model, a guard or the run broke",
        "chat.frame-did": "done this turn:\n{lines}",
        "chat.frame-nothing": "nothing recorded this turn",
        "chat.frame-remaining": "still open:\n{lines}",
        "chat.frame-blockers": "in the way:\n{lines}",
        "chat.frame-next": "next: {action}",
        "chat.domain-summary": (
            "[summary] findings={findings} · hypotheses={closed}/{total} · artifacts={artifacts}"
        ),
        "finalize.prompt": (
            "Finalize the operation using existing evidence only. Do not start new research."
        ),
        "finalize.not-waiting": "There is no finalization waiting for the operator.",
        "finalize.facts": "[finalize] eligible facts: {ids}",
        "finalize.blockers": "[finalize] unresolved: {ids} | runs: {runs} | approvals: {approvals}",
        "finalize.proof": "Proof still missing for the finish line: {missing}",
        "finalize.ready": "Ready to complete: /finalize resume",
        "finalize.waiting": (
            "WAITING_OPERATOR: resolve results with /graph and /finalize, then /finalize resume"
        ),
        "finalize.busy": "A turn is already running; finish it before resuming finalization.",
        "chat.open-hypotheses": "[goal] {count} hypotheses still need a result — continuing",
        "chat.open-hypotheses-note": (
            "Do not conclude yet. Test or close these hypotheses with evidence or "
            "a concrete reason: {ids}. Any new hypothesis opened during this review "
            "must be checked too. After all are closed, reason through the results "
            "and give the main conclusion."
        ),
        "goal.cleared": "[goal] cleared, back to the round counter",
        "goal.ceiling": (
            "[goal] ceiling: {steps} steps / {seconds} s — progress does not buy past it"
        ),
        "tabmenu.rename": "Rename this tab",
        "tabmenu.close": "Close this tab (keep the operation)",
        "tabmenu.close-others": "Close the other tabs (they stay saved)",
        "tabmenu.delete": "Delete… (permanent)",
        "tabmenu.name-prompt": "new operation name",
        "tabmenu.approval": "approval {count}",
        "tabmenu.error": "error",
        "tabmenu.new": "new",
        "tabmenu.hint": "Click the active tab (or right-click any) for rename / close / delete",
        "delete.title": "Delete operation?",
        "delete.consequences": (
            "The journal, tool runs, findings and evidence will be permanently deleted."
        ),
        "delete.warning": "A running operation must be stopped before deletion.",
        "delete.cancel": "Cancel",
        "delete.confirm": "Delete operation",
        "operations.title": "Operations",
        "operations.hint": "Enter switches · r renames · d deletes (from the DB) · Esc closes",
        "operations.empty": "no operations yet",
        "project.new-title": "Folder for the new task?",
        "project.new-hint": "Enter continues to operation details; Esc cancels",
        "project.title": "Which project?",
        "project.hint": "Enter opens it; Esc keeps the current directory",
        "project.manual": "… another path",
        "project.path": "absolute directory path",
        "project.missing": "no such directory: {path}",
        "project.current-marker": "  (current)",
        "project.switched": "[project] now working in {path}",
        "trust.title": (
            "Trust this directory? Samurai AI runs commands here as your user."
        ),
        "trust.consequences": (
            "Writes are confined to this directory; commands still run on the host "
            "as you and can read elsewhere (use the sandbox for full isolation). "
            "Trust only a directory you control; remembered until /trust."
        ),
        "trust.manifest-warning": (
            "This directory carries agent config ({files}) that can shape "
            "what runs. Review it before trusting."
        ),
        "trust.always": "Trust always",
        "trust.session": "Trust this session only",
        "trust.deny": "Deny",
        "trust.granted": "directory access granted: {path}",
        "trust.denied": "directory access denied: {path} — /trust to reconsider",
        "trust.untrusted-marker": " (untrusted)",
        "trust.state-trusted": "directory: {path} (trusted)",
        "trust.state-denied": "directory: {path} (denied)",
        "yolo.enabled": "YOLO mode on: commands run without permission prompts",
        "yolo.disabled": "YOLO mode off: permission prompts enabled",
        "permission.mode.ask": "permission mode: ask before every command",
        "permission.mode.yolo": "permission mode: yolo - no prompts, agent may still ask",
        "permission.mode.never": "permission mode: never ask, agent decides alone",
        "plan.on": "plan mode on: only read-only tool calls run",
        "plan.off": "plan mode off: tool calls run again",
        "plan.proposal-hint": "≡ /applyplan accepts the plan, /discardplan drops it",
        "plan.no-proposal": "no plan proposal on screen",
        "plan.applied": "plan accepted: {title} ({count} tasks)",
        "plan.discarded": "plan proposal dropped",
        "plan.leave-action": "leave plan mode",
        "plan.blocked": "plan mode: {command}",
        "goal.none": "no current goal — start one with /goal <objective>",
        "goal.no-operation": "create or open an operation first",
        "goal.need-text": "give an objective: /goal next <objective>",
        "goal.blocked": "goal blocked: {reason}",
        "goal.budget-extended": "goal budget spent — raised to {steps} steps · {seconds}s",
        "goal.strip.active": "goal · {steps} steps · {seconds}s",
        "goal.strip.paused": "goal paused · {steps} steps · {seconds}s",
        "goal.strip.blocked": "goal blocked · {steps} steps · {seconds}s",
        "goal.strip.queued": "goal queued · {steps} steps",
        "goal.strip.complete": "goal complete · {steps} steps",
        "goal.strip.cancelled": "goal cancelled · {steps} steps",
        "lang.current": "Current language: {locale} (available: ru, en)",
        "lang.changed": "Language changed to {locale}",
        "lang.invalid": "Unsupported language: {locale}. Use ru or en.",
        "chooser.title": "Choose your language / Выберите язык",
        "chooser.english": "English",
        "chooser.russian": "Русский",
        "oauth.usage": "[oauth] usage: /oauth <provider>",
        "oauth.not-configured": (
            "[oauth] {provider}: set model.oauth.{provider}.issuer and .client_id first"
        ),
        "oauth.open": "[oauth] open {url}",
        "oauth.code": "[oauth] code: {code}",
        "oauth.saved": "[oauth] token stored for {provider}",
        "model.key-prompt": "API key for {provider} (stored in the vault)",
        "model.key-saved": "[model] key saved for {provider}",
        "model.picker-title": "Select model and reasoning",
        "model.picker-models": "Model (from registry and provider APIs)",
        "model.picker-reasoning": "Reasoning effort",
        "model.picker-hint": (
            "Arrows to move, / to filter, Tab switches column, Enter applies, Esc cancels"
        ),
        "model.picker-hint-back": (
            "Arrows to move, / to filter, Tab switches column, Enter applies, Esc goes back"
        ),
        "model.discovery-checking": "Checking {provider} and discovering models…",
        "model.discovery-cancel": "Cancel discovery",
        "model.discovery-cancelled": "Discovery cancelled; the draft was not saved",
        "model.custom-fetching-provider": "Checking {provider} and discovering models…",
        "model.custom-edit-draft": "Editing the saved draft; nothing has been committed",
        "model.filter-placeholder": "Filter models (fuzzy search)",
        "model.filter-empty": "No models match this filter",
        "model.metadata-unknown": "context · capabilities · price: unknown",
        "model.metadata": (
            "context {context} · tools {tools} · stream {streaming} · vision {vision} · "
            "{locality} · price {price}"
        ),
        "model.capability-yes": "yes",
        "model.capability-no": "no",
        "model.price-unknown": "unknown",
        "model.price-free": "free (local)",
        "model.local": "local",
        "model.cloud": "cloud",
        "model.reasoning-off": "no override / provider default",
        "model.reasoning-off-ollama": "explicitly disable thinking",
        "model.reasoning-low": "low, if supported by the provider",
        "model.reasoning-medium": "medium, if supported by the provider",
        "model.reasoning-high": "high, if supported by the provider",
        "model.reasoning-default": "Default: {level} · support varies by provider",
        "model.selected": "default model: {model} | reasoning: {reasoning}",
        "handoff.status": "active model: {active} | execution model: {execution}",
        "handoff.set": "execution model: {model}; planning cycle restarted",
        "handoff.off": "execution handoff disabled",
        "handoff.restarted": "planning cycle restarted",
        "handoff.busy": "wait for the active turn before changing model routing",
        "handoff.no-operation": "open an operation before restarting its model route",
        "handoff.changed": "execution model continues this operation: {model}",
        "guard.no-operation": "open an operation before managing stream rules",
        "guard.empty": "no stream rules configured for this operation",
        "guard.usage": (
            "usage: /guard add <name> <text|tools|all> <remind|interrupt> "
            "<regex> | <reminder>; /guard rm <name>"
        ),
        "guard.item": (
            "[guard] {name} · {scope} · {mode} · /{pattern}/ → {reminder}"
        ),
        "guard.added": "stream rule saved: {name}",
        "guard.removed": "stream rule removed: {name}",
        "guard.missing": "stream rule not found: {name}",
        "guard.busy": "wait for the active turn before changing stream rules",
        "guard.matched": "stream rule {name}: {action}",
        "guard.retry": "retrying the model round after a rule match ({attempt}/4)",
        "guard.blocked": "turn blocked: the same stream rule kept matching after 4 retries",
        "reviewer.no-operation": "open an operation before configuring its reviewer",
        "reviewer.usage": (
            "usage: /reviewer on <model> [fallback] | /reviewer off | "
            "/reviewer dismiss <id> <reason>"
        ),
        "reviewer.status": "reviewer: {model} | fallback: {fallback}",
        "reviewer.on": "reviewer enabled: {model} | fallback: {fallback}",
        "reviewer.off": "reviewer disabled",
        "reviewer.already-off": "reviewer is already disabled",
        "reviewer.busy": "wait for the active turn before changing the reviewer",
        "reviewer.failed": "reviewer failed; the operation continues without it",
        "reviewer.note": "reviewer {severity}: {text}",
        "reviewer.blocker": "reviewer blocker {id}: {text}",
        "reviewer.resolved": "blocker {id} answered: {text}",
        "reviewer.dismissed": "blocker {id} dismissed by the operator",
        "reviewer.open": "open blockers: {items}",
        "reviewer.gate-nudge": "an open reviewer blocker holds the sign-off — asking for an answer",
        "reviewer.gate-blocked": (
            "turn stopped: reviewer blockers {ids} are still open — answer them, or "
            "/reviewer dismiss <id> <reason>"
        ),
        "experiment.no-operation": "open an operation before starting an experiment",
        "experiment.none": "no experiment configured",
        "experiment.usage": (
            "usage: /experiment start <metric> <lower|higher> <1-20> | <command>; "
            "/experiment off; /experiment resume"
        ),
        "experiment.busy": "wait for the active turn before starting or resuming",
        "experiment.paused": "experiment paused; no new iteration will start",
        "experiment.started": (
            "experiment started: {metric} ({direction}), limit {limit} runs"
        ),
        "experiment.status": (
            "[experiment] {status} · metric={metric} · best={best} · "
            "runs={runs}/{limit} · pending={pending} · gene={gene}"
        ),
        "experiment.candidate": "shadow experiment candidate: {gene}",
        "experiment.run": "experiment {run}: metric={value}, exit={code}",
        "experiment.begin-prompt": (
            "Begin the bounded experiment. Establish the baseline, then iterate on "
            "shadow genes with the experiment tools. Never change the benchmark command."
        ),
        "experiment.resume-prompt": (
            "Resume the paused experiment from its recorded pending run or next candidate."
        ),
        "handoff.continue": (
            "[harness] The operation now continues with {model}. Follow the existing checklist, "
            "use the preserved tool results, and do not restart completed work:\n{checklist}"
        ),
        "model.empty": "No models available; check provider health",
        "model.current-marker": " (current)",
        "model.custom-title": "Add custom OpenAI-compatible endpoint",
        "model.custom-id": "endpoint id (lowercase, e.g. provider)",
        "model.custom-url": "base URL (e.g. https://api.example.com/v1)",
        "model.custom-key": "API key (optional; stored encrypted in the vault)",
        "model.custom-tls": "TLS certificate verification",
        "model.custom-tls-on": "on (recommended)",
        "model.custom-tls-off": "off — accept any certificate (MITM roots)",
        "model.custom-fetch": "Connect & fetch models",
        "model.custom-fetching": "connecting and fetching models…",
        "model.custom-replace": (
            "endpoint {id} already exists; press Connect again to verify and replace it"
        ),
        "model.custom-pick": "Pick a model with arrows and Enter — or type a name below",
        "model.custom-no-models": (
            "no models discovered; enter a model name below to register the endpoint"
        ),
        "model.custom-manual": "or type a model name and press Enter",
        "model.custom-invalid": "endpoint id and base URL are required",
        "model.custom-stale": (
            "fields changed since discovery; press Connect to validate the updated endpoint"
        ),
        "model.custom-failed": "failed: {error}",
        "model.discovery-auth": (
            "authorization failed: {error}. Check the API key, then retry or edit the endpoint"
        ),
        "model.discovery-tls": (
            "TLS verification failed: {error}. Check the CA and URL; disable verification "
            "only if you accept the risk"
        ),
        "model.discovery-timeout": (
            "connection timed out: {error}. Check the VPN/VM and endpoint, then retry"
        ),
        "model.discovery-http": (
            "provider returned HTTP {status}: {error}. Check URL and credentials"
        ),
        "model.discovery-unavailable": (
            "provider unavailable: {error}. Check transport and retry, or enter a model manually"
        ),
        "connect.title": "Connect a provider",
        "connect.hint": (
            "Enter configure · t test · e edit custom · d remove custom · Esc cancel"
        ),
        "connect.add-custom": "+ Other — custom OpenAI-compatible endpoint…",
        "connect.status-no-key": "no key required",
        "connect.status-key-saved": "key saved",
        "connect.status-needs-key": "needs API key",
        "connect.health-unchecked": "unchecked",
        "connect.health-checking": "checking",
        "connect.health-healthy": "healthy",
        "connect.health-unavailable": "unavailable",
        "connect.remove-title": "Remove custom provider",
        "connect.remove-hint": "Choose a replacement when the active model would be removed",
        "connect.remove-empty": "No removal action is available",
        "connect.remove-replace": "Use {model}",
        "connect.remove-reset": "Clear the default model and remove this provider",
        "connect.remove-confirm": "Remove {id}",
        "connect.remove-failed": "Could not remove provider: {error}",
        "connect.removed": "Provider removed: {id}",
        "connect.current-marker": " (current)",
        "app.stop-hint": "stopping after the current results are checked — Ctrl+C again to exit",
        "chat.stop-note": "[harness] The operator stopped the run: check the results of every "
        "open hypothesis, show what they mean and finish this answer without "
        "opening new directions.",
        "app.stop-done": "stopped",
        "app.quit-hint": "press Ctrl+C again to exit",
        "reconcile.unknown": "interrupted before the result: unknown external result — {runs}",
        "phase.current": "phase {phase}; chain: {phases}",
        "phase.override": "operator override is in force: {reason}",
        "phase.auto": "phase follows the evidence",
        "phase.cleared": "override cleared — the phase follows the evidence again",
        "phase.set": "phase set to {phase}: {reason}",
        "phase.bad": "cannot set the phase: {detail}",
        "reconcile.report": (
            "actions-marked-unknown={actions} | tool-runs-marked-failed={runs} | "
            "resumable-tasks={tasks} | pending-approvals={approvals}"
        ),
        "list.none": "(none)",
    },
    "ru": {
        "input.attach-missing": "[attach] файла нет: {path}",
        "input.attached": "[attach] вставлено {path} ({chars} символов)",
        "input.attach-untrusted": "[attach] директория не доверена — {path} не приложен",
        "input.attach-outside": "[attach] вне рабочей директории: {path}",
        "input.attach-binary": "[attach] {path} — бинарный ({size} байт), только имя",
        "input.attach-image": "[attach] {path} — изображение, содержимое через read_image",
        "input.attach-cut": "[attach] {path}: первые {chars} из {size} байт",
        "input.attach-redacted": "замаскировано секретов: {count}",
        "input.placeholder": "Введите команду; /help показывает возможности ядра операции",
        "input.home-placeholder": "Опишите задачу или введите /команду…",
        "welcome.help-hint": "Введите /help для списка команд.",
        "help.help": "/help             Показать доступные команды",
        "help.status": "/status           Показать текущую операцию и сводку ядра",
        "help.metrics": "/metrics          Показать метрики эффективности операции",
        "help.scope": "/scope [цель]     Показать правила области или проверить цель",
        "help.plan": "/plan             Показать текущий план и этап жизненного цикла",
        "help.tasks": "/tasks            Открыть доску плана",
        "help.gates": "/gates            Показать контрольные гейты",
        "help.findings": "/findings         Открыть доску находок",
        "help.evidence": "/evidence         Показать артефакты-доказательства",
        "help.approvals": "/approvals        Показать запросы на доступ",
        "help.snapshots": "/snapshots        Показать снимки операции",
        "help.reconcile": "/reconcile        Свести прерванные действия восстановления",
        "help.tools": "/tools            Показать зарегистрированные инструменты",
        "help.runs": "/runs             Показать запуски инструментов текущей операции",
        "help.agents": "/agents          Показать запуски агентов текущей операции",
        "help.swarm": "/swarm           Показать параллельные swarm-запуски операции",
        "chat.closed": "вкладка закрыта: {name}",
        "chat.deleted": "операция удалена: {name}",
        "chat.close-busy": "прогон идёт — закрой, когда закончится",
        "chat.parallel-limit": (
            "уже выполняются {count} основные задачи — дождитесь завершения "
            "или остановите одну; ввод сохранён"
        ),
        "chat.lessons": "уроки из прошлых исходов (принятые, принадлежат коду):\n{digest}",
        "lessons.empty": "уроков пока нет — их учат исходы, `/lessons extract` их читает",
        "lessons.extracted": "уроков допущено: {count}",
        "lessons.status": "урок {lesson} → {status}",
        "lessons.mode": "режим уроков: {mode}",
        "lessons.mode-line": "режим уроков: {mode}",
        "lessons.would-show": "shadow: inject показал бы уроков: {count}",
        "learned-skills.empty": (
            "выученных навыков пока нет — их учат завершённые операции, "
            "`/skills learned extract` их извлекает"
        ),
        "learned-skills.extracted": "выучено навыков: {count}",
        "learned-skills.status": "выученный навык {skill} → {status}",
        "learned-skills.mode": "режим выученных навыков: {mode}",
        "learned-skills.mode-line": "режим выученных навыков: {mode}",
        "learned-skills.curated": "выученных навыков отправлено в отставку: {count}",
        "constraint.empty": "ограничений в операции нет",
        "constraint.added": "ограничение записано: {text}",
        "constraint.removed": "ограничение {id} снято",
        "constraint.no-plan": "плана ещё нет — заведи план, прежде чем ограничивать задачу",
        "traffic.empty": "трафика в операции нет",
        "traffic.recorded": "трафик {pair}: {url}",
        "traffic.bound": "трафик {pair} привязан к {finding} как {role}",
        "traffic.clipped": " (обрезано)",
        "retest.usage": (
            "/retest <находка>  или  /retest verdict <id> <вердикт> <итог> | "
            "<доказательства> [| контроль] [| refs kind:id:role ... | override причина]"
        ),
        "retest.rules": (
            "[retest] reproduced/fixed требуют typed refs; fixed также контроль. "
            "Текст — только с явным audited override; inconclusive фиксирует блокер"
        ),
        "retest.started": "рететс {id} по находке {finding}",
        "retest.finished": "рететс {id}: {verdict}",
        "retest.finished-pair": "рететс {id}: {verdict}, контрольная пара {pair} привязана",
        "help.retest": "/retest <находка>  Перепроверить находку и записать вердикт",
        "help.traffic": "/traffic [bind <пара> <находка> <роль>]  Захваченные пары запрос/ответ",
        "auth.code": "Открой {url} и введи код {code}",
        "auth.signed-in": "вход выполнен: {who} ({role})",
        "auth.whoami": "{who} ({role})",
        "auth.signed-out": "сессия закрыта",
        "auth.no-session": "сессии не было",
        "auth.configured": "провайдер входа: {issuer}",
        "auth.issuer": "Issuer провайдера",
        "auth.client": "Client id",
        "auth.mapped": "{claim} теперь даёт {role}",
        "auth.unmapped": "{claim} больше не даёт роль",
        "auth.no-mappings": "ни один claim не сопоставлен роли; без сопоставления даётся viewer",
        "help.login": "/login [configure <issuer> <client_id>]  Вход через провайдера",
        "help.whoami": "/whoami          Кто вошёл и с какой ролью",
        "help.logout": "/logout          Закрыть сессию",
        "help.role": "/role [map <claim> <role>|rm <claim>]  Сопоставление claim роли",
        "team.owner": "владелец: {who}",
        "team.added": "{who} добавлен как {level}",
        "team.removed": "{who} снят",
        "team.transferred": "{who} теперь владеет операцией",
        "team.noted": "заметка к {id}",
        "team.note-prompt": "Заметка тому, кто подхватит",
        "board.section.notes": "ЗАМЕТКИ",
        "board.action.m": "оставить заметку",
        "help.team": (
            "/team [add <subject> [viewer]|rm|transfer|note <вид> <id> <текст>]  "
            "Кто на операции"
        ),
        "help.constraint": "/constraint [deny|allow|rm] <текст|id>  Границы задачи от оператора",
        "help.lessons": "/lessons [extract|adopt <id>|reject <id>|mode]  Уроки из исходов",
        "help.memory": "/memory [ws]     Показать записи campaign memory (фильтр workspace)",
        "help.skills": "/skills          Показать установленные доверенные skills",
        "help.playbooks": "/playbooks       Показать установленные custom playbooks",
        "help.secrets": "/secrets         Показать метаданные секретов (значения скрыты)",
        "help.assets": "/assets           Показать реестр активов bug bounty",
        "help.report": "/report           Показать сгенерированные отчеты",
        "help.hypotheses": "/hypotheses       Показать журнал гипотез CTF/HTB",
        "help.flags": "/flags            Показать реестр флагов CTF/HTB",
        "help.attack-path": "/attack-path      Показать attack path red team",
        "help.debrief": "/debrief          Показать сгенерированные debrief-отчеты",
        "help.test-cases": "/test-cases       Показать запланированные test cases",
        "help.runbook": "/runbook          Показать сгенерированные runbook",
        "help.lang": "/lang [ru|en]     Показать или сменить язык интерфейса",
        "help.model": "/model           Выбрать модель по умолчанию и уровень рассуждений",
        "help.handoff": "/handoff [model|restart|off]  Настроить исполняющую модель",
        "help.guard": "/guard [add|rm]  Правила генерации для текущей операции",
        "help.reviewer": "/reviewer [on model [fallback]|off]  Независимая рецензия",
        "help.experiment": "/experiment [start|off|resume]  Эксперименты с shadow-генами",
        "help.copy": "/copy [code]      Скопировать последний ответ (или блок кода)",
        "help.select": (
            "выделение мышью  Drag; Cmd+C (macOS) / Ctrl+Shift+C копирует; "
            "native: Option+drag (iTerm2), ⌘R (Terminal.app), Shift+drag (Linux)"
        ),
        "help.expand": "/expand           Раскрыть свёрнутый вывод команд полностью",
                "inspector.title": "Запуск {run} · {tool} v{version}",
        "inspector.section.definition": "ИНСТРУМЕНТ",
        "inspector.section.parameters": "ПАРАМЕТРЫ (redacted)",
        "inspector.section.scope": "SCOPE-РЕШЕНИЕ (пере-проверено сейчас)",
        "inspector.section.approval": "APPROVAL",
        "inspector.section.egress": "EGRESS",
        "inspector.section.artifacts": "АРТЕФАКТЫ",
        "inspector.section.output": "ВЫВОД",
        "inspector.section.trust": "ДОВЕРИЕ",
        "inspector.none": "нет",
        "inspector.hint": "клавиши: {keys} · Esc закрывает",
        "inspector.risk": "риск {risk} · сеть {network} · read-only {read_only}",
        "inspector.status": "статус {status} · exit {code}",
        "inspector.approval-line": "{action} · {status} · решил {who}",
        "inspector.egress-line": "{verdict} {host}:{port} ({bytes} байт)",
        "inspector.artifact-line": "{kind} {id} · sha256 {sha256} · {size} байт",
        "inspector.trust-line": "{trust}{warnings}",
        "inspector.warnings": " · предупреждений об инъекции: {count}",
        "inspector.unknown-run": "запуск {run} не найден",
        "inspector.no-runs": "в этой операции ещё нет запусков",
        "inspector.copy-command": "команда скопирована",
        "help.new": "/new              Создать операцию в выбранной папке",
        "help.cd": "/cd [path]       Создать операцию в другой папке",
        "help.open": "/open             Открыть последнюю операцию",
        "help.close": "/close            Закрыть вкладку; операция сохраняется (Ctrl+W)",
        "keys.title": "Клавиши",
        "keys.hint": "Enter перебиндивает · Esc закрывает",
        "keys.empty": "нет действий для перебиндинга",
        "keys.capture-title": "Нажмите клавишу для: {action}",
        "keys.capture-current": "сейчас: {pressed}",
        "keys.capture-hint": "Esc отменяет перебиндинг",
        "keys.conflict": "{pressed} занято: {owner}",
        "keys.invalid": "{pressed}: {error}",
        "keys.bound": "{action} → {pressed}",
        "keys.unsaved": "биндинг применён, но не сохранён ({error})",
        "keys.problem": "клавиши: {problem}",
        "keys.action.quit": "остановить прогон / выход",
        "keys.action.copy": "копировать выделение",
        "keys.action.journal": "показать журнал",
        "keys.action.palette": "палитра команд",
        "keys.action.help": "справка по клавишам",
        "keys.action.status": "статус и использование",
        "keys.action.next": "открыть следующее действие",
        "keys.action.inspect": "инспектор запуска",
        "keys.action.sessions": "сессии субагентов",
        "keys.action.attach": "подключиться к сессии",
        "settings.title": "Ключи провайдеров для инструментов",
        "settings.hint": "Enter — задать · d — стереть · q — закрыть (видно только задан/пусто)",
        "settings.placeholder": "вставь ключ, Enter сохранит",
        "settings.rounds-row": "лимиты · раундов команд за ход · сейчас: {value}",
        "settings.rounds-placeholder": "раундов за ход (4-200)",
        "settings.rounds-bad": "не число: {value}",
        "settings.rounds-set": "лимит раундов за ход: {value}",
        "settings.models": "сами модели выбираются через /model",
        "settings.set": "задан",
        "settings.empty": "пусто",
        "settings.opened": "ключи подставляются по имени переменной при запуске инструмента",
        "keys.action.tasks": "доска плана",
        "keys.action.findings": "доска находок",
        "keys.action.steer": "steering текущего хода",
        "keys.action.shell": "фон для shell-задачи",
        "keys.action.expand": "раскрыть свёрнутый блок",
        "keys.action.plan": "режим плана",
        "keys.action.view-journal": "Журнал",
        "keys.action.view-ops": "OPS",
        "keys.action.view-bounty": "Находки",
        "keys.action.view-tasks": "Задачи",
        "keys.action.side": "Боковые панели",
        "keys.action.view-next": "Следующая вкладка",
        "keys.action.view-previous": "Предыдущая вкладка",
        "keys.action.retry": "Отправить последнее сообщение заново",
        "keys.action.op-next": "Следующая операция",
        "keys.action.op-previous": "Предыдущая операция",
        "keys.action.op-close": "Закрыть вкладку операции",
        "keys.action.follow": "Следовать за хвостом журнала",
        "keys.action.search": "Поиск по журналу",
        "keys.action.search-next": "Следующее совпадение",
        "keys.action.search-prev": "Предыдущее совпадение",
        "help.keys": "/keys             Перебиндить глобальные клавиши",
        "theme.title": "Тема",
        "theme.hint": "Enter применяет · Esc закрывает",
        "theme.empty": "в каталоге конфигурации нет файлов тем",
        "theme.current": "· текущая",
        "theme.label.dark": "тёмная",
        "theme.label.light": "светлая",
        "theme.label.high-contrast": "высокий контраст",
        "theme.label.samurai": "Samurai · ink / steel / copper",
        "theme.label.samurai-ink": "Samurai Ink · чернила / киноварь / сталь",
        "theme.applied": "тема: {name}",
        "theme.unknown": "неизвестная тема {name}",
        "theme.unsaved": "тема применена, но не сохранена ({error})",
        "theme.problem": "тема: {problem}",
        "help.theme": "/theme            Выбрать цветовую тему",
        "board.hint": "{actions} · F фильтр · Enter детали · Esc закрывает",
        "board.plan-title": "План",
        "board.finding-title": "Находки",
        "board.task-title": "Задача {task}",
        "board.finding-title-one": "Находка {finding}",
        "board.detail-hint": "{actions} · Esc закрывает",
        "board.graph-title": "Граф исследования",
        "board.graph-title-one": "Узел графа {node}",
        "board.graph-bare": "(без артефакта)",
        "board.graph-hint-prompt": "текст подсказки агенту",
        "board.no-graph": "Графа пока нет — агент открывает интенты своими инструментами.",
        "board.section.graph-node": "узел",
        "board.section.graph-state": "состояние",
        "board.section.graph-text": "текст",
        "board.section.graph-artifacts": "артефакты",
        "board.section.graph-lineage": "родословная",
        "board.section.graph-reason": "причина",
        "board.group.intents": "интенты",
        "board.group.hints": "подсказки",
        "board.group.facts": "факты",
        "board.group.findings": "находки",
        "board.trace-tooltip": (
            "Сохранить трейс подсвеченной задачи (запуски, артефакты, находки) "
            "в JSON — или клавиша W"
        ),
        "board.trace-saved": "[трейс] сохранён → {path}",
        "board.no-plan": "плана в операции нет",
        "board.no-findings": "находок пока нет",
        "board.no-artifacts": "в операции нет артефактов для прицепки",
        "board.needs-evidence": "у находки {finding} нет доказательств — их прицепляет E",
        "board.duplicate-of": "id находки-оригинала ({candidates})",
        "board.evidence-of": "id артефакта для прицепки ({candidates})",
        "board.done": "{action}: {item}",
        "board.group.open": "открытые",
        "board.group.done": "завершённые",
        "board.group.gates": "гейты",
        "board.group.validated": "валидированные",
        "board.group.closed": "закрытые",
        "board.section.state": "СОСТОЯНИЕ",
        "board.section.text": "ТЕКСТ",
        "board.section.deps": "ЗАВИСИТ ОТ",
        "board.section.requires": "ТРЕБУЕМЫЕ АРТЕФАКТЫ",
        "board.section.runs": "ВЫЗОВЫ ИНСТРУМЕНТОВ",
        "board.section.children": "СУБАГЕНТЫ",
        "board.section.remediation": "РЕМЕДИАЦИЯ",
        "board.section.traffic": "ТРАФИК",
        "board.action.t": "прицепить трафик",
        "board.action.y": "отвязать трафик",
        "board.no-traffic": "трафика в операции нет",
        "board.traffic-of": (
            "Пару прицепить, и роль ({roles}, по умолчанию supporting): {candidates}"
        ),
        "board.traffic-bound": "Какую привязку снять: {candidates}",
        "board.section.evidence": "ДОКАЗАТЕЛЬСТВА",
        "board.section.duplicate": "ДУБЛЬ ОТ",
        "board.task-state": "статус {status}",
        "board.task-risk": "риск {risk}",
        "board.finding-state": "тяжесть {severity} · статус {status}",
        "board.graph-action.s": "остановить",
        "board.graph-action.p": "вернуть",
        "board.graph-action.x": "удалить",
        "board.graph-action.d": "отклонить",
        "board.graph-action.n": "подсказка",
        "board.action.n": "подсказка",
        "board.action.s": "начать",
        "board.action.d": "завершить",
        "board.action.k": "пропустить",
        "board.action.b": "заблокировать",
        "board.action.p": "в pending",
        "board.action.c": "передать субагенту",
        "board.action.g": "пройти гейт",
        "board.action.v": "валидировать",
        "board.action.x": "ложное",
        "board.action.u": "дубль",
        "board.action.r": "отчёт",
        "board.action.e": "прицепить доказательство",
        "help.tasks-board": "/tasks           Открыть доску плана (Ctrl-T)",
        "help.findings-board": "/findings        Открыть доску находок (Ctrl-F)",
        "attach.title": "Подключение к сессии",
        "attach.hint": "a одобрить · m сообщение · q отцепиться (работа идёт дальше)",
        "attach.resync": "отстал: пропущено событий {count}, пересинхронизация",
        "attach.snapshot": "снимок: фаза {phase}, прогонов {runs}, находок {findings}",
        "attach.unknown-result": "результат снаружи неизвестен — прогон не отчитался до падения",
        "attach.connected": "подключено; идём по журналу",
        "attach.message": "сообщение в журнал оператора",
        "attach.nothing-pending": "ничего не ждёт решения",
        "attach.approved": "одобрено: {action}",
        "attach.no-daemon": "нет демона сессии — поднимите `samurai serve`",
        "sessions.title": "Сессии субагентов",
        "sessions.hint": "Enter открывает · X останавливает · Esc закрывает",
        "sessions.empty": "субагентов пока нет — /subagent запускает",
        "sessions.row": "{run} · {status} · задача {task} · глубина {depth}",
        "sessions.detail-title": "Субагент {run} · задача {task}",
        "sessions.detail-hint": (
            "X останавливает · R возвращает задачу в pending · "
            "I открывает последний вызов · Esc закрывает"
        ),
        "sessions.section.summary": "СОСТОЯНИЕ",
        "sessions.section.steps": "ШАГИ",
        "sessions.section.calls": "ВЫЗОВЫ ИНСТРУМЕНТОВ",
        "sessions.section.notes": "ЗАМЕТКИ",
        "sessions.section.findings": "НАХОДКИ",
        "sessions.status": "статус {status} · глубина {depth}",
        "sessions.instruction": "задача {task}",
        "sessions.not-running": "субагент {run} не работает",
        "sessions.stopping": "останавливаю субагента {run}",
        "sessions.unknown": "неизвестный субагент {run}",
        "sessions.no-tool-runs": "этот субагент не вызывал инструментов",
        "sessions.replayed": "задача {task} возвращена в pending",
        "subagent.plan-title": "Сессии субагентов",
        "subagent.no-free-task": "в текущем плане нет свободной задачи",
        "subagent.empty-instruction": "дайте субагенту инструкцию",
        "subagent.busy": "субагент {run} ещё работает — сначала остановите его",
        "subagent.no-model": "модель по умолчанию не выбрана",
        "subagent.tool-started": "субагент {run} делегирован · клик открывает chat",
        "subagent.waiting": "ждём {run}; родитель продолжит автоматически",
        "subagent.started": "субагент {run} запущен на задаче {task}",
        "subagent.finished": "субагент {run} завершил: {status}",
        "subagent.no-notes": "субагент {run} не оставил заметок",
        "subagent.report": (
            "запусков {runs}, находок {findings}, закрыт с доказательствами: {proven}"
        ),
        "subagent.proven-yes": "да",
        "subagent.proven-no": "нет",
        "subagent.no-result": "субагент ничего не дал: {error}",
        "subagent.stopped": "субагент {run} закончил: {status}",
        "welcome.title": "Операция не открыта",
        "home.draft": "Новый draft",
        "home.note": "Опишите задачу — операция и scope будут подтверждены до запуска",
        "home.current-directory": "текущая директория",
        "welcome.palette": "Ctrl-P — все действия в одном месте",
        "welcome.new": "/new — создать операцию",
        "welcome.last": "/open — продолжить \"{name}\"",
        "welcome.no-last": "предыдущих операций пока нет",
        "welcome.hint": "первое сообщение тоже создаст операцию · ? покажет клавиши",
"help.inspect": "/inspect <run>    Инспектор запуска: параметры, scope, egress, артефакты",
        "palette.title": "Команды",
        "palette.placeholder": "фильтр…",
        "palette.empty": "ничего не найдено — Esc",
        "palette.group.session": "Сессия",
        "palette.recent": "недавняя",
        "palette.frequent": "частая",
        "hint.select": "выбрать",
        "hint.scope-details": "детали",
        "hint.scope-toggle": "вкл/выкл",
        "hint.scope-edit": "правка",
        "hint.scope-add": "+",
        "hint.scope-remove": "−",
        "hint.close": "закрыть",
        "hint.reveal": "вся команда",
        "hint.page-down": "следующая страница",
        "hint.page-up": "предыдущая страница",
        "palette.no-operation": "сначала создайте или откройте операцию",
        "palette.group.operation": "Операция",
        "palette.group.kernel": "Ядро",
        "palette.group.tools": "Инструменты и агенты",
        "palette.group.playbooks": "Плейбуки и данные",
        "palette.group.view": "Вид",
        "palette.group.control": "Управление",
        "palette.prompt.phase": "<имя фазы> <причина> | auto",
        "palette.prompt.target": "target для проверки",
        "palette.prompt.run": "id запуска",
        "palette.prompt.workspace": "workspace",
        "palette.prompt.provider": "id провайдера",
        "palette.prompt.locale": "ru или en",
        "palette.prompt.copy": "что копировать: ответ или код",
        "palette.prompt.goal": "формулировка либо status|pause|resume|cancel",
        "help.title": "Клавиши и команды",
        "help.section.current": "Текущий контекст",
        "help.current-idle": "{status} статус · {next_action} следующее действие",
        "help.current-scope": (
            "Enter {details} · x {toggle} · e {edit} · a {add} · Del {remove}"
        ),
        "help.hint": "PageUp/PageDown листать · q закрыть",
        "help.section.input": "Ввод",
        "help.section.streaming": "Пока агент работает",
        "help.section.panels": "Доступ и оверлеи",
        "help.line.input-enter": "Enter                 отправить",
        "help.line.input-ctrlp": "Ctrl-P                палитра команд",
        "help.line.input-help": "?                     этот список",
        "help.line.input-history": "Up / Down             история",
        "help.line.input-shell": "!команда              выполнить на хосте",
        "help.line.stream-steer": "Ctrl-S                вброс в текущий ход",
        "help.line.stream-stop": "Esc, Ctrl-C           прервать ход",
        "help.line.panel-keys": "1..9                  выбор в панели доступа",
        "help.line.board-open": "{tasks} / {findings}       открыть доску плана / находок",
        "help.line.board-actions": "S D K B P C G / V X U R E  действие над строкой",
        "help.line.board-filter": "F                     показать и завершённые",
        "help.section.boards": "На доске",
        "help.section.commands": "Слэш-команды",
        "help.line.panel-esc": "Esc                   закрыть верхний оверлей",
        "help.line.panel-expand": "Ctrl-E                развернуть свёрнутый вывод",
        "help.line.panel-copy": "c                     копировать блок / исходную команду",
        "help.ask": "/ask              Спрашивать перед каждой командой (режим по умолчанию)",
        "help.yolo": "/yolo             Режим YOLO (без запросов разрешений)",
        "help.never": "/never            Не спрашивать; агент тоже перестаёт задавать вопросы",
        "help.plan-mode": "Shift-Tab          Режим плана: только read-only вызовы",
        "help.goal": "/goal [цель|status|pause|resume|cancel|next <цель>]  Цель с бюджетом",
        "help.shell": "!команда          Выполнить на хосте без раунда модели",
        "help.undo": "/undo             Отменить последний промпт и его вывод",
        "help.rewind": "/rewind [n]       Вернуться на n промптов, сохранив заметку о сделанном",
        "help.compact": "/compact          Сжать контекст разговора",
        "help.clear": "/clear            Забыть переписку — здесь и в базе",
        "help.mouse": "/mouse            Захват мыши (выкл = обычное выделение терминала)",
        "help.autocopy": "/autocopy         Копировать выделение мышью при отпускании",
        "help.ascii": "/ascii            Переключить ASCII-маркеры",
        "help.density": "/density         Compact/comfortable плотность (Alt+D)",
        "help.motion": "/motion          Сокращённая анимация (Alt+M)",
        "help.filter": "/filter          Фильтр активности Журнала (Alt+F)",
        "help.copy-key": "Ctrl-Shift-C      Копировать выделение (двойной клик — слово)",
        "help.trust": "/trust           Управление доверием к директории",
        "help.exit": "/exit             Закрыть Samurai AI",
        "help.ctrl-o": "Ctrl-O            Переключить журнал событий",
        "help.ctrl-c": (
            "Ctrl-C            Копировать выделение; без выделения — остановка, затем выход"
        ),
        "error.unknown-command": "Неизвестная команда: {name}. Используйте /help.",
        "chat.no-model": "Модель по умолчанию не настроена — выберите её через /model.",
        "chat.new-task-title": "Новая задача",
        "chat.autonomy.never": (
            "Режим разрешений — never: оператор не смотрит каждый вызов и не "
            "будет отвечать на вопросы, поэтому решай сам, отмечай сделанные "
            "допущения в ответе и доводи задачу до конца."
        ),
        "chat.autonomy.ask": "",
        "chat.steer": "вброс в текущий ход: {text}",
        "chat.queue-hint": "в очереди на этот ход · Esc снимает последнее",
        "chat.queue-dropped": "↳ снято из очереди: {text}",
        "shell.empty": "shell-режим: наберите команду после !",
        "chat.undone": "последний промпт отменён — внешние команды уже выполнились и остаются",
        "chat.rewound": "откат на {turns} промпт(а): {count} сообщений убрано, заметка оставлена",
        "chat.rewind-busy": "дождитесь конца текущего хода",
        "chat.rewind-usage": "использование: /rewind [n] — на n промптов назад, по умолчанию 1",
        "chat.rewind-short": "откатить можно только {available} промпт(а)",
        "chat.undo-empty": "отменять нечего",
        "chat.compact-busy": "дождитесь конца текущего хода",
        "chat.truncated-retry": "ответ упёрся в лимит вывода внутри вызова — не выполнен",
        "chat.truncated-blocked": (
            "модель снова и снова упирается в лимит вывода внутри вызовов; ход остановлен"
        ),
        "chat.truncated-note": (
            "[harness] Your previous answer hit the output token limit while writing a "
            "tool call, so none of its calls were run (the arguments may be cut). Issue "
            "the calls again with shorter arguments: split a large script or file into "
            "several steps."
        ),
        "chat.compact-skip": "сжимать пока нечего",
        "chat.compacted": "сжато {count} ранних сообщений, оставлено {kept}",
        "chat.compact-prompt": (
            "Сожми разговор до короткой фактической сводки для себя: что "
            "пробовали, что сработало, что известно о цели, какие вопросы "
            "открыты. Факты сохраняй, болтовню выбрасывай."
        ),
        "shell.background": "убрано в фон: !{command}",
        "chat.system": (
            "Ты — Samurai, AI-агент, встроенный в терминал оператора "
            "(Samurai AI v{version}) на macOS. Рабочая директория: {cwd}. "
            "Ты МОЖЕШЬ выполнять реальные shell-команды на хосте через "
            "инструмент shell_exec (bash -lc); никогда не утверждай, что у "
            "тебя нет доступа к шеллу, — просто вызывай инструмент. "
            "Проверяй факты командами (id, uname, ls, ps, curl для целей "
            "в скоупе). Перед выполнением команда может требовать одобрения "
            "оператора; ограниченный вывод вернётся тебе как результат "
            "инструмента. Отвечай на языке оператора, кратко, код "
            "оформляй в Markdown. "
            "{autonomy}"
        ),
        "chat.timeout-repeat": (
            "probe уже упал по таймауту (run={run}); повтор не запускаю — "
            "измени гипотезу или параметры"
        ),
        "chat.tool-denied": "отклонено оператором: {command}",
        "chat.filesystem-denied": "filesystem scope denied: {paths}; scratch — /tmp или /var/tmp",
        "chat.state-none": "(нет)",
        "chat.operation-state": (
            "Текущее состояние операции по записям harness:\n"
            "TARGETS: {targets}\n"
            "SCOPE include: {includes}\n"
            "SCOPE exclude: {excludes}\n"
            "TASKS: {tasks}{scope_empty}"
        ),
        "chat.state-scope-empty": (
            "\nSCOPE пуст: сначала добавь цель из задачи через add_scope. "
            "Отказ до этого означает работающую границу, а не причину "
            "прекращать исследование."
        ),
        "chat.doctrine": (
            "Работай цель как оператор, а не как краулер: есть форма регистрации — "
            "зарегистрируйся и залогинься; после логина перечисли, что изменилось; "
            "на форме входа попробуй очевидные дефолты; иди по state-changing "
            "фичам (бронирование, загрузки, заметки, комментарии), прежде чем "
            "решить, что там ничего нет. Каждую проверяемую идею записывай через "
            "open_intent, каждый подтверждённый факт — через record_fact: "
            "следующий ход начинается с записанного, а не с этого чата. "
            "Прежде чем трогать хост, которого нет на доске SCOPE, проверь его "
            "через check_scope; если он относится к задаче — расширь скоуп через "
            "add_scope (один wildcard вместо множества субдоменов): каждое "
            "добавление пишется в журнал, оператор может откатить."
        ),
        "chat.structure-nudge": (
            "[прогресс] {count} вызовов shell и ноль записей — структура пустая"
        ),
        "scope.extended": "[скоуп] добавлено: {rules}",
        "provision.retry": "прошлая попытка упала — эта повторяет её осознанно",
        "provision.ready": "{tool} установлен и проверен",
        "scope.ask-title": "Команда обращается за скоуп",
        "scope.ask-hint": "Enter — добавить в скоуп и выполнить · s — пропустить",
        "scope.edited": "[скоуп] добавлено: {added} · удалено: {removed}",
        "chat.structure-note": (
            "[harness] Много вызовов shell без единой записи. Остановись и зафиксируй "
            "состояние: подтверждённые факты — через record_fact, следующее "
            "проверяемое направление — через open_intent, затем продолжай."
        ),
        "chat.plan-nudge": "[прогресс] задач в плане нет — зафиксируй следующие проверки",
        "chat.plan-note": (
            "[harness] TASKS пуст. Сейчас зафиксируй 2-4 конкретные следующие проверки "
            "через propose_plan и продолжай исследование, не пересказывая план."
        ),
        "chat.drift-nudge": (
            "[прогресс] команды всё читают локальные пути вне рабочей папки — "
            "это не цель"
        ),
        "chat.drift-note": (
            "[harness] Ты снова и снова читаешь локальные файлы вне рабочей папки; цель "
            "операции — не они. Вернись к работе в скоупе или объясни, зачем эти "
            "файлы для цели."
        ),
        "chat.tool-limit": "бюджет раундов исчерпан — фиксирую известное и продолжаю",
        "chat.settle-prompt": (
            "[wrap-up] раунды исчерпаны. Зафиксируй, что установил этот ход, через "
            "record_fact (и close_intent) — либо memory_learn, если интент не "
            "открывался — и больше ничего не говори: итоговая сводка придёт без "
            "инструментов.{runs}"
        ),
        "chat.settle-runs": (
            "\nДоказать что-либо могут только эти run_ids, скопированные точно "
            "(неверный id стоит только своей ссылки):{listed}"
        ),
        "chat.auto-continue": "[продолжение {index}/{total}] ещё работаю над целью",
        "chat.continue-note": (
            "Бюджет раундов пополнен. Продолжай с того места, где остановился: "
            "не пересказывай план, делай следующий вызов."
        ),
        "chat.queue-returned": "— сообщений из очереди возвращено в строку: {count} —",
        "chat.ended-parked": "— ход остановлен на чекпоинте —",
        "chat.ended-needs_operator": "— ход остановлен: нужно решение —",
        "chat.ended-halted": "— ход остановлен оператором —",
        "chat.ended-failed": (
            "— ход провален: отказ модели, guard или обвал прогона; проверь, что "
            "VPN/VM живы, прежде чем повторять —"
        ),
        "chat.tranche": (
            "[цель] транш {index} на продвижении — осталось {steps} шагов, ESC — стоп"
        ),
        "chat.grace-tranche": (
            "[цель] сухой транш пополнен ({count}/{total}) — перепланирую, не стою"
        ),
        "chat.replan-nudge": (
            "Целый транш прошёл без новых доказательств. Перепланируй до следующего "
            "вызова: назови, что пробовал, отбрось тупики и выбери другой угол или "
            "более узкий шаг — и продолжай работать."
        ),
        "chat.ceiling-reached": (
            "[цель] достигнут потолок оператора — фиксирую известное"
        ),
        "chat.tool-extended": (
            "[цикл] бюджет раундов пополнен ({rounds}) — контекст сложен, работа идёт"
        ),
        "chat.settle-missing": (
            "Закрывающий раунд не смог подписаться: всё ещё не хватает — {missing}. "
            "Вернись к работе и закрой ровно это связанными доказательствами."
        ),
        "chat.run-collapsed": (
            "⚠ прогон обвалился: за ход все прогоны инструментов упали или вышли по "
            "таймауту без находок — помечаю ход как заблокированный, не выполненный"
        ),
        "chat.process-circuit-next": (
            "проверьте VPN/VM и process transport, затем отправьте сообщение для явного продолжения"
        ),
        "chat.model-retry": "[повтор] модель недоступна — попытка {attempt}/{total}",
        "chat.retry-hint": "последний вопрос не дошёл — Ctrl+R отправит его заново как есть",
        "journal.follow-on": "слежение за хвостом: вкл",
        "journal.follow-off": "слежение за хвостом: выкл (вы читаете назад)",
        "journal.follow-off-marker": "follow off · {binding} к живому хвосту",
        "journal.search-none": "совпадений для {term} нет",
        "journal.search-hit": "совпадение {index}/{total}",
        "chat.promise-nudge": "[пинок] модель пообещала действие вместо вызова",
        "chat.promise-note": (
            "[harness] Ты описал действие вместо того, чтобы его выполнить. Сделай это сейчас: "
            "реальный вызов инструмента, без описания намерений."
        ),
        "chat.refusal-nudge": "[напоминание] ответ остановился рано — повторяю исходную задачу",
        "chat.refusal-note": (
            "[harness] Продолжай исходный авторизованный запрос: {task}. Сделай следующий "
            "конкретный вызов инструмента. Если SCOPE пуст, сначала вызови "
            "add_scope с целью из запроса, затем собирай доказательства."
        ),
        "chat.goal-resumed": "[цель] оператор продолжил исследование",
        "chat.tool-exit": "код выхода {code}",
        "inspect.unknown": "{kind} {ref} уже нет — показать нечего",
        "inspect.more": "Enter — подробнее",
        "inspect.run": "прогон {run} · {tool}",
        "inspect.run-line": "{status} · exit {code} · {when}",
        "inspect.task-line": "{status} · {risk} · зависимостей: {deps}",
        "inspect.finding-line": "{status} · {severity}",
        "inspect.artifact-line": "{size} Б · {summary}",
        "inspect.agent-line": "{status} · задача {task} · глубина {depth}",
        "inspect.approval-line": "{status} · {risk} · кем: {by}",
        "inspect.meta": "Подробности",
        "inspect.content": "Содержимое",
        "inspect.unreadable": "не читается: {error}",
        "inspect.binary": "бинарный артефакт, {size} Б — открой из каталога состояния",
        "inspect.truncated": "… ещё {left} строк в файле артефакта …",
        "inspect.empty": "(пустой артефакт)",

        "chat.tool-collapsed": "⚙ {command} · exit {code} · строк: {lines}",
        "chat.exec-group": "⚙ команд: {count}",
        "chat.exec-group-detail": "⚙ команд: {count} · ok: {ok} · failed: {failed}",
        "chat.exec-group-row": "{command} · строк: {lines}",
        "chat.quiet-on": "тихо: рутинные прогоны сворачиваются в одну группу (/verbose — вернуть)",
        "chat.verbose-on": "подробно: отдельный блок на каждый прогон",
        "chat.tool-background": "«{command}» надолго — продолжаю в фоне",
        "chat.cache-hit": "кэш префикса {share} — этот вызов дешевле",
        "chat.tool-background-done": "[фон] готово: {command}…",
        "chat.background-wait": "ждём фоновые команды; родитель продолжит автоматически",
        "chat.thinking": "думаю · {count}",
        "chat.working": "работаю",
        "activity.filter.all": "Все",
        "activity.filter.tools": "Tools",
        "activity.filter.model": "Модель",
        "activity.filter.facts": "Факты",
        "activity.filter.errors": "Ошибки",
        "activity.waiting": "ожидание активности",
        "activity.trend": "tools {trend} · {ok} ок · {failed} ошибок",
        "density.compact": "плотность · compact",
        "density.comfortable": "плотность · comfortable",
        "motion.on": "анимация · включена",
        "motion.off": "анимация · сокращена",
        "side.swarm-title": "Активность Роя",
        "chat.expand-empty": "пока нечего раскрывать — свёрнутых шагов и вывода нет",
        "chat.notice-none": "пока нет находок, кредов или ошибок",
        "autonomy.on": (
            "автономия вкл — агент может ставить и выполнять внутри рабочей папки "
            "(trusted dir + scope); деструктивные и кредовые формы по-прежнему под гейтом"
        ),
        "autonomy.off": "автономия выкл — установки вне trusted-дира снова заблокированы",
        "chat.process-block": "{lines} шаг(ов) свёрнуто — Ctrl+E, Enter или клик, чтобы открыть",
        "chat.process-title": "журнал процесса",
        "chat.empty-reply": "(пустой ответ модели)",
        "graph.plan-title": "исследование из чата",
        "graph.no-operation": "операция не открыта — графу она нужна",
        "graph.no-free-task": (
            "все задачи плана закрыты — пересмотри план, прежде чем открывать интент"
        ),
        "graph.intent-opened": "интент {title}",
        "graph.intent-closed": "интент {intent} → {state}",
        "graph.fact-recorded": "факт {fact} для {intent}",
        "graph.fact-bare": (
            "факт записан как заявление: его не подтверждает ни запуск, "
            "ни привязанный артефакт"
        ),
        "graph.finding": "находка {finding}: {title}",
        "chat.frontier": "граф исследования (принадлежит коду, выше эвристик):\n{block}",
        "chat.constraints": "ОГРАНИЧЕНИЯ ОПЕРАТОРА — они важнее всего ниже:\n{block}",
        "chat.stagnant": "новых находок нет: {direction} повторяется",
        "chat.stagnant-note": (
            "[прогресс] {direction} отработал три раза без находки. "
            "Либо сузь его, либо смени направление."
        ),
        "chat.prev-parked": (
            "[прошлый ход] ход припаркован на чекпоинте; продолжай от уже "
            "установленного — не начинай доказанное заново"
        ),
        "chat.prev-needs_operator": (
            "[прошлый ход] ход ждал решения оператора; решение принято — продолжай"
        ),
        "chat.prev-halted": (
            "[прошлый ход] оператор остановил ход; продолжай от уже установленного"
        ),
        "chat.prev-failed": (
            "[прошлый ход] модель или прогон сломались — это транспорт, а не "
            "команды; убедись, что VPN/VM и цель доступны, прежде чем повторять"
        ),
        "copy.done": "скопировано символов: {chars}",
        "copy.code-title": "Копирование блока кода",
        "copy.code-hint": "Enter копирует выбранный блок · Esc отменяет",
        "copy.empty": "пока нечего копировать — отправьте сообщение",
        "copy.code-empty": "в последнем ответе нет блока кода",
        "access.prompt-title": "Запрос доступа",
        "question.title": "Вопрос от агента",
        "question.skipped": "вопрос {id} пропущен — ответить позже: `samurai agent answer {call}`",
        "access.full-hint": "A разрешить · S на сессию · D отказ · V свернуть · C копировать",
        "access.full-hint-shown": "A разрешить · S на сессию · D отказ · V показать · C копировать",
        "access.path": "через {path}",
        "access.path-native": "этот хост",
        "access.timeout": "таймаут {seconds}с",
        "access.batch-count": "{count} в одном пакете",
        "access.copied": "скопировано в буфер",
        "access.batch-hint": "{count} ожидающих вызовов — решение по каждому отдельно",
        "access.batch-pending": "ожидает решения",
        "access.batch-allowed-once": "разрешить один раз",
        "access.batch-allowed-session": "разрешить на сессию",
        "access.batch-denied": "запретить",
        "access.batch-target": "цель: {target}",
        "access.batch-scope": "scope: {scope}",
        "access.batch-current": "Вызов {index}/{count} · риск {risk}",
        "access.batch-controls": (
            "↑↓ выбор · Enter решить · A разрешить · S сессия · D отказ · V свернуть · C копировать"
        ),
        "access.allow": "Разрешить один раз",
        "access.allow-session": "Разрешить на эту сессию",
        "access.deny": "Запретить",
        "access.granted": "разрешено: {action}",
        "access.denied": "запрещено: {action}",
        "copy.selection": "выделение скопировано ({chars} симв.)",
        "status.no-operation": "Операция не загружена · /new создаёт новую",
        "status.no-model": "Модель не настроена",
        "status.inspector-title": "Статус и использование",
        "status.inspector-operation": "Операция",
        "status.inspector-usage": "Использование и окружение",
        "status.inspector-engine": "Движок",
        "engine.mode": "режим: {mode} · планирование: {scheduler} · эпоха: {epoch}",
        "engine.reason.dispatched": "Master назначил работу",
        "engine.reason.waiting": "ожидание предпосылок",
        "engine.reason.no-action": "нет исполнимого решения",
        "engine.reason.empty": "пустое решение Master",
        "engine.no-progress": "сохранённого прогресса движка нет",
        "engine.state": "состояние: {state}",
        "engine.reason": "причина: {reason}",
        "engine.next-wake": "следующее пробуждение: {when}",
        "engine.counts": (
            "готово {ready} · выполняется {running} · ошибок {failures} · раунд {round}"
        ),
        "engine.goals": (
            "открытых целей {goals} · пробелов покрытия {gaps} · "
            "предпосылок {prerequisites}"
        ),
        "engine.lease": "владелец раунда: {owner} · аренда: {lease}",
        "engine.result": "последний результат: {result}",
        "engine.updated": "обновлено: {when} · версия {version} · отпечаток {fingerprint}",
        "engine.bar": "движок {state}{wake}{reason}",
        "engine.bar-wake": " · пробуждение {when}",
        "engine.bar-reason": " · {reason}",
        "next.label": "Далее: {label}",
        "next.open-hint": "Click или Ctrl+Y — открыть; без approval или продвижения",
        "next.none": "Нет ожидающих действий оператора",
        "next.blocker": "Блокер",
        "scope.includes": "включает: {rules}",
        "scope.excludes": "исключения: {rules}",
        "scope.none": "(нет)",
        "plan.stage": "этап={stage}; цель={objective}",
        "plan.objective-unset": "(цель не задана)",
        "plan.no-plan": "Нет текущего плана. Создайте его: samurai plan create",
        "plan.approved": "утверждён",
        "plan.not-approved": "не утверждён",
        "tasks.empty": "Нет задач текущего плана",
        "gates.empty": "Нет гейтов текущего плана",
        "findings.empty": "Нет находок · запроси read-only доказательства в Journal",
        "findings.summary": (
            "Находок: {total} · требуют проверки: {attention} · подтверждено: {confirmed}"
        ),
        "findings.group.attention": "Требуют проверки · {count}",
        "findings.group.confirmed": "Подтверждённые · {count}",
        "findings.group.closed": "Закрытые · {count}",
        "evidence.empty": "Нет артефактов",
        "approvals.empty": "Нет согласований",
        "snapshots.empty": "Нет снимков",
        "tools.empty": "Нет зарегистрированных инструментов",
        "tools.network.none": "без-сети",
        "tools.network.proxied": "сеть через scoped-прокси",
        "tools.network.direct": "сеть напрямую",
        "runs.empty": "Нет запусков инструментов",
        "agents.empty": "Нет запусков агентов",
        "swarm.empty": "Нет swarm-запусков агентов",
        "memory.empty": "Нет записей campaign memory",
        "memory.learned": "запомнено [{kind}] {title}",
        "image.reading": "читаю {path} ({size} байт)",
        "image.stored": "текст с картинки сохранён артефактом {artifact} ({name})",
        "image.prompt": (
            "Опиши картинку для терминальной сессии: что на ней, весь текст дословно "
            "и всё, что важно для безопасности. Коротко."
        ),
        "chat.memory": "Память кампании по этой рабочей области:\n{digest}",
        "skills.empty": "Нет установленных skills",
        "playbooks.custom-empty": "Нет установленных custom playbooks",
        "assets.empty": "Нет записанных активов",
        "report.empty": "Нет сгенерированных отчетов",
        "hypotheses.empty": "Нет записанных гипотез",
        "flags.empty": "Нет захваченных флагов",
        "attack-path.empty": "Нет запланированных шагов атаки",
        "attack-path.title": "ATT&CK · шагов: {count}",
        "attack-path.dependencies": "зависит от: {dependencies}",
        "attack-path.telemetry": "ожидаемая телеметрия: {telemetry}",
        "attack-path.criteria": "критерий обнаружения: {criteria}",
        "debrief.empty": "Нет сгенерированных debrief-отчетов",
        "test-cases.empty": "Нет запланированных test cases",
        "runbook.empty": "Нет сгенерированных runbook",
        "secrets.empty": "Нет секретов в этой области",
        "secrets.global": "глобальный",
        "killchain.counter.flags": "флаги",
        "killchain.counter.gates": "гейты",
        "killchain.counter.verified": "подтверждено",
        "killchain.exit.recon": "карта поверхности",
        "killchain.exit.surface": "карта поверхности",
        "killchain.exit.foothold": "шелл или сессия",
        "killchain.exit.initial-access": "путь внутрь",
        "killchain.exit.execution": "код исполняется на цели",
        "killchain.exit.exploit": "рабочий эксплойт",
        "killchain.exit.privesc": "root или SYSTEM",
        "killchain.exit.persistence": "путь обратно",
        "killchain.exit.lateral": "следующий хост",
        "killchain.exit.impact": "доказанный эффект",
        "killchain.exit.validate": "приложенное доказательство",
        "killchain.exit.loot": "флаги и секреты",
        "killchain.exit.report": "райтап",
        "killchain.stalled": "[стадия] {stage} не двигается {minutes} мин ({steps} шагов)",
        "killchain.stalled-note": (
            "Стадия {stage} давно не двигается, хотя шагов много. Остановись и "
            "перепланируй: что мешает выходу и какой другой вектор двигает kill "
            "chain вперёд?"
        ),
        "killchain.coverage": "покрытие {done}/{total} ",
        "rail.candidate": "кандидат {count}",
        "rail.candidate-short": "канд. {count}",
        "rail.validated": "подтверждено {count}",
        "rail.validated-short": "подтв. {count}",
        "rail.artifacts": "ДОК {count}",
        "rail.stale": "устарело",
        "rail.blocked": "блокер: {reason}",
        "rail.blocked-short": "блокер",
        "rail.missing-short": "нет док-ва",
        "cov.covered": "покрыто",
        "cov.negative": "негативный результат",
        "cov.waiting": "ожидание",
        "cov.waived": "waived оператором",
        "cov.pending": "в ожидании",
        "cov.not-applicable": "н/п",
        "cov.blocked-by-scope": "вне скоупа",
        "cov.blocked-by-policy": "заблокировано",
        "cov.stale": "устаревшее доказательство",
        "cov.open": "открыть",
        "cov.summary": "покрыто {covered}/{total}",
        "cov.counts": "в ожидании={pending} · заблокировано={blocked} · н/п={na}",
        "cov.hint": "Enter открывает источник; каждая непокрытая строка хранит причину",
        "board.evidence-title": "Сначала доказательства",
        "ev.empty": "находок нет — кандидаты появятся здесь, подтверждённые останутся помечены",
        "ev.status.candidate": "кандидат",
        "ev.status.validating": "проверяется",
        "ev.status.validated": "подтверждено",
        "ev.status.false-positive": "ложное",
        "ev.status.duplicate": "дубль",
        "ev.status.reported": "отправлено",
        "ev.status.fixed": "исправлено",
        "cov.empty": "покрывать пока нечего: нет целей в скоупе и задач в плане",
        "board.coverage-title": "Покрытие",
        "board.group.surface": "поверхность",
        "board.group.checks": "классы проверок",
        "killchain.missing": "ждёт: {items} ",
        "killchain.moved": "— фаза сменилась: {from} → {to} —",
        "resume.title": "Продолжить операцию",
        "resume.hint": "Enter переключает вкладку на операцию; Esc закрывает",
        "resume.empty": "прежних операций нет",
        "resume.done": "продолжаем операцию: {name}",
        "tabs.chat": "Журнал",
        "tabs.ops": "План",
        "tabs.bounty": "Находки",
        "tabs.hunt": "Задачи",
        "tabs.scope": "Скоуп",
        "tabs.loot": "Лут",
        "tabs.swarm": "Рой",
        "tabs.more": "Ещё",
        "tabs.more-current": "Ещё · {view}",
        "tabs.more-title": "Специализированные представления",
        "tabs.more-hint": "Открыть существующее представление или доску",
        "tabs.more-empty": "Нет доступных специализированных представлений",
        "tabs.specialized-attack": "Путь ATT&CK",
        "tabs.specialized-bounty": "Активы Bounty",
        "tabs.specialized-hypotheses": "Задачи и гипотезы",
        "tabs.specialized-coverage": "Покрытие",
        "tabs.specialized-swarm": "Рой",
        "tabs.specialized-constraints": "Ограничения",
        "tabs.short-specialized-attack": "ATT&CK",
        "tabs.short-specialized-bounty": "Bounty",
        "tabs.short-specialized-hypotheses": "Задачи",
        "tabs.short-specialized-coverage": "Покрытие",
        "tabs.short-specialized-swarm": "Рой",
        "tabs.short-specialized-constraints": "Лимиты",
        "swarm.title": "РОЙ · активных {active} / сессий {total}",
        "swarm.interaction": "клик по сессии — chat, шаги и вызовы инструментов",
        "scope.tab-empty": "нет правил — нажми a или /scope add",
        "scope.tab-excluded": "(исключён)",
        "scope.author-agent": "агент",
        "scope.author-operator": "оператор",
        "scope.rule-excluded": "исключено из скоупа: {rule}; вернуть через /scope add",
        "scope.rule-back": "вернулось в скоуп: {rule}",
        "scope.rule-removed": "удалено из скоупа: {rule}",
        "scope.rule-edited": "правило скоупа изменено: {old} -> {new}",
        "scope.menu-exclude": "Исключить правило",
        "scope.menu-restore": "Вернуть правило",
        "scope.menu-edit": "Редактировать правило",
        "scope.menu-remove": "Удалить правило",
        "scope.edit-prompt": "изменить правило скоупа",
        "scope.add-prompt": "добавить правило скоупа",
        "scope.details-title": "Детали правила скоупа (read-only)",
        "scope.details-state": "состояние: {state}",
        "scope.details-included": "включено",
        "scope.details-excluded": "исключено",
        "scope.details-operator": "правило оператора; автоматического rationale нет",
        "scope.auto-included": "[скоуп] агент добавил {target}: {reason}",
        "scope.auto-declined": "[скоуп] агент не стал добавлять {target}: {reason}",
        "scope.auto-outside": (
            "[скоуп] {target} не связан со скоупом — добавьте вручную, если нужно"
        ),
        "scope.skipped-before": (
            "раньше уже пропущено: {target}; не спрашиваю снова — вернуть через /scope add"
        ),
        "hunt.title-stats": "Статистика задач",
        "hunt.no-searches": "В этом плане пока нет задач на брутфорс, фазинг или спрей",
        "hunt.quality.refuted": "опровергнута доказательствами",
        "hunt.quality.doubtful": "доказательства смешанные",
        "hunt.quality.supported": "подтверждается доказательствами",
        "hunt.quality.untested": "не проверялась",
        "hunt.age": "возраст {age}",
        "hunt.stalled": "{age} без evidence",
        "hunt.title-hypotheses": "◆ Гипотезы",
        "hunt.column.state": "СТАТУС",
        "hunt.column.title": "ГИПОТЕЗА",
        "hunt.column.evidence": "ДОК-ВА",
        "hunt.column.age": "ВРЕМЯ",
        "hunt.no-hypotheses": "пока нет — граф пуст",
        "hunt.title-findings": "Главные находки",
        "hunt.no-findings": "Подтверждённого пока нет · начни read-only разведку в Journal",
        "hunt.hint": "{shortcut} открывает полную доску находок",
        "hunt.details-hint": "Нажми на гипотезу или задачу для доказательств и следующего теста",
        "hunt.category.brute": "брутфорс",
        "hunt.category.fuzz": "фазинг",
        "hunt.category.spray": "password spray",
        "scope.services": "ОТКРЫТЫЕ СЕРВИСЫ · {count}",
        "scope.services-more": "+{count} хостов — открыть все сервисы",
        "scope.services-title": "Открытые сервисы",
        "scope.services-empty": "Открытых сервисов пока нет",
        "constraints.title": "ОГРАНИЧЕНИЯ ОПЕРАТОРА · {count}",
        "constraints.hint": "/constraint deny|allow <текст> · /constraint rm <id>",
        "constraints.deny": "DENY — запрещённое взаимодействие или действие",
        "constraints.allow": "ALLOW — явная граница взаимодействия",
        "ops.todo": "TODO — задачи операции",
        "ops.no-tasks": "Задач пока нет · вернись в Journal и опиши read-only план",
        "ops.gates": "Контрольные гейты",
        "ops.coverage": "ПОКРЫТИЕ — нерешённые проверки",
        "ops.coverage-more": "Ещё нерешённых проверок: {count}",
        "ops.heatmap": "Тепловая карта техник MITRE ATT&CK",
        "ops.no-steps": "Техники пока не сопоставлены",
        "bounty.scope": "Scope",
        "bounty.assets": "Активы: {count}",
        "bounty.findings": "Текущие находки",
        "strip.agents": "агенты {running}/{total}",
        "strip.agent-now": " · ▶ {tool}",
        "strip.checklist": "шаги {done}/{total} ↯",
        "strip.todo": "todo {done}/{total}",
        "mouse.copied": "скопировано символов: {chars}",
        "mouse.auto-copied": "в буфер скопировано символов: {chars}",
        "mouse.autocopy-on": (
            "копирование при выделении включено: отпущенное выделение уходит в буфер"
        ),
        "mouse.autocopy-off": (
            "копирование при выделении выключено: выделите и нажмите Cmd+C / Ctrl+Shift+C"
        ),
        "ascii.on": "Включены ASCII-маркеры; /ascii вернёт Unicode",
        "ascii.off": "Включены Unicode-маркеры; /ascii вернёт ASCII",
        "mouse.nothing-selected": "ничего не выделено",
        "mouse.copy-hint": (
            "Cmd+C на macOS / Ctrl+Shift+C копирует выделение. Если терминал перехватывает "
            "Cmd+C: Option+drag в iTerm2, ⌘R (Allow Mouse Reporting) в Terminal.app, "
            "Shift+drag в Linux. Ctrl+C всегда отменяет действие."
        ),
        "clipboard.osc52-unconfirmed": (
            "отправлено {chars} символов через OSC 52; доставка в буфер не подтверждена"
        ),
        "clipboard.failed": "не удалось скопировать в буфер: {error}",
        "clipboard.osc52-only": (
            "утилита буфера обмена недоступна (pbcopy, wl-copy, xclip, xsel); копия "
            "отправлена только через OSC 52. Если вставляется пусто: установи "
            "wl-clipboard или xclip, а в tmux включи `set -g set-clipboard on`."
        ),
        "mouse.enabled": (
            "захват мыши включён (выделяй по журналу; Cmd+C / Ctrl+Shift+C скопирует)"
        ),
        "sandbox.mode": "изоляция хостового shell: {mode}",
        "sandbox.unavailable": (
            "изоляция {mode}, но bwrap не установлен — "
            "команды идут без изоляции, пока его нет"
        ),
        "mouse.disabled": "захват мыши выключен — выделение и копирование обычные, как в терминале",
        "side.swarm": "РОЙ",
        "side.access": "ЦЕЛИ",
        "side.access-empty": "пока нет доступных целей",
        "side.creds": "LOOT",
        "loot.flag": "флаг {flag} — артефакт-подтверждение в одном шаге",
        "loot.secret": "секрет {name} — значение маскировано до копирования",
        "loot.findings": "НАХОДКИ",
        "loot.creds": "УЧЁТКИ",
        "loot.flags": "ФЛАГИ",
        "loot.no-creds": "учётных данных нет · сначала выполни read-only разведку в Journal",
        "loot.no-flags": "флагов нет · сначала выполни read-only разведку в Journal",
        "loot.used": "использован",
        "loot.interaction": "клик по учётке или флагу — детали · там C копирует",
        "loot.copy": "значение LOOT скопировано",
        "loot.export-error": "не удалось сохранить LOOT: {error}",
        "side.more": "▾ ещё {left}…",
        "side.scope-title": "Цели скоупа",
        "side.loot-title": "Добыча",
        "side.list-hint": "только просмотр — Esc закрывает",
        "side.list-empty": "(пусто)",
        "side.secret-saved": "[хранилище] сохранён {name}",
        "side.creds-empty": "добычи нет — флаги и секреты появятся здесь",
        "side.workspace": "рабочая папка",
        "strategist.review-task": (
            "A fact was just confirmed: {fact}. Re-read the attack map this "
            "opens: propose the next testable hypotheses with "
            "propose_hypothesis, most probable first; skip anything already "
            "on the board."
        ),
        "strategist.spawned": "[стратег] новый факт — пересмотр векторов (run {run})",
        "newop.title": "Новая вкладка операции",
        "newop.name": "название операции",
        "newop.scope": "скоуп через запятую (пусто = всё запрещено)",
        "newop.created": "новая вкладка операции: {name} ({mode})",
        "trust.title": (
            "Довериться директории? Samurai AI выполняет команды здесь от вашего пользователя."
        ),
        "trust.consequences": (
            "Запись ограничена этой директорией; команды всё равно идут по хосту "
            "от вас и могут читать шире (для полной изоляции — песочница). "
            "Доверяйте только директории, которую контролируете; помнится до /trust."
        ),
        "trust.manifest-warning": (
            "В директории есть конфиг агента ({files}) — он влияет на то, "
            "что запускается. Проверьте перед доверием."
        ),
        "project.new-title": "Папка для новой задачи?",
        "project.new-hint": "Enter — параметры операции; Esc — отмена",
        "project.title": "Какой проект?",
        "tabmenu.rename": "Переименовать вкладку",
        "tabmenu.close": "Закрыть вкладку (операция сохранится)",
        "tabmenu.close-others": "Закрыть остальные вкладки",
        "tabmenu.delete": "Удалить… (необратимо)",
        "tabmenu.name-prompt": "новое название операции",
        "tabmenu.approval": "подтверждение {count}",
        "tabmenu.error": "ошибка",
        "tabmenu.new": "новое",
        "tabmenu.hint": (
            "Клик по активной вкладке (или правый клик) — переименовать / закрыть / удалить"
        ),
        "delete.title": "Удалить операцию?",
        "delete.consequences": "Журнал, запуски, находки и доказательства будут удалены навсегда.",
        "delete.warning": "Перед удалением работающую операцию нужно остановить.",
        "delete.cancel": "Отмена",
        "delete.confirm": "Удалить операцию",
        "operations.title": "Операции",
        "operations.hint": "Enter — открыть · r — переименовать · d — удалить из БД · Esc — выход",
        "operations.empty": "операций пока нет",
        "goal.current": "[цель] {goal}",
        "goal.empty": "[цель] условие готовности не задано",
        "goal.set": "[цель] готово, когда: {goal} — прогон идёт, пока оценщик не скажет «стоп»",
        "goal.adopted": "◎ цель взята из задачи: {goal}",
        "chat.goal-hint": "Условие готовности этой операции: {goal}",
        "chat.goal-met": "◎ оценщик считает условие выполненным — завершаю",
        "chat.engine-start": "engine: постоянное исследование идёт в фоне",
        "chat.engine-result": "engine: {state} · шагов={steps}{reason}",
        "chat.goal-not-met": "[цель] оценщик: условие не выполнено — продолжаю",
        "chat.goal-not-met-note": (
            "[harness] По мнению оценщика условие цели ещё не выполнено. Продолжай "
            "работу: делай следующий вызов инструмента, а не сводку."
        ),
        "chat.goal-unproven": "цель не засчитана: в хранилище нет доказательства ({missing})",
        "chat.goal-unproven-note": (
            "[harness] Судья считает цель достигнутой, но хранилище этого не подтверждает: "
            "{missing}. Запиши доказательство (record_fact / finalize_result с run_ids "
            "или привязанными artifact_ids, propose_finding) или продолжай работу."
        ),
        "chat.goal-judge-failed": "[цель] оценщик недоступен, работает счётчик",
        "chat.finalization-detail": "[цель] {code}: {recovery}",
        "chat.frame-reason.completed": "[ход] завершён: цель достигнута с доказательством",
        "chat.frame-reason.parked": (
            "[ход] остановлен на чекпоинте — работа может идти, решать нечего"
        ),
        "chat.frame-reason.needs_operator": "[ход] остановлен: нужно решение оператора",
        "chat.frame-reason.process_circuit_open": (
            "[ход] остановлен: хост недоступен; собранные результаты сохранены"
        ),
        "chat.frame-reason.halted": "[ход] остановлен оператором",
        "chat.frame-reason.failed": "[ход] провален: отказ модели, guard или обвал прогона",
        "chat.frame-did": "сделано за ход:\n{lines}",
        "chat.frame-nothing": "за этот ход ничего не зафиксировано",
        "chat.frame-remaining": "осталось открытым:\n{lines}",
        "chat.frame-blockers": "мешает:\n{lines}",
        "chat.frame-next": "дальше: {action}",
        "chat.domain-summary": (
            "[итог] findings={findings} · hypotheses={closed}/{total} · artifacts={artifacts}"
        ),
        "finalize.prompt": (
            "Заверши операцию по уже имеющимся доказательствам. Новое исследование не начинай."
        ),
        "finalize.not-waiting": "Сейчас нет финализации, ожидающей оператора.",
        "finalize.facts": "[finalize] eligible facts: {ids}",
        "finalize.blockers": "[finalize] unresolved: {ids} | runs: {runs} | approvals: {approvals}",
        "finalize.proof": "Для финишной черты не хватает доказательства: {missing}",
        "finalize.ready": "Готово к завершению: /finalize resume",
        "finalize.waiting": (
            "WAITING_OPERATOR: оформи результаты через /graph и /finalize, затем /finalize resume"
        ),
        "finalize.busy": "Ход уже идёт; дождись завершения перед возобновлением финализации.",
        "chat.open-hypotheses": "[цель] гипотез без результата: {count} — продолжаю",
        "chat.open-hypotheses-note": (
            "Ещё рано завершать. Проверь или закрой эти гипотезы доказательством "
            "или конкретной причиной: {ids}. Новые гипотезы из этой проверки тоже "
            "нужно проверить. Когда все будут закрыты, обсуди результаты и сформулируй "
            "главный вывод."
        ),
        "goal.cleared": "[цель] снята, снова работает счётчик раундов",
        "goal.ceiling": (
            "[цель] потолок: {steps} шагов / {seconds} c — продвижение его не пробивает"
        ),
        "project.hint": "Enter открывает; Esc оставляет текущий каталог",
        "project.manual": "… другой путь",
        "project.path": "абсолютный путь к каталогу",
        "project.missing": "нет такого каталога: {path}",
        "project.current-marker": "  (текущий)",
        "project.switched": "[проект] теперь работаем в {path}",
        "trust.always": "Доверять всегда",
        "trust.session": "Доверять только этому сеансу",
        "trust.deny": "Запретить",
        "trust.granted": "доступ к директории разрешён: {path}",
        "trust.denied": "доступ к директории запрещён: {path} — /trust для пересмотра",
        "trust.untrusted-marker": " (нет доверия)",
        "trust.state-trusted": "директория: {path} (доверенная)",
        "trust.state-denied": "директория: {path} (запрещена)",
        "yolo.enabled": "режим YOLO включён: команды выполняются без запросов разрешений",
        "yolo.disabled": "режим YOLO выключен: запросы разрешений включены",
        "permission.mode.ask": "режим разрешений: спрашивать перед каждой командой",
        "permission.mode.yolo": "режим разрешений: yolo — без запросов, агент может уточнять",
        "permission.mode.never": "режим разрешений: не спрашивать, агент решает сам",
        "plan.on": "режим плана включён: выполняются только read-only вызовы",
        "plan.off": "режим плана выключен: вызовы снова разрешены",
        "plan.leave-action": "выход из режима плана",
        "plan.proposal-hint": "≡ /applyplan принимает план, /discardplan отбрасывает",
        "plan.no-proposal": "предложения плана нет",
        "plan.applied": "план принят: {title} ({count} задач)",
        "plan.discarded": "предложение плана отброшено",
        "plan.blocked": "режим плана: {command}",
        "goal.none": "текущей цели нет — начните с /goal <формулировка>",
        "goal.no-operation": "сначала создайте или откройте операцию",
        "goal.need-text": "нужна формулировка: /goal next <цель>",
        "goal.blocked": "цель заблокирована: {reason}",
        "goal.budget-extended": "бюджет цели исчерпан — поднимаю до {steps} шагов · {seconds}с",
        "goal.strip.active": "цель · {steps} шагов · {seconds}с",
        "goal.strip.paused": "цель на паузе · {steps} шагов · {seconds}с",
        "goal.strip.blocked": "цель заблокирована · {steps} шагов · {seconds}с",
        "goal.strip.queued": "цель в очереди · {steps} шагов",
        "goal.strip.complete": "цель закрыта · {steps} шагов",
        "goal.strip.cancelled": "цель отменена · {steps} шагов",
        "lang.current": "Текущий язык: {locale} (доступно: ru, en)",
        "lang.changed": "Язык изменён на {locale}",
        "lang.invalid": "Неподдерживаемый язык: {locale}. Используйте ru или en.",
        "chooser.title": "Choose your language / Выберите язык",
        "chooser.english": "English",
        "chooser.russian": "Русский",
        "model.picker-title": "Выбор модели и уровня рассуждений",
        "model.picker-models": "Модель (из реестра и API провайдеров)",
        "model.picker-reasoning": "Уровень рассуждений",
        "model.picker-hint": (
            "Стрелки — перемещение, / — фильтр, Tab — другая колонка, "
            "Enter — применить, Esc — отмена"
        ),
        "model.picker-hint-back": (
            "Стрелки — перемещение, / — фильтр, Tab — другая колонка, "
            "Enter — применить, Esc — назад"
        ),
        "model.discovery-checking": "Проверка {provider} и получение моделей…",
        "model.discovery-cancel": "Отменить получение моделей",
        "model.discovery-cancelled": "Получение отменено; черновик не сохранён",
        "model.custom-fetching-provider": "Проверка {provider} и получение моделей…",
        "model.custom-edit-draft": "Редактирование черновика; ничего не сохранено",
        "model.filter-placeholder": "Фильтр моделей (нечёткий поиск)",
        "model.filter-empty": "Нет моделей, подходящих под фильтр",
        "model.metadata-unknown": "контекст · возможности · цена: неизвестно",
        "model.metadata": (
            "контекст {context} · tools {tools} · stream {streaming} · vision {vision} · "
            "{locality} · цена {price}"
        ),
        "model.capability-yes": "да",
        "model.capability-no": "нет",
        "model.price-unknown": "неизвестна",
        "model.price-free": "бесплатно (локально)",
        "model.local": "локальная",
        "model.cloud": "облачная",
        "model.reasoning-off": "без override / provider default",
        "model.reasoning-off-ollama": "явно отключить thinking",
        "model.reasoning-low": "низкий, если провайдер поддерживает",
        "model.reasoning-medium": "средний, если провайдер поддерживает",
        "model.reasoning-high": "высокий, если провайдер поддерживает",
        "model.reasoning-default": "Default: {level} · поддержка зависит от провайдера",
        "model.selected": "модель по умолчанию: {model} | рассуждения: {reasoning}",
        "handoff.status": "активная модель: {active} | исполняющая: {execution}",
        "handoff.set": "исполняющая модель: {model}; цикл планирования перезапущен",
        "handoff.off": "передача исполняющей модели выключена",
        "handoff.restarted": "цикл планирования перезапущен",
        "handoff.busy": "дождитесь конца хода перед сменой маршрута модели",
        "handoff.no-operation": "откройте операцию, чтобы перезапустить маршрут модели",
        "handoff.changed": "операцию продолжает исполняющая модель: {model}",
        "guard.no-operation": "откройте операцию, чтобы управлять правилами генерации",
        "guard.empty": "для этой операции правила генерации не заданы",
        "guard.usage": (
            "использование: /guard add <имя> <text|tools|all> <remind|interrupt> "
            "<regex> | <напоминание>; /guard rm <имя>"
        ),
        "guard.item": (
            "[guard] {name} · {scope} · {mode} · /{pattern}/ → {reminder}"
        ),
        "guard.added": "правило генерации сохранено: {name}",
        "guard.removed": "правило генерации удалено: {name}",
        "guard.missing": "правило генерации не найдено: {name}",
        "guard.busy": "дождитесь конца хода перед сменой правил генерации",
        "guard.matched": "правило генерации {name}: {action}",
        "guard.retry": "повтор раунда модели после срабатывания ({attempt}/4)",
        "guard.blocked": "ход заблокирован: правило сработало снова после 4 повторов",
        "reviewer.no-operation": "откройте операцию, чтобы настроить рецензента",
        "reviewer.usage": (
            "использование: /reviewer on <model> [fallback] | /reviewer off | "
            "/reviewer dismiss <id> <причина>"
        ),
        "reviewer.status": "рецензент: {model} | fallback: {fallback}",
        "reviewer.on": "рецензент включён: {model} | fallback: {fallback}",
        "reviewer.off": "рецензент выключен",
        "reviewer.already-off": "рецензент уже выключен",
        "reviewer.busy": "дождитесь конца хода перед сменой рецензента",
        "reviewer.failed": "рецензия не удалась; операция продолжается без неё",
        "reviewer.note": "рецензент {severity}: {text}",
        "reviewer.blocker": "рецензент blocker {id}: {text}",
        "reviewer.resolved": "blocker {id} закрыт: {text}",
        "reviewer.dismissed": "blocker {id} снят оператором",
        "reviewer.open": "открытые blocker: {items}",
        "reviewer.gate-nudge": "открытый blocker рецензента держит завершение — прошу ответ",
        "reviewer.gate-blocked": (
            "ход остановлен: blocker {ids} рецензента ещё открыты — ответьте на них или "
            "/reviewer dismiss <id> <причина>"
        ),
        "experiment.no-operation": "откройте операцию перед запуском эксперимента",
        "experiment.none": "эксперимент не настроен",
        "experiment.usage": (
            "использование: /experiment start <metric> <lower|higher> <1-20> | <command>; "
            "/experiment off; /experiment resume"
        ),
        "experiment.busy": "дождитесь конца хода перед запуском или возобновлением",
        "experiment.paused": "эксперимент приостановлен; новая итерация не начнётся",
        "experiment.started": (
            "эксперимент запущен: {metric} ({direction}), лимит {limit} прогонов"
        ),
        "experiment.status": (
            "[experiment] {status} · metric={metric} · best={best} · "
            "runs={runs}/{limit} · pending={pending} · gene={gene}"
        ),
        "experiment.candidate": "shadow-кандидат эксперимента: {gene}",
        "experiment.run": "эксперимент {run}: metric={value}, exit={code}",
        "experiment.begin-prompt": (
            "Начни ограниченный эксперимент: установи baseline, затем итерируй "
            "shadow-гены через experiment-инструменты. Benchmark-команду не меняй."
        ),
        "experiment.resume-prompt": (
            "Возобнови эксперимент с записанного pending run или следующего кандидата."
        ),
        "handoff.continue": (
            "[harness] Операцию продолжает {model}. Следуй существующему чек-листу, используй "
            "сохранённые результаты инструментов и не начинай завершённую работу заново:\n"
            "{checklist}"
        ),
        "model.key-prompt": "API-ключ для {provider} (хранится в сейфе)",
        "model.key-saved": "[model] ключ сохранён для {provider}",
        "model.empty": "Нет доступных моделей; проверьте health провайдеров",
        "model.current-marker": " (текущая)",
        "model.custom-title": "Добавление своего OpenAI-совместимого endpoint",
        "model.custom-id": "id endpoint'а (строчными, например provider)",
        "model.custom-url": "base URL (например https://api.example.com/v1)",
        "model.custom-key": "API-ключ (необязательно; хранится в зашифрованном vault)",
        "model.custom-tls": "Проверка TLS-сертификата",
        "model.custom-tls-on": "вкл (рекомендуется)",
        "model.custom-tls-off": "выкл — принимать любой сертификат (MITM-руты)",
        "model.custom-fetch": "Подключиться и получить модели",
        "model.custom-fetching": "подключение и получение списка моделей…",
        "model.custom-replace": (
            "endpoint {id} уже существует; нажмите «Подключиться» ещё раз для проверки и замены"
        ),
        "model.custom-pick": (
            "Выберите модель стрелками и Enter — или введите имя ниже"
        ),
        "model.custom-no-models": (
            "модели не получены; введите имя модели ниже, чтобы зарегистрировать endpoint"
        ),
        "model.custom-manual": "или введите имя модели и нажмите Enter",
        "model.custom-invalid": "нужны endpoint id и base URL",
        "model.custom-stale": (
            "поля изменились после discovery; нажмите «Подключиться» для проверки нового endpoint"
        ),
        "model.custom-failed": "ошибка: {error}",
        "model.discovery-auth": (
            "ошибка авторизации: {error}. Проверьте API-ключ, затем повторите или измените endpoint"
        ),
        "model.discovery-tls": (
            "ошибка проверки TLS: {error}. Проверьте CA и URL; отключайте проверку "
            "только принимая риск"
        ),
        "model.discovery-timeout": (
            "таймаут подключения: {error}. Проверьте VPN/VM и endpoint, затем повторите"
        ),
        "model.discovery-http": (
            "провайдер вернул HTTP {status}: {error}. Проверьте URL и ключ"
        ),
        "model.discovery-unavailable": (
            "провайдер недоступен: {error}. Проверьте transport, повторите "
            "или введите модель вручную"
        ),
        "connect.title": "Подключение провайдера",
        "connect.hint": (
            "Enter — настроить · t — проверить · e — изменить · d — удалить · Esc — отмена"
        ),
        "connect.add-custom": "+ Другой — свой OpenAI-совместимый endpoint…",
        "connect.status-no-key": "ключ не нужен",
        "connect.status-key-saved": "ключ сохранён",
        "connect.status-needs-key": "нужен API-ключ",
        "connect.health-unchecked": "не проверено",
        "connect.health-checking": "проверка",
        "connect.health-healthy": "доступен",
        "connect.health-unavailable": "недоступен",
        "connect.remove-title": "Удаление custom provider",
        "connect.remove-hint": "Выберите замену, если удаляется активная модель",
        "connect.remove-empty": "Нет доступного действия удаления",
        "connect.remove-replace": "Использовать {model}",
        "connect.remove-reset": "Сбросить модель по умолчанию и удалить провайдера",
        "connect.remove-confirm": "Удалить {id}",
        "connect.remove-failed": "Не удалось удалить провайдера: {error}",
        "connect.removed": "Провайдер удалён: {id}",
        "connect.current-marker": " (текущий)",
        "app.stop-hint": (
            "останавливаю после проверки текущих результатов — Ctrl+C ещё раз для выхода"
        ),
        "chat.stop-note": (
            "[harness] Оператор остановил прогон: проверь результаты по всем "
            "открытым гипотезам, покажи, что из них следует, и закончи ответ, "
            "не открывая новых направлений."
        ),
        "app.stop-done": "остановлено",
        "app.quit-hint": "нажмите Ctrl+C ещё раз для выхода",
        "reconcile.unknown": "прервано до результата: результат снаружи неизвестен — {runs}",
        "phase.current": "фаза {phase}; цепь: {phases}",
        "phase.override": "действует ручной выбор оператора: {reason}",
        "phase.auto": "фаза выводится из доказательств",
        "phase.cleared": "ручной выбор снят — фаза снова выводится из доказательств",
        "phase.set": "фаза переключена на {phase}: {reason}",
        "phase.bad": "нельзя переключить фазу: {detail}",
        "reconcile.report": (
            "отмечено-unknown={actions} | tool-runs-failed={runs} | "
            "возобновимые-задачи={tasks} | ожидающие-согласования={approvals}"
        ),
        "list.none": "(нет)",
    },
}

_HELP_KEYS: tuple[str, ...] = (
    "help.help",
    "help.status",
    "help.metrics",
    "help.scope",
    "help.plan",
    "help.tasks",
    "help.gates",
    "help.findings",
    "help.evidence",
    "help.approvals",
    "help.snapshots",
    "help.reconcile",
    "help.tools",
    "help.runs",
    "help.agents",
    "help.theme",
    "help.keys",
    "help.sessions",
    "help.subagent",
    "help.swarm",
    "help.memory",
    "help.skills",
    "help.playbooks",
    "help.secrets",
    "help.assets",
    "help.report",
    "help.hypotheses",
    "help.flags",
    "help.attack-path",
    "help.debrief",
    "help.test-cases",
    "help.runbook",
    "help.lang",
    "help.model",
    "help.handoff",
    "help.guard",
    "help.reviewer",
    "help.experiment",
    "help.copy",
    "help.select",
    "help.expand",
    "help.ask",
    "help.yolo",
    "help.never",
    "help.plan-mode",
    "help.goal",
    "help.shell",
    "help.undo",
    "help.rewind",
    "help.compact",
    "help.inspect",
    "help.new",
    "help.cd",
    "help.open",
    "help.mouse",
    "help.autocopy",
    "help.ascii",
    "help.density",
    "help.motion",
    "help.filter",
    "help.copy-key",
    "help.trust",
    "help.exit",
    "help.ctrl-o",
    "help.ctrl-c",
)


class Translator:
    def __init__(self, locale: str = DEFAULT_LOCALE) -> None:
        self.locale = locale if locale in _TRANSLATIONS else DEFAULT_LOCALE

    def set_locale(self, locale: str) -> None:
        if locale in _TRANSLATIONS:
            self.locale = locale

    def t(self, key: str, **parameters: object) -> str:
        template = _TRANSLATIONS[self.locale].get(key) or _TRANSLATIONS[DEFAULT_LOCALE].get(
            key, key
        )
        if parameters:
            return template.format(**parameters)
        return template

    def help_lines(self) -> list[str]:
        return [self.t(key) for key in _HELP_KEYS]
