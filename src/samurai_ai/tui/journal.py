"""Block-based journal: the chat transcript as a scroll of widgets.

RichLog carried the first waves as flat text. Drill-down needs real widgets:
tool runs as collapsible blocks with a status icon, entity links that answer
clicks, and copy-any-time selection. Modern Textual selects text across
widgets on its own, so the block journal needs no selection overlay — a plain
``Static`` is selectable out of the box.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from rich.markdown import Markdown as RichMarkdown
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.geometry import Offset
from textual.selection import Selection
from textual.widgets import Markdown, Static

from samurai_ai.tui.clipboard import ClipboardApp

if TYPE_CHECKING:
    from textual.app import ComposeResult

#: body lines kept for display; the middle is cut, the raw run keeps the rest
_TOOL_BODY_LIMIT = 240
#: one page inside an expanded tool block
_TOOL_PAGE_LINES = 60
#: bounded suspended journal operations before an explicit resync
_MAX_SUSPENDED_OPS = 256


def elide_middle(text: str, width: int) -> str:
    """Keep both the command's flags and its target inside one terminal line."""
    if width <= 0:
        return ""
    if Text(text).cell_len <= width:
        return text
    if width == 1:
        return "…"
    head_width = (width - 1) // 2
    tail_width = width - 1 - head_width
    head = Text(text)
    head.truncate(head_width, overflow="crop")
    tail = ""
    for char in reversed(text):
        candidate = char + tail
        if Text(candidate).cell_len > tail_width:
            break
        tail = candidate
    return head.plain + "…" + tail


def _journal_owner(widget: Any) -> BlockJournal | None:
    """The journal that owns a block, whether or not it is mounted yet."""
    current = widget
    for _ in range(8):
        owner = getattr(current, "_journal_owner", None)
        if owner is not None:
            return cast("BlockJournal", owner)
        current = getattr(current, "parent", None)
        if current is None:
            return None
    return None


def _record_block(widget: Any, kind: str, *, tool_update: bool = False) -> None:
    journal = _journal_owner(widget)
    if journal is None:
        return
    journal._record_journal(kind)
    if tool_update and journal.perf is not None:
        journal.perf.inc("tool.update")


def format_duration(seconds: float | None) -> str:
    """A compact measured duration; an unknown measurement stays empty."""
    if seconds is None or seconds < 0:
        return ""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _selection_text(visual: Any, selection: Selection) -> tuple[str, str] | None:
    """Extract a selection from rendered text, surviving an offset past the end.

    Textual records a drag on the widget under the pointer and asks that widget
    for its own text, so a pointer that lands on a block's trailing blank row
    points a line beyond it — and `Selection.extract` indexes the start line
    blindly. Clamping the start to the last line keeps the copy alive, and copies
    that line rather than nothing.
    """
    if isinstance(visual, (Text, Content)):
        text = str(visual)
    elif isinstance(visual, str):
        text = visual
    else:
        return None
    start = selection.start
    if start is not None:
        last = max(len(text.splitlines()) - 1, 0)
        if start.y > last:
            selection = Selection(start=Offset(0, last), end=selection.end)
    return selection.extract(text), "\n"


class SelectableBlock(Static):
    """A journal block: selectable text that survives a stale offset.

    A drag that starts on the blank row under a short block, or a layout shift
    that moves the transcript, points past what the block renders; see
    `_selection_text` for why that used to raise out of ``Ctrl+C``.
    """

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        return _selection_text(self._render(), selection)


def entity_span(label: str, kind: str, ref: str, *, base_style: str = "") -> Text:
    """A text span that answers a click with ``app.action_inspect``.

    The action travels in the span's style meta, so journal text stays free of
    markup parsing — tool output may carry any brackets it likes.
    """
    style = Style.parse(base_style) if base_style else Style()
    return Text(
        label,
        style=style + Style(underline=True, meta={"@click": f"inspect('{kind}','{ref}')"}),
    )


