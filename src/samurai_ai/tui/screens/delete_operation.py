"""Confirmation boundary for irreversible operation deletion."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from samurai_ai.i18n import Translator


class DeleteOperationScreen(ModalScreen[bool]):
    """Return True only for an explicit destructive choice; Cancel is first."""

    BINDINGS = [Binding("escape", "cancel", "cancel", priority=True)]

    CSS = """
    DeleteOperationScreen {
        align: center middle;
    }
    #delete-operation-dialog {
        width: 72;
        max-width: 96%;
        height: auto;
        padding: 1 2;
        border: solid $danger;
        background: $panel;
    }
    #delete-operation-title {
        text-style: bold;
        color: $danger;
        padding-bottom: 1;
    }
    #delete-operation-name {
        color: $text;
        background: $panel-alt;
        padding: 0 1;
        margin-bottom: 1;
    }
    #delete-operation-consequences, #delete-operation-warning {
        color: $text-dim;
        padding-bottom: 1;
    }
    #delete-operation-warning {
        color: $warning;
    }
    #delete-operation-options {
        height: auto;
        background: $panel;
    }
    """

    def __init__(self, translator: Translator, name: str) -> None:
        super().__init__()
        self.translator = translator
        self.operation_name = name

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-operation-dialog"):
            yield Static(self.translator.t("delete.title"), id="delete-operation-title")
            yield Static(self.operation_name, id="delete-operation-name")
            yield Static(
                self.translator.t("delete.consequences"), id="delete-operation-consequences"
            )
            yield Static(self.translator.t("delete.warning"), id="delete-operation-warning")
            yield OptionList(
                Option(self.translator.t("delete.cancel"), id="cancel"),
                Option(self.translator.t("delete.confirm"), id="delete"),
                id="delete-operation-options",
            )

    def on_mount(self) -> None:
        options = self.query_one("#delete-operation-options", OptionList)
        options.highlighted = 0
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id == "delete")

    def action_cancel(self) -> None:
        self.dismiss(False)
