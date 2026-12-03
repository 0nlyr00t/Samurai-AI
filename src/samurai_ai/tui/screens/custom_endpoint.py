import asyncio

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, LoadingIndicator, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import Worker

from samurai_ai.domain.models import ApiFamily, ProviderDefinition
from samurai_ai.i18n import Translator
from samurai_ai.services.models import ModelService
from samurai_ai.services.settings import SettingsService
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.models import CustomModelConflictError
from samurai_ai.tui.screens.discovery import discovery_error_text


class CustomEndpointScreen(ModalScreen[str | None]):
    """Interactive wizard for adding a custom OpenAI-compatible endpoint.

    Fields and discovery belong to a temporary draft. Persistent endpoint, vault
    and default-model changes happen only after the operator picks a model (or
    explicitly submits one manually). Replacing an existing id is confirmed by a
    second, unchanged submission and rolls back to its snapshot on commit error.
    """

    CSS = """
    CustomEndpointScreen {
        align: center middle;
    }
    #ce-dialog {
        width: 78;
        max-width: 96%;
        height: auto;
        padding: 1 2;
        border: solid $accent-alt;
        background: $panel;
    }
    #ce-title {
        text-style: bold;
        color: $accent;
        padding-bottom: 1;
    }
    .ce-label {
        color: $text-dim;
        padding-top: 1;
    }
    #ce-tls {
        height: auto;
        background: $panel;
    }
    #ce-fetch {
        margin-top: 1;
    }
    #ce-status {
        color: $warning;
        padding-top: 1;
    }
    #ce-progress {
        height: 1;
        display: none;
    }
    #ce-cancel {
        display: none;
        margin-top: 1;
    }
    #ce-models {
        height: 8;
        background: $panel;
        display: none;
    }
    #ce-manual {
        display: none;
    }
    """

    def __init__(
        self,
        translator: Translator,
        models: ModelService,
        vault: VaultService,
        settings: SettingsService,
        initial: ProviderDefinition | None = None,
    ) -> None:
        super().__init__()
        self.translator = translator
        self.models = models
        self.vault = vault
        self.settings = settings
        self._draft: ProviderDefinition | None = None
        self._existing: ProviderDefinition | None = None
        self._draft_api_key = ""
        self._draft_signature: tuple[str, str, str, bool] | None = None
        self._replace_signature: tuple[str, str, str, bool] | None = None
        self._model_names: list[str] = []
        self._discovering = False
        self._discovery_worker: Worker[None] | None = None
        self._restore_signature: tuple[str, str, str, bool] | None = None
        self.editing = initial is not None
        self.initial_provider_id = initial.id if initial is not None else ""
        if initial is not None:
            self._restore_signature = (initial.id, initial.base_url, "", initial.verify_tls)

    def compose(self) -> ComposeResult:
        restored = self._restore_signature
        with Vertical(id="ce-dialog"):
            yield Static(self.translator.t("model.custom-title"), id="ce-title")
            yield Input(
                value=restored[0] if restored else "",
                placeholder=self.translator.t("model.custom-id"),
                id="ce-id",
            )
            yield Input(
                value=restored[1] if restored else "",
                placeholder=self.translator.t("model.custom-url"),
                id="ce-url",
            )
            yield Input(
                value=restored[2] if restored else "",
                placeholder=self.translator.t("model.custom-key"),
                id="ce-key",
                password=True,
            )
            yield Static(self.translator.t("model.custom-tls"), classes="ce-label")
            yield OptionList(
                Option(self.translator.t("model.custom-tls-on"), id="tls-on"),
                Option(self.translator.t("model.custom-tls-off"), id="tls-off"),
                id="ce-tls",
            )
            yield Button(self.translator.t("model.custom-fetch"), id="ce-fetch")
            yield LoadingIndicator(id="ce-progress")
            yield Button(self.translator.t("model.discovery-cancel"), id="ce-cancel")
            yield Static("", id="ce-status")
            yield OptionList(id="ce-models")
            yield Input(placeholder=self.translator.t("model.custom-manual"), id="ce-manual")

    def on_mount(self) -> None:
        self.query_one("#ce-tls", OptionList).highlighted = (
            0 if self._restore_signature is None or self._restore_signature[3] else 1
        )
        self.query_one("#ce-id", Input).disabled = self.editing
        self.query_one("#ce-url" if self.editing else "#ce-id", Input).focus()

    def on_unmount(self) -> None:
        if self.query("#ce-id"):
            self._restore_signature = self._current_signature()

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key != "escape":
            return
        event.stop()
        if self._discovering:
            self._cancel_discovery()
            return
        models = self.query_one("#ce-models", OptionList)
        manual = self.query_one("#ce-manual", Input)
        if models.display or manual.display:
            models.display = False
            manual.display = False
            self.query_one("#ce-status", Static).update(
                self.translator.t("model.custom-edit-draft")
            )
            self.query_one("#ce-url" if self.editing else "#ce-id", Input).focus()
            return
        self._restore_signature = self._current_signature()
        self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "ce-manual":
            self._finalize(event.value.strip())
        elif event.input.id in ("ce-id", "ce-url", "ce-key"):
            self._connect()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ce-fetch":
            self._connect()
        elif event.button.id == "ce-cancel":
            self._cancel_discovery()

    def _cancel_discovery(self) -> None:
        if self._discovery_worker is not None:
            self._discovery_worker.cancel()
        self.query_one("#ce-status", Static).update(
            self.translator.t("model.discovery-cancelled")
        )

    def _connect(self) -> None:
        status = self.query_one("#ce-status", Static)
        if self._discovering:
            return
        endpoint_id = self.query_one("#ce-id", Input).value.strip()
        base_url = self.query_one("#ce-url", Input).value.strip()
        api_key = self.query_one("#ce-key", Input).value.strip()
        tls = self.query_one("#ce-tls", OptionList)
        verify_tls = tls.highlighted in (None, 0)
        if not endpoint_id or not base_url:
            status.update(self.translator.t("model.custom-invalid"))
            return
        if self.models.endpoints is None:
            status.update(
                self.translator.t(
                    "model.custom-failed", error="endpoint persistence not configured"
                )
            )
            return
        if any(provider.id == endpoint_id for provider in self.models.registry.static_providers):
            status.update(
                self.translator.t(
                    "model.custom-failed", error=f"id {endpoint_id!r} is reserved"
                )
            )
            return

        existing = self.models.endpoints.get(endpoint_id)
        signature = (endpoint_id, base_url, api_key, verify_tls)
        if existing is not None and self._replace_signature != signature:
            self._replace_signature = signature
            status.update(self.translator.t("model.custom-replace", id=endpoint_id))
            return

        secret_name = (
            f"{endpoint_id}-api-key"
            if api_key
            else (existing.secret_name if existing is not None else None)
        )
        try:
            draft = ProviderDefinition(
                id=endpoint_id,
                api_family=ApiFamily.OPENAI_COMPATIBLE,
                base_url=base_url,
                secret_name=secret_name,
                verify_tls=verify_tls,
            )
        except Exception as exc:  # noqa: BLE001 - field validation belongs in the wizard
            status.update(self.translator.t("model.custom-failed", error=str(exc)))
            return

        self._draft = draft
        self._existing = existing
        self._draft_api_key = api_key
        self._draft_signature = signature
        self._discovering = True
        self.query_one("#ce-manual", Input).display = True
        self._discovery_worker = self.run_worker(self._discover(draft, api_key), exclusive=True)

    async def _discover(self, draft: ProviderDefinition, api_key: str) -> None:
        status = self.query_one("#ce-status", Static)
        button = self.query_one("#ce-fetch", Button)
        button.disabled = True
        status.update(
            self.translator.t("model.custom-fetching-provider", provider=draft.id)
        )
        self.query_one("#ce-progress", LoadingIndicator).display = True
        self.query_one("#ce-cancel", Button).display = True
        options = self.query_one("#ce-models", OptionList)
        options.clear_options()
        options.display = False
        try:
            discovered = await asyncio.to_thread(
                self.models.discover_endpoint, draft, api_key or None
            )
            self._model_names = [entry.model_name for entry in discovered]
        except Exception as exc:  # noqa: BLE001 - discovery is best-effort
            self._model_names = []
            status.update(discovery_error_text(self.translator, exc))
            self.query_one("#ce-manual", Input).focus()
            return
        finally:
            button.disabled = False
            self._discovering = False
            self._discovery_worker = None
            self.query_one("#ce-progress", LoadingIndicator).display = False
            self.query_one("#ce-cancel", Button).display = False

        if self._model_names:
            options.add_options(
                Option(name, id=f"c{index}") for index, name in enumerate(self._model_names)
            )
            options.display = True
            options.highlighted = 0
            status.update(self.translator.t("model.custom-pick"))
            options.focus()
        else:
            status.update(self.translator.t("model.custom-no-models"))
            self.query_one("#ce-manual", Input).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id != "ce-models" or event.option is None:
            return
        index = int(str(event.option.id or "c0")[1:])
        if 0 <= index < len(self._model_names):
            self._finalize(self._model_names[index])

    def _finalize(self, model_name: str) -> None:
        if not model_name:
            return
        status = self.query_one("#ce-status", Static)
        if self._discovering:
            status.update(self.translator.t("model.custom-fetching"))
            return
        if self._draft is None or self._current_signature() != self._draft_signature:
            self._draft = None
            self._existing = None
            self._draft_api_key = ""
            self._model_names = []
            options = self.query_one("#ce-models", OptionList)
            options.clear_options()
            options.display = False
            status.update(self.translator.t("model.custom-stale"))
            return
        draft = self._draft
        existing = self._existing
        previous_default = self.settings.get_value("model.default")
        secret_name = draft.secret_name
        previous_secret: str | None = None
        model_added = False
        model_id = f"{draft.id}/{model_name}"

        try:
            if self._draft_api_key and secret_name and self.vault.exists(secret_name):
                # Read before any mutation: a broken vault must not lose the old value.
                previous_secret = self.vault.get(secret_name)
            if existing is not None:
                self.models.remove_endpoint(draft.id)
            self.models.register_endpoint(
                draft.id,
                draft.base_url,
                secret_name,
                display_name=draft.display_name,
                verify_tls=draft.verify_tls,
            )
            if self._draft_api_key and secret_name:
                if previous_secret is not None:
                    self.vault.set(secret_name, self._draft_api_key)
                else:
                    self.vault.add(secret_name, self._draft_api_key)
            try:
                model = self.models.add_model(model_id)
                model_added = True
            except CustomModelConflictError:
                model, _ = self.models.resolve_model(f"{model_id}@v1")
            self.settings.set_value("model.default", model.id)
        except Exception as exc:  # noqa: BLE001 - restore the working snapshot
            self._restore_commit(
                draft,
                existing,
                previous_default,
                previous_secret,
                model_id if model_added else "",
            )
            status.update(self.translator.t("model.custom-failed", error=str(exc)))
            return
        self._draft_api_key = ""
        self.dismiss(model.id)

    def _current_signature(self) -> tuple[str, str, str, bool]:
        tls = self.query_one("#ce-tls", OptionList)
        return (
            self.query_one("#ce-id", Input).value.strip(),
            self.query_one("#ce-url", Input).value.strip(),
            self.query_one("#ce-key", Input).value.strip(),
            tls.highlighted in (None, 0),
        )

    def _restore_commit(
        self,
        draft: ProviderDefinition,
        existing: ProviderDefinition | None,
        previous_default: str | None,
        previous_secret: str | None,
        added_model_id: str,
    ) -> None:
        """Best-effort rollback; the original exception stays operator-facing."""
        if previous_default is not None:
            self._best_effort(self.settings.set_value, "model.default", previous_default)
        if added_model_id:
            self._best_effort(self.models.remove_model, added_model_id)
        if self.models.endpoints is not None:
            self._best_effort(self.models.endpoints.delete, draft.id)
        if existing is not None:
            self._best_effort(
                self.models.register_endpoint,
                existing.id,
                existing.base_url,
                existing.secret_name,
                display_name=existing.display_name,
                verify_tls=existing.verify_tls,
            )
        secret_name = draft.secret_name
        if self._draft_api_key and secret_name:
            if previous_secret is not None:
                if self.vault.exists(secret_name):
                    self._best_effort(self.vault.set, secret_name, previous_secret)
                else:
                    self._best_effort(self.vault.add, secret_name, previous_secret)
            elif self.vault.exists(secret_name):
                self._best_effort(self.vault.remove, secret_name)

    @staticmethod
    def _best_effort(callback, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        try:
            callback(*args, **kwargs)
        except Exception:  # noqa: BLE001 - rollback must not hide the original error
            pass