class UserBlock(SelectableBlock):
    """The operator's message: padded, on the panel background, selectable."""

    DEFAULT_CSS = """
    UserBlock {
        height: auto;
        padding: 0 2;
        background: $panel-alt;
        text-style: bold;
    }
    """


class NoticeBlock(SelectableBlock):
    """An important event — a finding, a captured secret, an error — set apart.

    A burst of runs can bury a one-line finding; a notice gets a thick accent
    rail and padding so it stays visible in the flow, is tracked by the journal
    so the operator can jump to the latest one, and still carries any entity
    link in its text.
    """

    DEFAULT_CSS = """
    NoticeBlock {
        height: auto;
        padding: 0 2;
        margin: 0 1;
        border-left: thick $accent-alt;
        background: $panel;
    }
    NoticeBlock.notice--error {
        border-left: thick $danger;
    }
    """


class StreamBlock(SelectableBlock):
    """Consecutive plain writes merged into one selectable block.

    Mounting a widget per line would bury the compositor under thousands of
    Static children during a long run; merging consecutive text keeps the
    widget count near the number of *events*, not lines.
    """

    def __init__(self) -> None:
        super().__init__("")
        self._parts: list[Text] = []

    def append(self, text: Text) -> None:
        self._parts.append(text)
        self.update(Text("\n").join(self._parts))
        _record_block(self, "update")

    def replace_lines(self, parts: list[Text]) -> None:
        """Swap the whole content in place — no unmount/remount race."""
        self._parts = list(parts)
        self.update(Text("\n").join(self._parts))
        _record_block(self, "update")


class ToolHeader(SelectableBlock, can_focus=True):
    """The one-line summary of a tool run; click or Enter toggles the body."""

    BINDINGS = [
        Binding("enter", "toggle_body", show=False),
        Binding("c", "copy_block", show=False),
        Binding("pagedown", "next_page", show=False),
        Binding("pageup", "previous_page", show=False),
    ]

    def on_click(self, event: events.Click) -> None:
        # a click that landed on a link span belongs to the link's action
        style = getattr(event, "style", None)
        if style is not None and "@click" in getattr(style, "meta", {}):
            return
        block = self.parent
        if isinstance(block, ToolBlock):
            block.toggle()

    def action_toggle_body(self) -> None:
        block = self.parent
        if isinstance(block, ToolBlock):
            block.toggle()

    def action_copy_block(self) -> None:
        block = self.parent
        if isinstance(block, ToolBlock):
            block.copy_to_clipboard()

    def action_next_page(self) -> None:
        block = self.parent
        if isinstance(block, ToolBlock):
            block.next_page()

    def action_previous_page(self) -> None:
        block = self.parent
        if isinstance(block, ToolBlock):
            block.previous_page()


class LiveAnswerBlock(StreamBlock):
    """The model's answer as it streams: text lands token by token."""

    live_block_id: str = ""

    def append_token(self, token: str) -> None:
        parent = getattr(self, "parent", None)
        if parent is not None and not parent.follow:
            # the operator is reading up — buffer, do not yank the view
            self._parts.append(Text(token))
            return
        if self._parts:
            current = self._parts[-1]
            self._parts[-1] = Text(str(current) + token)
        else:
            self._parts = [Text(token)]
        self.update(Text("").join(self._parts))
        journal = _journal_owner(self)
        if journal is not None:
            journal._record_live_flush()
        self._notify_content_changed()

    def _notify_content_changed(self) -> None:
        parent = getattr(self, "parent", None)
        notify = getattr(parent, "content_changed", None)
        if callable(notify):
            notify()

    def reset_tokens(self) -> None:
        """Throw the streamed text away — a retry re-sends it from the start."""
        self._parts = []
        self.update(Text(""))
        journal = _journal_owner(self)
        if journal is not None:
            journal._record_live_flush()
        self._notify_content_changed()

    def flush_tokens(self) -> None:
        """Show whatever was buffered while follow was off."""
        self.update(Text("").join(self._parts))
        journal = _journal_owner(self)
        if journal is not None:
            journal._record_live_flush()
        self._notify_content_changed()

    def apply_projection(self, text: str, *, final: bool = False) -> None:
        """Apply one canonical live snapshot in a single Rich update."""
        self._parts = [Text(text)] if text else []
        parent = getattr(self, "parent", None)
        if parent is not None and not parent.follow and not final:
            return
        self.update(Text(text))
        journal = _journal_owner(self)
        if journal is not None:
            journal._record_live_flush()
        self._notify_content_changed()

    def plain_text(self) -> str:
        """The streamed text so far (for the final message and /copy)."""
        return "".join(str(part) for part in self._parts)


