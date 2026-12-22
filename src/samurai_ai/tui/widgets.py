"""Reusable widgets: selection-aware journal log, tabs, history input."""

from rich.cells import cell_len
from rich.segment import Segment
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.events import Mount
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import Input, OptionList, RichLog, Static, Tabs


def _app_action(widget: Static, name: str) -> None:
    handler = getattr(widget.app, name, None)
    if handler is not None:
        handler()


class SelectableRichLog(RichLog, can_focus=False):
    """RichLog that participates in mouse selection (Cmd/Ctrl+Shift+C).

    RichLog strips carry no text-offset metadata, so the compositor cannot
    map mouse coordinates back to text. render_line retags every strip with
    `apply_offsets` (the same mechanism Content widgets use) and paints the
    active selection span. Not focusable, so clicking the journal to select
    text never steals focus from the command input.
    """

    @property
    def allow_select(self) -> bool:
        return True

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        text = "\n".join(strip.text for strip in self.lines)
        if not text:
            return None
        return selection.extract(text), "\n"

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        scroll_x, scroll_y = self.scroll_offset
        row = scroll_y + y
        if row >= len(self.lines):
            return strip
        strip = strip.apply_offsets(scroll_x, row)
        selection = self.text_selection
        if selection is not None:
            span = selection.get_span(row)
            if span is not None and span[0] < span[1]:
                style = self.screen.get_component_rich_style("screen--selection")
                start, end = span
                # post_style paints the selection *on top* of existing colors
                # (Strip.apply_style would put the segment's own background last).
                highlighted = Strip(
                    Segment.apply_style(list(strip[start:end]), post_style=style),
                    end - start,
                )
                strip = Strip.join(
                    [
                        strip[0:start],
                        highlighted,
                        strip[end : strip.cell_length],
                    ]
                )
        return strip


