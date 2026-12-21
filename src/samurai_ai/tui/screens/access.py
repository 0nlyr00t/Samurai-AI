"""Allow/deny prompt for a governed action (a remote model call, a shell command).

The command is shown in full, syntax-highlighted and in a scrollable pane from
the start: deciding on an ellipsis is how a wrong command gets approved, and the
dangerous shapes (sudo, rm -rf, a redirect that leaves cwd) are coloured so the
eye lands on them first. Everything the harness knows about the consequences —
risk class, working directory, execution path, timeout, destructive/sensitive
marks — sits above it, so the operator reads the facts before the body.

The decision is a string, not a bool: ``""`` denies, ``"once"`` allows this call,
``"session"`` allows the tool for the rest of the session. ``""`` is falsy and
the others truthy, so a caller that only asks ``if allowed`` keeps working.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from samurai_ai.i18n import Translator
from samurai_ai.tui.clipboard import ClipboardApp, ClipboardResult

#: decision strings the screen dismisses with
DENY = ""
ONCE = "once"
SESSION = "session"

#: shapes coloured red in the body — the same families the risk classifier flags
_DANGER = re.compile(
    r"\b(?:sudo|rm|dd|mkfs|mke2fs|wipefs|shred|truncate|shutdown|reboot|halt|"
    r"poweroff|kill|drop)\b",
    re.IGNORECASE,
)
#: a redirect or a pipe — where output goes, worth seeing at a glance
_REDIRECT = re.compile(r">>?|\|")
#: one shell token: a run of non-space, or an operator
_TOKEN = re.compile(r"[^\s]+")


@dataclass(frozen=True)
class BatchItem:
    """One command in a batch approval prompt."""

    command: str
    risk: str = ""
    target: str = ""
    scope: str = ""
    tool_id: str = ""


@dataclass(frozen=True)
class ApprovalMeta:
    """What the harness knows about one governed action, for the prompt."""

    tool_id: str = ""
    #: catalogue version of the tool, when the tool comes from a recipe
    tool_version: int = 0
    cwd: str = ""
    #: native host or the pinned container
    execution_path: str = ""
    timeout_s: float = 0.0
    destructive: tuple[str, ...] = ()
    sensitive: tuple[str, ...] = ()
    #: other calls riding along in the same batch
    batch: tuple[str, ...] = field(default=())

    @property
    def badges(self) -> str:
        return ", ".join((*self.destructive, *self.sensitive))


class AccessPromptScreen(ModalScreen[str | tuple[str, ...]]):
    """Allow/deny prompt for a governed action (e.g. a remote model call)."""

    HINT_KEYS = (
        ("a", "access.allow"),
        ("d", "access.deny"),
        ("v", "hint.reveal"),
        ("escape", "hint.close"),
    )

    CSS = """
    AccessPromptScreen {
        align: center middle;
    }
    #access-dialog {
        width: 92%;
        max-width: 110;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        border: solid $warning;
        background: $panel;
    }
    #access-title {
        text-style: bold;
        color: $warning;
        padding-bottom: 1;
    }
    #access-action {
        color: $text;
        padding-bottom: 1;
    }
    #access-meta {
        color: $text-dim;
        padding-bottom: 1;
    }
    #access-badges {
        color: $warning;
        text-style: bold;
        padding-bottom: 1;
    }
    #access-options {
        height: auto;
        background: $panel;
    }
    #access-full {
        height: auto;
        max-height: 16;
        border: solid $border;
        background: $surface;
        padding: 0 1;
    }
    #access-full-text {
        width: auto;
    }
    #access-batch-list {
        height: auto;
        max-height: 16;
        border: solid $border;
        background: $surface;
        padding: 0 1;
        margin-bottom: 1;
    }
    #access-batch-item-0, #access-batch-item-1, #access-batch-item-2,
    #access-batch-item-3, #access-batch-item-4, #access-batch-item-5 {
        padding-bottom: 1;
    }
    #access-hint {
        color: $text-dim;
        padding-top: 1;
    }
    """

    BINDINGS = [
        ("a", "allow_once", "allow"),
        ("s", "allow_session", "allow for session"),
        ("d", "deny", "deny"),
        ("v", "toggle_full", "hide/show"),
        ("c", "copy_command", "copy"),
    ]

    def __init__(
        self,
        translator: Translator,
        action: str,
        risk: str,
        *,
        meta: ApprovalMeta | None = None,
        batch_items: Sequence[tuple[str, str] | BatchItem] | None = None,
    ) -> None:
        super().__init__()
        self.translator = translator
        self.action = action
        self.risk = risk
        self.meta = meta or ApprovalMeta()
        self.batch_items = [
            item if isinstance(item, BatchItem) else BatchItem(item[0], item[1])
            for item in (batch_items or [])
        ]
        self._decisions: list[str | None] = [None] * len(self.batch_items)
        self._batch_index = 0

    def compose(self) -> ComposeResult:
        meta = self.meta
        with Vertical(id="access-dialog"):
            yield Static(self.translator.t("access.prompt-title"), id="access-title")
            if self.batch_items:
                yield Static(
                    self.translator.t("access.batch-hint", count=len(self.batch_items)),
                    id="access-batch",
                )
                yield Static("", id="access-action")
                with VerticalScroll(id="access-batch-list"):
                    for index in range(len(self.batch_items)):
                        yield Static("", id=f"access-batch-item-{index}")
                yield Static("", id="access-meta")
                yield OptionList(
                    Option(self.translator.t("access.deny"), id="a-deny"),
                    Option(self.translator.t("access.allow"), id="a-once"),
                    Option(self.translator.t("access.allow-session"), id="a-session"),
                    id="access-options",
                )
                yield Static(
                    self.translator.t("access.batch-controls"), id="access-hint"
                )
                return
            yield Static(self._subject_line(), id="access-action")
            badges = meta.badges
            if badges:
                yield Static(f"⚠ {badges}", id="access-badges")
            facts = self._facts()
            if facts:
                yield Static(facts, id="access-meta")
            yield OptionList(
                Option(self.translator.t("access.deny"), id="a-deny"),
                Option(self.translator.t("access.allow"), id="a-once"),
                Option(self.translator.t("access.allow-session"), id="a-session"),
                id="access-options",
            )
            with VerticalScroll(id="access-full"):
                yield Static(self._command_body(), id="access-full-text")
            yield Static(self.translator.t("access.full-hint"), id="access-hint")

    def _subject_line(self) -> str:
        """The whole line folded to one row: the body below is the full text."""
        flat = " ⏎ ".join(line for line in self.action.splitlines() if line.strip())
        return flat if len(flat) < 120 else f"{flat[:117]}…"

    def _facts(self) -> str:
        """One line of consequences; unknown values are simply left out."""
        meta = self.meta
        parts = [f"{meta.tool_id}" if meta.tool_id else "", f"risk={self.risk}"]
        if meta.tool_version:
            parts.append(f"v{meta.tool_version}")
        if meta.cwd:
            parts.append(f"cwd={meta.cwd}")
        if meta.execution_path:
            parts.append(self.translator.t("access.path", path=meta.execution_path))
        if meta.timeout_s:
            parts.append(self.translator.t("access.timeout", seconds=int(meta.timeout_s)))
        if self.batch_items:
            parts.append(self.translator.t("access.batch-count", count=len(self.batch_items)))
        return " · ".join(parts)

    def _command_body(self) -> Text:
        """The command as it will run, highlighted, numbered when multiline.

        The raw text is still what ``copy`` yields; only the on-screen body is
        coloured, so nothing a highlighter does can change what actually runs.
        """
        lines = self.action.splitlines() or [""]
        multiline = len(lines) > 1
        width = len(str(len(lines)))
        body = Text(no_wrap=False)
        for index, line in enumerate(lines, 1):
            if index > 1:
                body.append("\n")
            if multiline:
                body.append(f"{index:>{width}} │ ", style="dim")
            self._highlight_line(body, line)
        return body

    @staticmethod
    def _highlight_line(body: Text, line: str) -> None:
        """Append one command line, colouring the parts that carry risk."""
        pos = 0
        first = True
        for match in _TOKEN.finditer(line):
            if match.start() > pos:
                body.append(line[pos : match.start()])
            token = match.group(0)
            if _DANGER.search(token):
                style = "bold red"
            elif _REDIRECT.fullmatch(token):
                style = "yellow"
            elif token.startswith("-"):
                style = "bright_black"
            elif first:
                style = "bold cyan"  # the executable that opens the segment
            else:
                style = ""
            body.append(token, style=style)
            first = token in {"|", "&&", "||", ";", "&"}
            pos = match.end()
        if pos < len(line):
            body.append(line[pos:])

    def _decision_for(self, option_id: str | None) -> str:
        return {"a-once": ONCE, "a-session": SESSION}.get(option_id or "", DENY)

    def _decision_label(self, decision: str | None) -> str:
        if decision is None:
            return self.translator.t("access.batch-pending")
        return {
            ONCE: self.translator.t("access.batch-allowed-once"),
            SESSION: self.translator.t("access.batch-allowed-session"),
            DENY: self.translator.t("access.batch-denied"),
        }[decision]

    def _batch_row(self, index: int) -> Text:
        item = self.batch_items[index]
        current = index == self._batch_index and self._decisions[index] is None
        marker = "▶" if current else " "
        row = Text(no_wrap=False)
        row.append(f"{marker} [{index + 1}/{len(self.batch_items)}] ", style="bold")
        row.append(self._decision_label(self._decisions[index]))
        row.append(f" · risk={item.risk or self.risk}")
        if item.tool_id:
            row.append(f" · {item.tool_id}")
        if item.target:
            row.append("\n" + self.translator.t("access.batch-target", target=item.target))
        if item.scope:
            row.append("\n" + self.translator.t("access.batch-scope", scope=item.scope))
        row.append("\n")
        self._highlight_line(row, item.command)
        return row

    def _render_batch(self) -> None:
        if not self.batch_items:
            return
        for index in range(len(self.batch_items)):
            widget = self.query_one(f"#access-batch-item-{index}", Static)
            widget.update(self._batch_row(index))
        item = self.batch_items[self._batch_index]
        current = self.query_one("#access-action", Static)
        current.update(
            self.translator.t(
                "access.batch-current",
                index=self._batch_index + 1,
                count=len(self.batch_items),
                risk=item.risk or self.risk,
            )
            + "\n"
            + item.command
        )
        facts = [f"risk={item.risk or self.risk}"]
        if item.target:
            facts.append(self.translator.t("access.batch-target", target=item.target))
        if item.scope:
            facts.append(self.translator.t("access.batch-scope", scope=item.scope))
        self.query_one("#access-meta", Static).update(" · ".join(facts))
        widget_id = f"#access-batch-item-{self._batch_index}"
        try:
            self.query_one("#access-batch-list", VerticalScroll).scroll_to_widget(
                self.query_one(widget_id, Static), animate=False
            )
        except Exception:  # noqa: BLE001 - scrolling is presentation only
            pass

    def _apply_decision(self, decision: str) -> None:
        if not self.batch_items:
            self.dismiss(decision)
            return
        self._decisions[self._batch_index] = decision
        pending = next(
            (index for index, value in enumerate(self._decisions) if value is None),
            None,
        )
        if pending is None:
            self.dismiss(tuple(value or DENY for value in self._decisions))
            return
        self._batch_index = pending
        self._render_batch()
        options = self.query_one("#access-options", OptionList)
        options.highlighted = 0
        options.focus()

    def on_mount(self) -> None:
        options = self.query_one("#access-options", OptionList)
        options.highlighted = 0
        options.focus()
        self._render_batch()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._apply_decision(
            self._decision_for(event.option.id if event.option else None)
        )

    def _full_widget_id(self) -> str:
        return "#access-batch-list" if self.batch_items else "#access-full"

    def reveal(self, shown: bool) -> None:
        """Collapse or restore the body; the facts stay either way."""
        self.query_one(self._full_widget_id(), VerticalScroll).display = shown
        if not self.batch_items:
            self.query_one("#access-hint", Static).update(
                self.translator.t(
                    "access.full-hint-shown" if shown else "access.full-hint"
                )
            )

    def action_toggle_full(self) -> None:
        self.reveal(not self.query_one(self._full_widget_id(), VerticalScroll).display)

    def _current_command(self) -> str:
        if self.batch_items:
            return self.batch_items[self._batch_index].command
        return self.action

    def action_copy_command(self) -> None:
        app = cast("ClipboardApp", self.app)
        command = self._current_command()
        app.copy_to_clipboard(command)
        result = app._clipboard_result or ClipboardResult("headless", confirmed=False)
        status = app.clipboard_status_text(result, len(command))
        self.query_one("#access-hint", Static).update(status)

    def action_allow_once(self) -> None:
        self._apply_decision(ONCE)

    def action_allow_session(self) -> None:
        self._apply_decision(SESSION)

    def action_deny(self) -> None:
        self._apply_decision(DENY)

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key == "escape":
            if self.batch_items:
                self.dismiss(
                    tuple(
                        value if value is not None else DENY for value in self._decisions
                    )
                )
            else:
                self.dismiss(DENY)
        elif event.key == "enter":
            # Enter is handled here, not by OptionList: its highlight is not set
            # yet on the first frame, which made the very first Enter a no-op.
            options = self.query_one("#access-options", OptionList)
            ids = ["a-deny", "a-once", "a-session"]
            index = options.highlighted if options.highlighted is not None else 0
            self._apply_decision(self._decision_for(ids[index] if index < len(ids) else None))