class ToolBlock(Vertical):
    """A tool run: header line with a status icon plus a collapsible body.

    Every body starts collapsed so a burst of output never buries the
    narrative; a failed run still speaks for itself — its header carries the
    exit code and the error line, so a red ✗ never reads as a hang. The body
    opens on click, ctrl+e or PgUp/PgDn.
    """

    DEFAULT_CSS = """
    ToolBlock {
        height: auto;
    }
    ToolBlock > ToolHeader {
        height: auto;
    }
    ToolBlock > ToolHeader:hover {
        text-style: underline;
    }
    """

    def __init__(
        self,
        title: Text,
        body: list[str],
        *,
        failed: bool = False,
        body_style: str = "",
        expanded: bool | None = None,
        run_id: str | None = None,
        block_id: str = "",
        artifact_ids: tuple[str, ...] = (),
        full_output: Callable[[], list[str]] | None = None,
    ) -> None:
        super().__init__()
        self.run_id = run_id
        self.block_id = block_id
        self.artifact_ids = tuple(artifact_ids)
        self._title = title
        self._failed = failed
        self._body_style = body_style
        self._head: list[str] = []
        self._tail: list[str] = []
        self._total_lines = 0
        self._body: list[str] = []
        self._full_loader = full_output
        self._full_lines: list[str] | None = None
        self._set_body_storage(body)
        # collapsed by default, failures included — the header already says why
        self.expanded = bool(expanded)
        self._page = 0

    def _set_body_storage(self, body: list[str]) -> None:
        self._total_lines = len(body)
        if len(body) <= _TOOL_BODY_LIMIT:
            self._head = list(body)
            self._tail = []
            self._body = list(body)
            return
        keep_head = _TOOL_BODY_LIMIT // 2
        keep_tail = _TOOL_BODY_LIMIT - keep_head - 1
        self._head = list(body[:keep_head])
        self._tail = list(body[-keep_tail:])
        self._body = [*self._head, *self._tail]

    @property
    def total_lines(self) -> int:
        return self._total_lines

    def _ensure_full_lines(self) -> None:
        if self._full_loader is None or self._full_lines is not None:
            return
        try:
            lines = self._full_loader()
        except Exception:  # noqa: BLE001 - expand falls back to bounded body
            lines = None
        if lines is not None:
            self._full_lines = list(lines)

    def apply_projection_state(
        self,
        title: str,
        body: list[str],
        *,
        style: str = "",
        failed: bool = False,
        run_id: str | None = None,
    ) -> None:
        if len(body) <= _TOOL_BODY_LIMIT:
            body_changed = self._body != list(body)
        else:
            keep_head = _TOOL_BODY_LIMIT // 2
            keep_tail = _TOOL_BODY_LIMIT - keep_head - 1
            body_changed = (
                self._total_lines != len(body)
                or self._head != list(body[:keep_head])
                or self._tail != list(body[-keep_tail:])
            )
        desired_plain = f"{title} ⓘ" if run_id and not title.endswith("ⓘ") else title
        title_changed = self._title.plain != desired_plain
        style_changed = self._body_style != style or self._failed != failed
        changed = title_changed or body_changed or style_changed
        if title_changed:
            new_title = Text(title, style=self._body_style)
            if run_id:
                new_title.append(" ")
                new_title.append_text(entity_span("ⓘ", "run", run_id))
            self._title = new_title
        self._failed = failed
        if run_id is not None:
            self.run_id = run_id
        self._body_style = style
        self._set_body_storage(body)
        if changed:
            self._full_lines = None
            self._page = 0
        if self.expanded and (changed or self._full_lines is None):
            self._ensure_full_lines()
        if self.is_mounted and (changed or (self.expanded and self._full_lines is not None)):
            self._apply_state()

    def copy_to_clipboard(self) -> None:
        """Copy the source run command when known, else the visible block body."""
        fallback = "\n".join(self._display_lines()) or str(self._title)
        app = cast("ClipboardApp", self.app)
        app.action_copy_block(self.run_id, fallback)

    def compose(self) -> ComposeResult:
        yield ToolHeader(self._render_title())
        yield SelectableBlock(self._render_body(), classes="tool-body")

    def set_title(self, title: Text) -> None:
        """Replace the header line (the thinking counter moves)."""
        self._title = title
        if not self.is_mounted:
            return
        self.query_one(ToolHeader).update(self._render_title())
        _record_block(self, "update", tool_update=True)
        self._notify_content_changed()

    def set_body(self, body: list[str], style: str = "") -> None:
        """Replace the body in place — the thinking block grows during a turn."""
        self._set_body_storage(body)
        self._full_lines = None
        self._body_style = style
        self._page = 0
        if self.is_mounted:
            self.query_one(".tool-body", Static).update(self._render_body())
            _record_block(self, "update", tool_update=True)
            self._apply_state()
            return
        # called before the children exist (freshly mounted): apply on refresh
        self.call_after_refresh(self._apply_after_mount)

    def _apply_after_mount(self) -> None:
        if not self.is_mounted:
            return
        try:
            body = self.query_one(".tool-body", Static)
        except Exception:  # noqa: BLE001 - pruned while a queued callback was pending
            return
        body.update(self._render_body())
        self._apply_state()

    def on_mount(self) -> None:
        self._apply_state()

    @property
    def failed(self) -> bool:
        return self._failed

    def toggle(self) -> None:
        self.expanded = not self.expanded
        if self.expanded:
            self._ensure_full_lines()
        else:
            self._full_lines = None
        self._apply_state()

    @property
    def page(self) -> int:
        return self._page

    @property
    def page_count(self) -> int:
        return max(1, (len(self._display_lines()) + _TOOL_PAGE_LINES - 1) // _TOOL_PAGE_LINES)

    def next_page(self) -> None:
        self.expanded = True
        self._ensure_full_lines()
        self._page = min(self.page_count - 1, self._page + 1)
        self._apply_state()

    def previous_page(self) -> None:
        self._page = max(0, self._page - 1)
        self._apply_state()

    def _apply_state(self) -> None:
        try:
            header = self.query_one(ToolHeader)
            body = self.query_one(".tool-body", Static)
        except Exception:  # not mounted yet
            return
        header.update(self._render_title())
        body.update(self._render_body())
        _record_block(self, "update", tool_update=True)
        body.display = self.expanded
        self._notify_content_changed()

    def _notify_content_changed(self) -> None:
        parent = getattr(self, "parent", None)
        notify = getattr(parent, "content_changed", None)
        if callable(notify):
            notify()

    def _render_title(self) -> Text:
        marker = "▾" if self.expanded else "▸"
        return Text.assemble(marker, " ", self._title)

    def _display_lines(self) -> list[str]:
        if self.expanded and self._full_lines is not None:
            return self._full_lines
        if self._total_lines <= _TOOL_BODY_LIMIT:
            return self._body
        return [
            *self._head,
            f"… {self._total_lines - _TOOL_BODY_LIMIT} more lines …",
            *self._tail,
        ]

    def _render_body(self) -> Text:
        lines = self._display_lines()
        self._page = min(self._page, self.page_count - 1)
        start = self._page * _TOOL_PAGE_LINES
        page_lines = lines[start : start + _TOOL_PAGE_LINES]
        if self.page_count > 1:
            page_lines = [*page_lines, f"─ {self._page + 1}/{self.page_count} · PgUp/PgDn ─"]
        return Text("\n").join(
            Text(f"  {line}", style=self._body_style) for line in page_lines
        )


class InspectSummaryBlock(SelectableBlock, can_focus=True):
    """Inline drill-down summary; Enter opens the full-screen inspector.

    First click on an entity link lands here — a few lines in the flow of the
    transcript. Enter (or the underlined link) goes to the full detail screen.
    """

    BINDINGS = [Binding("enter", "open_full", show=False)]

    DEFAULT_CSS = """
    InspectSummaryBlock {
        height: auto;
        padding: 0 2;
        border-left: thick $accent;
        margin: 0 1;
    }
    """

    def __init__(self, text: Text, kind: str, ref: str) -> None:
        super().__init__(text)
        self.kind = kind
        self.ref = ref

    def action_open_full(self) -> None:
        open_full = getattr(self.app, "_inspect_full", None)
        if open_full is not None:
            open_full(self.kind, self.ref)

    def on_click(self, event: events.Click) -> None:
        # a click on the summary itself (not the link) still goes deeper
        style = getattr(event, "style", None)
        if style is not None and "@click" in getattr(style, "meta", {}):
            return
        self.action_open_full()


class BlockJournal(VerticalScroll, can_focus=False):
    """The chat transcript: a vertical scroll of message and tool blocks.

    Drop-in for the old RichLog: ``write`` accepts the same renderables
    (``Text`` merges into the current stream block, a rich ``Markdown`` becomes
    a real Markdown widget, anything else becomes its own block). Clicks on
    entity spans reach ``app.action_inspect`` through the style meta.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.tool_blocks: list[ToolBlock] = []
        #: important events (findings, secrets, errors) set apart as NoticeBlocks,
        #: tracked so the operator can jump to the latest one
        self.notices: list[NoticeBlock] = []
        #: the stream block still being appended to. Read from `children[-1]`
        #: it was lost whenever a mount had not landed yet, and the lines
        #: written in that window started a second, orphaned block
        self._last_stream: StreamBlock | None = None
        self._follow_scheduled = False
        self.follow_changed: Callable[[bool], None] | None = None
        #: optional performance collector bound by SamuraiApp when the journal
        #: belongs to an OperationRuntime; None keeps standalone journals inert
        self.perf: Any = None
        self._is_visible: Callable[[], bool] = lambda: True
        self.on_write: Callable[[], None] | None = None
        self._suspended = False
        self._pending_ops: deque[tuple[str, tuple[Any, ...], dict[str, Any]]] = deque()
        self._resync_needed = False
        self._resync_loader: Callable[[], list[tuple[str, str]]] | None = None
        self._resync_skip_text: str | None = None
        self._replaying = False
        self._prune_pending = False
        self._deferred_mounts: list[Any] = []
        self._detached = False

    @property
    def suspended(self) -> bool:
        return self._suspended

    @property
    def detached(self) -> bool:
        return self._detached

    def attach(self) -> None:
        """Re-arm a journal widget that is being bound/reused for a runtime."""
        self._detached = False
        self._suspended = False

    def detach(self) -> None:
        """Stop a removed journal from accepting late writes or callbacks."""
        self._detached = True
        self._suspended = False
        self._pending_ops.clear()
        self._deferred_mounts.clear()
        self._resync_needed = False
        self._resync_skip_text = None
        self._prune_pending = False
        self._follow_scheduled = False
        self.on_write = None
        self.follow_changed = None
        self._resync_loader = None
        self.perf = None

    def remove(self) -> Any:
        self.detach()
        return super().remove()

    @property
    def resync_pending(self) -> bool:
        return self._resync_needed

    def suspend(self) -> None:
        """Freeze Rich updates until the journal becomes active again."""
        if self._detached:
            return
        self._suspended = True

    def set_resync_loader(
        self, loader: Callable[[], list[tuple[str, str]]] | None
    ) -> None:
        self._resync_loader = loader

    def resync(self, *, skip_trailing_text: str | None = None) -> None:
        """Drop the bounded UI queue and rebuild finalized blocks from records."""
        if self._detached:
            return
        if self._suspended:
            self._pending_ops.clear()
            self._resync_needed = True
            self._resync_skip_text = skip_trailing_text
            return
        self._resync_from_records(skip_trailing_text)

    def resume(self, *, skip_trailing_text: str | None = None) -> bool:
        """Replay bounded suspended operations once the journal is visible.

        Returns True when a full resync reset the materialized journal.
        """
        if self._detached or not self._suspended:
            return False
        self._suspended = False
        if self._resync_needed:
            skip = (
                self._resync_skip_text
                if self._resync_skip_text is not None
                else skip_trailing_text
            )
            self._resync_skip_text = None
            self._resync_from_records(skip)
            return True
        pending = list(self._pending_ops)
        self._pending_ops.clear()
        self._replaying = True
        try:
            for kind, args, kwargs in pending:
                if kind == "mount_block":
                    self._mount(args[0])
                else:
                    getattr(self, kind)(*args, **kwargs)
        finally:
            self._replaying = False
        if self._deferred_mounts:
            self.call_after_refresh(self._finish_prune)
        return False

    def materialize_block(self, widget: Any) -> None:
        """Mount a runtime-owned live block after it was deferred or cleared."""
        if self._detached:
            return
        if self._suspended:
            self._queue_ui("add_block", widget)
            return
        if self._prune_pending:
            if widget not in self._deferred_mounts:
                self._deferred_mounts.append(widget)
            return
        if widget in self.children:
            return
        self._mount(widget)

    def _queue_ui(self, kind: str, *args: Any, **kwargs: Any) -> None:
        if self._resync_needed:
            return
        if len(self._pending_ops) >= _MAX_SUSPENDED_OPS:
            self._pending_ops.clear()
            self._resync_needed = True
            self._record_journal("overflow")
            return
        self._pending_ops.append((kind, args, kwargs))

    def _resync_from_records(self, skip_trailing_text: str | None = None) -> None:
        self._pending_ops.clear()
        self._resync_needed = False
        self.tool_blocks.clear()
        self.notices.clear()
        self._last_stream = None
        self._prune_pending = True
        self.remove_children()
        records: list[tuple[str, str]] = []
        if self._resync_loader is not None:
            try:
                records = list(self._resync_loader())
            except Exception:  # noqa: BLE001 - resync is a rare, safe recovery path
                records = []
        if skip_trailing_text is not None:
            for index in range(len(records) - 1, -1, -1):
                role, text = records[index]
                if role == "assistant" and text == skip_trailing_text:
                    records.pop(index)
                    break
        self._replaying = True
        try:
            for role, text in records:
                if role == "user":
                    self.add_block(UserBlock(text))
                else:
                    self.write(Text(text))
        finally:
            self._replaying = False
        self._record_journal("resync")
        self.call_after_refresh(self._finish_prune)

    def _finish_prune(self) -> None:
        self._prune_pending = False
        if self._detached or self._suspended:
            return
        pending = list(self._deferred_mounts)
        self._deferred_mounts.clear()
        for widget in pending:
            if widget not in self.children:
                self._mount(widget)

    def _notify_write(self) -> None:
        if self._detached or self._replaying:
            return
        notify = self.on_write
        if notify is not None:
            try:
                notify()
            except Exception:  # noqa: BLE001 - measurement/invalidation is passive
                pass

    def set_perf(
        self, perf: Any, *, is_visible: Callable[[], bool] | None = None
    ) -> None:
        """Attach measurement sinks without changing journal behaviour."""
        self.perf = perf
        if is_visible is not None:
            self._is_visible = is_visible

    def _hidden(self) -> bool:
        if self._suspended:
            return True
        try:
            return not self._is_visible()
        except Exception:  # noqa: BLE001 - measurement must never break a journal
            return False

    def _record_journal(self, kind: str) -> None:
        if self.perf is not None:
            self.perf.record_journal(kind, hidden=self._hidden())

    def _record_live_flush(self) -> None:
        if self.perf is not None:
            hidden = self._hidden()
            self.perf.record_journal("update", hidden=hidden)
            self.perf.record_live_flush(hidden=hidden)

    # -- RichLog-compatible surface -------------------------------------

    def write(self, renderable: Any) -> None:
        if self._detached:
            return
        if self._suspended and not self._replaying:
            self._queue_ui("write", renderable)
            self._notify_write()
            return
        if isinstance(renderable, Text):
            self._stream().append(renderable)
            self.content_changed()
        elif isinstance(renderable, RichMarkdown):
            self._mount(Markdown(renderable.markup))
        else:
            self._mount(SelectableBlock(renderable))
        self._notify_write()

    def clear(self) -> None:
        if self._detached:
            return
        if self._suspended and not self._replaying:
            self.tool_blocks.clear()
            self.notices.clear()
            self._last_stream = None
            self._queue_ui("clear")
            self._notify_write()
            return
        self.tool_blocks.clear()
        self.notices.clear()
        self._last_stream = None
        self.remove_children()
        self._notify_write()

    @property
    def lines(self) -> list[Any]:
        """Strip-shaped rows of the whole transcript (RichLog test compat)."""
        from textual.strip import Strip

        return [Strip([Segment(line)]) for line in self.text().splitlines()]

    def text(self) -> str:
        """Everything the journal shows, as plain text (tests, copy-all)."""
        from textual.content import Content

        parts: list[str] = []
        for child in self.walk_children():
            if child is self:
                continue
            render = getattr(child, "_render", None)
            visual = render() if callable(render) else None
            if isinstance(visual, (Text, Content)):
                parts.append(str(visual))
        return "\n".join(parts)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """A container selects across its blocks, not its own (empty) render."""
        return _selection_text(self.text(), selection)

    # -- block API ------------------------------------------------------

    def add_tool_block(
        self,
        title: Text,
        body: list[str],
        *,
        failed: bool = False,
        body_style: str = "",
        expanded: bool | None = None,
        run_id: str | None = None,
        block_id: str = "",
        artifact_ids: tuple[str, ...] = (),
        full_output: Callable[[], list[str]] | None = None,
    ) -> ToolBlock:
        if not block_id:
            block_id = f"tool:{len(self.tool_blocks)}"
        block = ToolBlock(
            title,
            body,
            failed=failed,
            body_style=body_style,
            expanded=expanded,
            run_id=run_id,
            block_id=block_id,
            artifact_ids=artifact_ids,
            full_output=full_output,
        )
        if self._detached:
            return block
        self.tool_blocks.append(block)
        if self._suspended and not self._replaying:
            self._queue_ui("mount_block", block)
            self._notify_write()
            return block
        self._mount(block)
        self._notify_write()
        return block

    def add_block(self, widget: Static) -> None:
        if self._detached:
            return
        if self._suspended and not self._replaying:
            self._queue_ui("add_block", widget)
            self._notify_write()
            return
        self._mount(widget)
        self._notify_write()

    def set_lines(self, lines: list[Text]) -> None:
        """Panel content: one persistent stream block, updated in place.

        ``clear()`` then ``write()`` races — the scheduled removal can eat the
        freshly mounted block — so panels keep a single stream block and only
        swap its text.
        """
        if self._detached:
            return
        if self._suspended and not self._replaying:
            self._queue_ui("set_lines", lines)
            self._notify_write()
            return
        if len(self.children) == 1 and isinstance(self.children[0], StreamBlock):
            self.children[0].replace_lines(lines)
            self.content_changed()
            self._notify_write()
            return
        self.remove_children()
        block = StreamBlock()
        block.replace_lines(lines)
        self._mount(block)
        self._notify_write()

    def search(self, term: str) -> list[int]:
        """Line numbers (0-based) where the term shows up, for / and n/N."""
        if not term:
            return []
        lines = self.text().splitlines()
        lowered = term.lower()
        return [index for index, line in enumerate(lines) if lowered in line.lower()]

    def tool_block_by_id(self, block_id: str) -> ToolBlock | None:
        for block in self.tool_blocks:
            if block.block_id == block_id:
                return block
        return None

    def expand_oldest(self) -> ToolBlock | None:
        """Open the oldest collapsed block; the operator walks down the reply."""
        for block in self.tool_blocks:
            if not block.expanded:
                block.toggle()
                return block
        return None

    def add_notice(self, renderable: Any, *, error: bool = False) -> NoticeBlock:
        """An important event, set apart with an accent rail and tracked."""
        block = NoticeBlock(renderable, classes="notice--error" if error else "")
        if self._detached:
            return block
        self.notices.append(block)
        if self._suspended and not self._replaying:
            self._queue_ui("mount_block", block)
            self._notify_write()
            return block
        self._mount(block)
        self._notify_write()
        return block

    def last_notice(self) -> NoticeBlock | None:
        return self.notices[-1] if self.notices else None

    def scroll_to_notice(self) -> NoticeBlock | None:
        """Bring the most recent notice into view (turns follow off)."""
        block = self.last_notice()
        if block is None:
            return None
        self._set_follow(False)
        self.call_after_refresh(lambda: self.scroll_to_widget(block, animate=False))
        return block

    # -- internals ------------------------------------------------------

    def _stream(self) -> StreamBlock:
        if self._last_stream is not None:
            return self._last_stream
        block = StreamBlock()
        self._last_stream = block
        self._mount(block)
        return block

    def _mount(self, widget: Any) -> None:
        if self._detached:
            return
        if not isinstance(widget, StreamBlock):
            self._last_stream = None
        widget._journal_owner = self
        self.mount(widget)
        self._record_journal("mount")
        self.content_changed()

    def content_changed(self) -> None:
        """Coalesce live updates into one tail scroll after layout."""
        if self._detached or not self.follow or self._follow_scheduled:
            return
        self._follow_scheduled = True
        self.call_after_refresh(self._scroll_to_live_tail)

    def _scroll_to_live_tail(self) -> None:
        self._follow_scheduled = False
        if self._detached or self._suspended:
            return
        if self.follow:
            self.scroll_end(animate=False)
            self._record_journal("scroll")

    @property
    def follow(self) -> bool:
        """Whether the journal still follows the tail (autoscroll)."""
        return getattr(self, "_follow", True)

    def toggle_follow(self) -> bool:
        """Flip follow mode; returns the new state."""
        self._set_follow(not self.follow)
        if self._follow:
            self.content_changed()
        return self._follow

    def follow_end(self) -> None:
        """Jump to the tail and turn follow back on."""
        self._set_follow(True)
        self.content_changed()

    def _set_follow(self, enabled: bool) -> None:
        if self.follow == enabled:
            return
        self._follow = enabled
        if self.follow_changed is not None:
            self.follow_changed(enabled)

    def watch_scroll_y(self, old: float, new: float) -> None:
        """Follow the tail again once scrolled to the bottom; stop while reading up.

        The operator kept having to push the view down because follow, once off,
        only came back through a command. Now reaching the bottom re-arms
        autoscroll and scrolling up to read turns it off — the usual tail-f feel.
        """
        super().watch_scroll_y(old, new)
        try:
            self._set_follow(new >= self.max_scroll_y - 1)
        except Exception:  # noqa: BLE001 - a scroll update must never raise
            pass
