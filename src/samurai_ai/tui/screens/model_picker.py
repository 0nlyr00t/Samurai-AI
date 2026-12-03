from collections.abc import Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, LoadingIndicator, OptionList, Static
from textual.widgets.option_list import Option

from samurai_ai.domain.models import ModelCapability, ModelDefinition
from samurai_ai.i18n import Translator

REASONING_LEVELS: tuple[str, ...] = ("off", "low", "medium", "high")
MODEL_BACK = ("__back__", "")


def _fuzzy_score(query: str, value: str) -> int | None:
    """Rank substrings first, then ordered subsequence matches."""
    query = query.casefold().strip()
    value = value.casefold()
    if not query:
        return 0
    direct = value.find(query)
    if direct >= 0:
        return direct
    position = 0
    for character in query:
        position = value.find(character, position)
        if position < 0:
            return None
        position += 1
    return 1000 + position - len(query)


class ModelPickerScreen(ModalScreen[tuple[str, str] | None]):
    """Searchable model picker with honest metadata and cancellable discovery."""

    BINDINGS = [Binding("/", "filter_models", "filter", priority=True)]

    CSS = """
    ModelPickerScreen {
        align: center middle;
    }
    #model-dialog {
        width: 84;
        max-width: 96%;
        max-height: 90%;
        height: auto;
        padding: 1 2;
        border: solid $accent-alt;
        background: $panel;
    }
    #model-title {
        text-style: bold;
        color: $accent;
        padding-bottom: 1;
    }
    #model-filter {
        height: 3;
        margin-bottom: 1;
    }
    #model-columns {
        height: 14;
    }
    .picker-column {
        width: 1fr;
        height: 100%;
    }
    .picker-label {
        color: $text-dim;
        padding-bottom: 1;
    }
    #model-hint {
        color: $text-dim;
        padding-top: 1;
    }
    #model-discovery-status, #model-filter-empty {
        color: $warning;
        padding-bottom: 1;
    }
    #model-metadata, #reasoning-note {
        color: $text-dim;
        height: auto;
        padding-top: 1;
    }
    #model-progress {
        height: 1;
        display: none;
    }
    #model-cancel {
        display: none;
        margin-bottom: 1;
    }
    """

    def __init__(
        self,
        translator: Translator,
        model_ids: list[str],
        current_model: str | None,
        current_reasoning: str,
        current_marker: str = "",
        reasoning_by_model: dict[str, str] | None = None,
        discovery_notice: str = "",
        *,
        provider_id: str = "",
        allow_back: bool = False,
        discovery_pending: bool = False,
        model_details: dict[str, ModelDefinition] | None = None,
        default_reasoning: str = "off",
        provider_family: str = "",
    ) -> None:
        super().__init__()
        self.translator = translator
        self.discovery_notice = discovery_notice
        self._all_model_ids = list(model_ids)
        self.model_ids = list(model_ids)
        self.model_details = model_details or {}
        self.current_marker = current_marker
        self.reasoning_by_model = reasoning_by_model or {}
        self.current_model = current_model
        self.current_reasoning = current_reasoning
        self.default_reasoning = default_reasoning
        self.provider_family = provider_family
        self.selected_model = current_model or (model_ids[0] if model_ids else "")
        self.selected_reasoning = current_reasoning
        self.provider_id = provider_id
        self.allow_back = allow_back
        self.discovery_pending = discovery_pending
        self.cancel_discovery: Callable[[], None] | None = None

    def _status_text(self) -> str:
        if self.discovery_pending:
            return self.translator.t("model.discovery-checking", provider=self.provider_id)
        return self.discovery_notice

    def compose(self) -> ComposeResult:
        with Vertical(id="model-dialog"):
            yield Static(self.translator.t("model.picker-title"), id="model-title")
            yield Static(self._status_text(), id="model-discovery-status")
            yield LoadingIndicator(id="model-progress")
            yield Button(self.translator.t("model.discovery-cancel"), id="model-cancel")
            yield Input(
                placeholder=self.translator.t("model.filter-placeholder"),
                id="model-filter",
            )
            yield Static("", id="model-filter-empty")
            with Horizontal(id="model-columns"):
                with Vertical(classes="picker-column"):
                    yield Static(self.translator.t("model.picker-models"), classes="picker-label")
                    yield OptionList(*self._model_options(), id="model-options")
                    yield Static("", id="model-metadata")
                with Vertical(classes="picker-column"):
                    yield Static(
                        self.translator.t("model.picker-reasoning"),
                        classes="picker-label",
                    )
                    yield OptionList(*self._reasoning_options(), id="reasoning-options")
                    yield Static(self._reasoning_note(), id="reasoning-note")
            hint_key = "model.picker-hint-back" if self.allow_back else "model.picker-hint"
            yield Static(self.translator.t(hint_key), id="model-hint")

    def _model_options(self) -> list[Option]:
        options: list[Option] = []
        for index, model_id in enumerate(self.model_ids):
            label = model_id
            if self.current_marker and model_id == self.current_model:
                label = f"{model_id}{self.current_marker}"
            options.append(Option(label, id=f"m{index}"))
        return options

    def _reasoning_options(self) -> list[Option]:
        off_key = (
            "model.reasoning-off-ollama"
            if self.provider_family == "ollama"
            else "model.reasoning-off"
        )
        return [
            Option(
                "{} — {}".format(
                    level,
                    self.translator.t(
                        off_key if level == "off" else f"model.reasoning-{level}"
                    ),
                ),
                id=f"r-{level}",
            )
            for level in REASONING_LEVELS
        ]

    def _reasoning_note(self) -> str:
        return self.translator.t("model.reasoning-default", level=self.default_reasoning)

    def _metadata_text(self) -> str:
        definition = self.model_details.get(self.selected_model)
        if definition is None:
            return self.translator.t("model.metadata-unknown")
        t = self.translator.t
        context = (
            f"{definition.context_limit // 1000}k"
            if definition.context_limit >= 1000
            else str(definition.context_limit)
        )
        capabilities = {
            name: t(
                "model.capability-yes"
                if capability in definition.capabilities
                else "model.capability-no"
            )
            for name, capability in (
                ("tools", ModelCapability.TOOLS),
                ("streaming", ModelCapability.STREAMING),
                ("vision", ModelCapability.VISION),
            )
        }
        if definition.price_known:
            price = (
                t("model.price-free")
                if definition.local
                else f"${definition.cost_input_per_m:.4g}/${definition.cost_output_per_m:.4g} / 1M"
            )
        else:
            price = t("model.price-unknown")
        return t(
            "model.metadata",
            context=context,
            tools=capabilities["tools"],
            streaming=capabilities["streaming"],
            vision=capabilities["vision"],
            locality=t("model.local" if definition.local else "model.cloud"),
            price=price,
        )

    def _update_metadata(self) -> None:
        if self.query("#model-metadata"):
            self.query_one("#model-metadata", Static).update(self._metadata_text())

    def _set_discovery_chrome(self) -> None:
        pending = self.discovery_pending
        self.query_one("#model-progress", LoadingIndicator).display = pending
        self.query_one("#model-cancel", Button).display = pending
        self.query_one("#model-options", OptionList).disabled = pending or not self.model_ids
        self.query_one("#reasoning-options", OptionList).disabled = pending

    def _apply_filter(self) -> None:
        query = self.query_one("#model-filter", Input).value if self.query("#model-filter") else ""
        ranked: list[tuple[int, int, str]] = []
        for original_index, model_id in enumerate(self._all_model_ids):
            definition = self.model_details.get(model_id)
            names = [model_id]
            if definition is not None and definition.display_name:
                names.append(definition.display_name)
            scores = [_fuzzy_score(query, name) for name in names]
            present = [score for score in scores if score is not None]
            if present:
                ranked.append((min(present), original_index, model_id))
        ranked.sort()
        self.model_ids = [model_id for _, _, model_id in ranked]
        if self.selected_model not in self.model_ids:
            self.selected_model = (
                self.current_model
                if self.current_model in self.model_ids
                else (self.model_ids[0] if self.model_ids else "")
            )
        if not self.query("#model-options"):
            return
        options = self.query_one("#model-options", OptionList)
        options.clear_options()
        options.add_options(self._model_options())
        if self.selected_model in self.model_ids:
            options.highlighted = self.model_ids.index(self.selected_model)
        self.query_one("#model-filter-empty", Static).update(
            self.translator.t("model.filter-empty")
            if query.strip() and not self.model_ids and not self.discovery_pending
            else ""
        )
        self._set_discovery_chrome()
        self._update_metadata()

    def on_resize(self, event) -> None:  # type: ignore[no-untyped-def]
        narrow = event.size.width < 76
        columns = self.query_one("#model-columns")
        columns.styles.layout = "vertical" if narrow else "horizontal"
        for column in self.query(".picker-column"):
            column.styles.height = "50%" if narrow else "100%"

    def on_mount(self) -> None:
        if not self.query("#model-options"):
            return
        self.query_one("#model-discovery-status", Static).update(self._status_text())
        self.query_one("#reasoning-note", Static).update(self._reasoning_note())
        self._apply_filter()
        reasoning = self.query_one("#reasoning-options", OptionList)
        reasoning.highlighted = REASONING_LEVELS.index(self.current_reasoning)
        if self.discovery_pending:
            self.query_one("#model-cancel", Button).focus()
        elif self.model_ids:
            self.query_one("#model-options", OptionList).focus()
        else:
            self.query_one("#model-filter", Input).focus()

    def apply_discovery(self, model_ids: list[str], notice: str = "") -> None:
        """Apply a result while mounted, including below a temporary overlay."""
        self._all_model_ids = list(model_ids)
        self.discovery_notice = notice
        self.discovery_pending = False
        if self.query("#model-discovery-status"):
            self.query_one("#model-discovery-status", Static).update(self._status_text())
        self._apply_filter()
        if self.model_ids and self.query("#model-options") and self.app.screen is self:
            self.query_one("#model-options", OptionList).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "model-filter":
            self._apply_filter()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "model-filter" and self.model_ids and not self.discovery_pending:
            self.query_one("#model-options", OptionList).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "model-options" and event.option is not None:
            index = event.option_list.highlighted
            if index is None or not 0 <= index < len(self.model_ids):
                return
            model_id = self.model_ids[index]
            changed = model_id != self.selected_model
            self.selected_model = model_id
            reasoning_list = self.query_one("#reasoning-options", OptionList)
            stored = self.reasoning_by_model.get(model_id)
            if changed and stored in REASONING_LEVELS and not reasoning_list.has_focus:
                self.selected_reasoning = stored
                reasoning_list.highlighted = REASONING_LEVELS.index(stored)
            self._update_metadata()
        elif event.option_list.id == "reasoning-options" and event.option is not None:
            index = event.option_list.highlighted
            if index is not None:
                self.selected_reasoning = REASONING_LEVELS[index]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if not self.discovery_pending and self.selected_model:
            self.dismiss((self.selected_model, self.selected_reasoning))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "model-cancel" and self.discovery_pending:
            self._cancel()

    def _cancel(self) -> None:
        if self.discovery_pending and self.cancel_discovery is not None:
            self.cancel_discovery()
        self.dismiss(MODEL_BACK if self.allow_back else None)

    def action_filter_models(self) -> None:
        field = self.query_one("#model-filter", Input)
        field.focus()
        field.cursor_position = len(field.value)

    def on_key(self, event) -> None:  # type: ignore[no-untyped-def]
        if event.key == "escape":
            event.stop()
            filter_input = self.query_one("#model-filter", Input)
            if filter_input.has_focus and filter_input.value:
                filter_input.value = ""
                self._apply_filter()
                if self.model_ids and not self.discovery_pending:
                    self.query_one("#model-options", OptionList).focus()
                return
            self._cancel()