class StripItem(Static):
    """A status-strip cell that opens what it summarises on click."""

    def __init__(self, target: str, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.target = target

    def on_click(self) -> None:
        opener = getattr(self.app, "_strip_open", None)
        if opener is not None:
            opener(self.target)


class ActivityBar(Static):
    """Mouse-accessible activity filters plus a real tool-outcome sparkline."""

    FILTERS = ("all", "tools", "model", "facts", "errors")

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.labels: dict[str, str] = {value: value for value in self.FILTERS}
        self.selected = "all"
        self.summary = ""
        self._regions: list[tuple[int, int, str]] = []

    def set_state(
        self, labels: dict[str, str], selected: str, summary: str
    ) -> None:
        self.labels = labels
        self.selected = selected
        self.summary = summary
        content = Text()
        self._regions.clear()
        paint = getattr(self.app, "paint", lambda style: style)
        selected_style = paint("bold $selection-text on $selection")
        muted_style = paint("dim $text-dim")
        for value in self.FILTERS:
            label = f" {labels.get(value, value)} "
            start = cell_len(content.plain)
            content.append(label, style=selected_style if value == selected else muted_style)
            self._regions.append((start, start + cell_len(label), value))
        if summary:
            content.append("  " + summary, style=muted_style)
        self.update(content)

    def on_click(self, event: events.Click) -> None:
        offset = event.get_content_offset(self)
        if offset is None:
            return
        for start, end, value in self._regions:
            if start <= offset.x < end:
                setter = getattr(self.app, "_set_activity_filter", None)
                if setter is not None:
                    setter(value)
                event.stop()
                return


class SideBlock(Static):
    """A side-panel list (SCOPE, LOOT); a click opens the row or the full list.

    Rows carry the domain id they came from, so a click reaches the evidence
    behind a loot entry instead of stopping at the row text.
    """

    #: how many rows the panel shows before the rest fold behind «ещё N…»
    LIMIT = 10

    def __init__(self, target: str, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.target = target
        #: every row as a plain line, for the full list behind the click
        self.entries: list[str] = []
        #: id per row position in the text, "" where a row opens nothing
        self.row_ids: list[str] = []

    def on_click(self, event) -> None:  # type: ignore[no-untyped-def]
        compact = bool(getattr(self.app, "_rail_compact", False))
        if compact or self.target == "swarm":
            full = getattr(self.app, "_show_side_list", None)
            if full is not None and self.entries:
                full(self.target, self.entries)
            return
        index = int(getattr(event, "y", 0)) - self._header_lines()
        visible = 0 <= index < min(len(self.row_ids), self.LIMIT)
        if visible and self.row_ids[index]:
            opener = getattr(self.app, "_open_loot_source", None)
            if opener is not None:
                opener(self.row_ids[index])
                return
        if len(self.entries) <= self.LIMIT:
            return
        # the «ещё N…» fold, and any row that proves nothing, open the whole list
        full = getattr(self.app, "_show_side_list", None)
        if full is not None:
            full(self.target, self.entries)

    def _header_lines(self) -> int:
        """Rows sit under the block title; the LOOT block has none in SCOPE."""
        return 1


class OperationTab(Static):
    """One open operation in the strip.

    Left-click an inactive tab to switch to it; left-click the active tab (or
    right-click any tab) to open its menu — rename, close, delete, close others. The
    left-click-on-active path exists because most terminals grab the right
    mouse button for their own context menu and never forward it to the app,
    so right-click alone is not a menu the operator can rely on.
    """

    def __init__(
        self,
        operation_id: str,
        label: str,
        *,
        busy: bool = False,
        current: bool = False,
        running: bool = False,
        approvals: int = 0,
        unread_completion: bool = False,
        unread_error: bool = False,
        activity: str = "",
        notice: str = "",
    ) -> None:
        super().__init__()
        self.operation_id = operation_id
        self.label = label
        self.busy = busy or running
        self.current = current
        self.approvals = approvals
        self.unread_completion = unread_completion
        self.unread_error = unread_error
        self.activity = activity
        self.notice = notice
        self.update(self.render_label(label))

    def update_summary(
        self,
        label: str,
        *,
        busy: bool,
        current: bool,
        approvals: int,
        unread_completion: bool,
        unread_error: bool,
        activity: str,
        notice: str,
    ) -> bool:
        """Apply the compact tab summary; update the widget only if it changed."""
        changed = (
            self.label != label
            or self.busy != busy
            or self.current != current
            or self.approvals != approvals
            or self.unread_completion != unread_completion
            or self.unread_error != unread_error
            or self.activity != activity
            or self.notice != notice
        )
        if not changed:
            return False
        self.label = label
        self.busy = busy
        self.current = current
        self.approvals = approvals
        self.unread_completion = unread_completion
        self.unread_error = unread_error
        self.activity = activity
        self.notice = notice
        self.set_class(current, "operation-tab-current")
        self.update(self.render_label(label))
        return True

    def render_label(self, label: str) -> Text:
        if self.current:
            mark = "●"
        elif self.unread_error or self.approvals:
            mark = "!"
        elif self.busy:
            mark = "▶"
        elif self.unread_completion:
            mark = "✓"
        else:
            mark = "○"
        status = self.notice or self.activity
        suffix = f" · {status}" if status else ""
        return Text(f" {mark} {label}{suffix} ")

    def on_click(self, event) -> None:  # type: ignore[no-untyped-def]
        button = getattr(event, "button", 1)
        # right-click opens the menu where the terminal forwards it; a left-click
        # on the tab the operator is already on opens the same menu — the path
        # that works in every terminal, since left-click is always delivered
        if button == 3 or (button == 1 and self.current and self.operation_id):
            menu = getattr(self.app, "_tab_menu", None)
            if menu is not None:
                menu(self.operation_id, self.label)
            return
        opener = getattr(self.app, "_open_operation", None)
        if opener is not None:
            opener(self.operation_id)


class ScopeList(OptionList):
    """Scope details on selection; mutations require explicit keyboard actions."""

    BINDINGS = [
        Binding("x", "scope_toggle", "exclude/restore"),
        Binding("e", "scope_edit", "edit"),
        Binding("a", "scope_add", "add"),
        Binding("delete", "scope_remove", "remove"),
    ]

    def _selected_rule(self) -> str:
        index = self.highlighted
        if index is None:
            return ""
        return str(getattr(self.get_option_at_index(index), "id", "") or "")

    def _scope_action(self, name: str) -> None:
        handler = getattr(self.app, name, None)
        if handler is not None:
            handler(self._selected_rule())

    def action_scope_toggle(self) -> None:
        self._scope_action("_toggle_scope_rule")

    def action_scope_edit(self) -> None:
        rule = self._selected_rule()
        editor = getattr(self.app, "_edit_scope_rule", None)
        if rule and editor is not None:
            self.app.run_worker(editor(rule), exclusive=False)

    def action_scope_add(self) -> None:
        adder = getattr(self.app, "_add_scope_rule", None)
        if adder is not None:
            self.app.run_worker(adder(), exclusive=False)

    def action_scope_remove(self) -> None:
        self._scope_action("_remove_scope_rule")

    def on_key(self, event: events.Key) -> None:
        actions = {
            "x": self.action_scope_toggle,
            "e": self.action_scope_edit,
            "a": self.action_scope_add,
            "delete": self.action_scope_remove,
        }
        action = actions.get(event.key)
        if action is not None:
            event.stop()
            event.prevent_default()
            action()

    async def _on_click(self, event: events.Click) -> None:
        if getattr(event, "button", 1) != 3:
            await super()._on_click(event)
            return
        event.stop()
        event.prevent_default()
        clicked = event.style.meta.get("option")
        if clicked is None or not 0 <= clicked < self.option_count:
            return
        self.highlighted = clicked
        rule = self._selected_rule()
        menu = getattr(self.app, "_scope_rule_menu", None)
        if rule and menu is not None:
            menu(rule)


class EvidenceRail(Static, can_focus=True):
    """Focusable evidence links with a keyboard path to read-only inspectors."""

    BINDINGS = [
        Binding("left", "previous_entry", "previous", show=False),
        Binding("right", "next_entry", "next", show=False),
        Binding("enter", "open_entry", "open", show=False),
    ]

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.entries: list[tuple[str, str]] = []
        self.highlighted = 0

    def set_entries(self, entries: list[tuple[str, str]]) -> None:
        self.entries = entries
        self.highlighted = min(self.highlighted, max(0, len(entries) - 1))
        self._update_entry_hint()

    def _update_entry_hint(self) -> None:
        if self.entries:
            kind, ref = self.entries[self.highlighted]
            self.tooltip = f"Enter → {kind}:{ref}"
        else:
            self.tooltip = None

    def action_previous_entry(self) -> None:
        if self.entries:
            self.highlighted = (self.highlighted - 1) % len(self.entries)
            self._update_entry_hint()

    def action_next_entry(self) -> None:
        if self.entries:
            self.highlighted = (self.highlighted + 1) % len(self.entries)
            self._update_entry_hint()

    def action_open_entry(self) -> None:
        if not self.entries:
            return
        kind, ref = self.entries[self.highlighted]
        opener = getattr(self.app, "_open_evidence_rail_entry", None)
        if opener is not None:
            opener(kind, ref)

    def action_inspect(self, kind: str, ref: str) -> None:
        opener = getattr(self.app, "_open_evidence_rail_entry", None)
        if opener is not None:
            opener(kind, ref)


class NextActionButton(Static):
    """A read-only drill-down to the currently selected operator action."""

    def on_click(self) -> None:
        _app_action(self, "_open_next_action")


class PlusButton(Static):
    """Clickable '+' in the operations strip — opens the new-operation dialog."""

    def on_click(self) -> None:
        _app_action(self, "_show_new_operation")


class OperationOverflow(Static):
    """A keyboard-reachable operations list when every tab cannot fit."""

    operation_id = ""

    def on_click(self) -> None:
        _app_action(self, "_show_operations")


class ViewTabs(Tabs):
    """Tabs that stay inactive until the operator picks one.

    Stock Tabs force-activates the first tab on mount, which would switch the
    main view away from the chat journal before the first render.
    """

    def _on_mount(self, event: Mount) -> None:
        if self._first_active:
            self.active = self._first_active


class HistoryInput(Input):
    """Command input with shell-like history and slash-command suggestions."""

    BINDINGS = [
        Binding("up", "history_previous", show=False),
        Binding("down", "history_next", show=False),
        Binding("tab", "accept_suggestion", show=False),
        Binding("escape", "close_suggestions", show=False),
    ]

    def on_key(self, event: events.Key) -> None:
        """`?` on an empty field opens the key reference instead of typing."""
        if getattr(event, "key", "") != "question_mark" or self.value:
            return
        event.stop()
        event.prevent_default()
        show_help = getattr(self.app, "action_show_help", None)
        if show_help is not None:
            show_help()

    def action_close_suggestions(self) -> None:
        """Esc closes the popup; on an empty field with no popup it unqueues.

        The queue is otherwise only visible, never editable — a typo queued for
        the running turn would have to be lived with until the boundary.
        """
        close = getattr(self.app, "close_suggestions", None)
        if close is not None:
            close()
        if self.value:
            return
        popup_of = getattr(self.app, "_suggestions_popup", None)
        popup = popup_of() if popup_of is not None else None
        if popup is not None and popup.display:
            return
        drop = getattr(self.app, "drop_queued_turn_text", None)
        if drop is not None:
            drop()

    def action_history_previous(self) -> None:
        if self._suggestions_step(-1):
            return
        step = getattr(self.app, "history_step", None)
        if step is not None:
            step(-1)

    def action_history_next(self) -> None:
        if self._suggestions_step(1):
            return
        step = getattr(self.app, "history_step", None)
        if step is not None:
            step(1)

    def action_accept_suggestion(self) -> None:
        accept = getattr(self.app, "accept_suggestion", None)
        if accept is not None:
            accept()

    def _suggestions_step(self, direction: int) -> bool:
        step = getattr(self.app, "suggestions_step", None)
        if step is None:
            return False
        return bool(step(direction))
