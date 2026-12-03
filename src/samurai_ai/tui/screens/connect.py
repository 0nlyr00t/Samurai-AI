"""Provider management: authentication and connectivity stay separate."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from samurai_ai.i18n import Translator

#: the "Other — custom OpenAI-compatible endpoint" sentinel
CUSTOM_ID = "__custom__"


class ConnectScreen(ModalScreen[tuple[str, str] | None]):
    """Provider picker with explicit key state and independently tested health."""

    CSS = """
    ConnectScreen {
        align: center middle;
    }
    #connect-dialog {
        width: 84;
        max-width: 96%;
        height: auto;
        padding: 1 2;
        border: solid $accent-alt;
        background: $panel;
    }
    #connect-title {
        text-style: bold;
        color: $accent;
        padding-bottom: 1;
    }
    #connect-providers {
        height: 16;
    }
    #connect-hint {
        color: $text-dim;
        padding-top: 1;
    }
    #connect-status {
        color: $warning;
        padding-bottom: 1;
    }
    """

    def __init__(
        self,
        translator: Translator,
        providers: list[dict[str, Any]],
        current_provider: str | None = None,
        status_text: str = "",
        *,
        health_by_provider: dict[str, str] | None = None,
        on_test: Callable[[str], None] | None = None,
        on_edit: Callable[[str], None] | None = None,
        on_remove: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.translator = translator
        self.providers = providers
        self.current_provider = current_provider
        self.status_text = status_text
        self.health_by_provider = health_by_provider or {}
        self.on_test = on_test
        self.on_edit = on_edit
        self.on_remove = on_remove

    def _row_label(self, provider: dict[str, Any]) -> str:
        t = self.translator.t
        pid = str(provider["id"])
        family = str(provider.get("api_family", ""))
        auth = provider.get("auth")
        if provider.get("local") or auth in (None, "none", "local"):
            auth_status = t("connect.status-no-key")
        elif auth == "configured":
            auth_status = t("connect.status-key-saved")
        else:
            auth_status = t("connect.status-needs-key")
        health = self.health_by_provider.get(pid, "unchecked")
        health_status = t(f"connect.health-{health}")
        mark = t("connect.current-marker") if pid == self.current_provider else ""
        return f"{pid}{mark}  ·  {family}  ·  {auth_status}  ·  {health_status}"

    def compose(self) -> ComposeResult:
        options: list[Option] = []
        for index, provider in enumerate(self.providers):
            options.append(Option(self._row_label(provider), id=f"p{index}"))
        options.append(Option(self.translator.t("connect.add-custom"), id="p-custom"))
        with Vertical(id="connect-dialog"):
            yield Static(self.translator.t("connect.title"), id="connect-title")
            yield Static(self.status_text, id="connect-status")
            yield OptionList(*options, id="connect-providers")
            yield Static(self.translator.t("connect.hint"), id="connect-hint")

    def on_mount(self) -> None:
        options = self.query_one("#connect-providers", OptionList)
        if self.current_provider is not None:
            for index, provider in enumerate(self.providers):
                if provider["id"] == self.current_provider:
                    options.highlighted = index
                    break
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        option_id = str(event.option.id) if event.option is not None else ""
        if option_id == "p-custom":
            self.dismiss(("custom", ""))
            return
        if not option_id.startswith("p"):
            return
        index = int(option_id[1:])
        if not 0 <= index < len(self.providers):
            return
        provider = self.providers[index]
        if not provider.get("local") and provider.get("auth") == "missing":
            self.dismiss(("key", str(provider["id"])))
            return
        self.dismiss(("provider", str(provider["id"])))

    def set_status(self, text: str) -> None:
        self.status_text = text
        self.query_one("#connect-status", Static).update(text)

    def update_provider_health(self, provider_id: str, state: str) -> None:
        self.health_by_provider[provider_id] = state
        options = self.query_one("#connect-providers", OptionList)
        for index, provider in enumerate(self.providers):
            if provider["id"] == provider_id:
                options.replace_option_prompt_at_index(index, self._row_label(provider))
                return

    def refresh_rows(self) -> None:
        options = self.query_one("#connect-providers", OptionList)
        for index, provider in enumerate(self.providers):
            options.replace_option_prompt_at_index(index, self._row_label(provider))

    def remove_provider(self, provider_id: str) -> None:
        for index, provider in enumerate(self.providers):
            if provider["id"] != provider_id:
                continue
            self.providers.pop(index)
            options = self.query_one("#connect-providers", OptionList)
            options.remove_option_at_index(index)
            options.highlighted = min(index, len(self.providers))
            self.refresh_rows()
            return

    def _selected_custom_provider(self) -> str | None:
        options = self.query_one("#connect-providers", OptionList)
        index = options.highlighted
        if index is None or not 0 <= index < len(self.providers):
            return None
        provider = self.providers[index]
        return str(provider["id"]) if provider.get("custom") else None

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key == "escape":
            event.stop()
            self.dismiss(None)
            return
        if event.key == "t" and self.on_test is not None:
            options = self.query_one("#connect-providers", OptionList)
            index = options.highlighted
            if index is not None and 0 <= index < len(self.providers):
                event.stop()
                self.on_test(str(self.providers[index]["id"]))
            return
        if event.key == "e" and self.on_edit is not None:
            provider_id = self._selected_custom_provider()
            if provider_id is not None:
                event.stop()
                self.on_edit(provider_id)
            return
        if event.key in ("d", "delete") and self.on_remove is not None:
            provider_id = self._selected_custom_provider()
            if provider_id is not None:
                event.stop()
                self.on_remove(provider_id)
