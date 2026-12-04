"""Startup Home: a terminal-native wordmark and width-aware composer metadata.

The presenter owns appearance only. Operation creation, trust and model routing
stay in the existing controllers, and every colour is resolved through the
active semantic theme.
"""

from __future__ import annotations

from collections.abc import Callable

from rich.style import Style
from rich.text import Text

Paint = Callable[[str], str | Style]

WIDE_WORDMARK = (
    " ██████╗  █████╗ ███╗   ███╗██╗   ██╗██████╗  █████╗ ██╗",
    "██╔════╝ ██╔══██╗████╗ ████║██║   ██║██╔══██╗██╔══██╗██║",
    "╚█████╗ ███████║██╔████╔██║██║   ██║██████╔╝███████║██║",
    " ╚═══██╗██╔══██║██║╚██╔╝██║██║   ██║██╔══██╗██╔══██║██║",
    "██████╔╝██║  ██║██║ ╚═╝ ██║╚██████╔╝██║  ██║██║  ██║██║",
    "╚═════╝ ╚═╝  ╚═╝╚═╝     ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝",
)
WIDE_MIN_WIDTH = 64
SHORT_MIN_HEIGHT = 12


def wordmark(*, width: int, height: int, ascii_only: bool, paint: Paint) -> Text:
    """The largest legible logo for this viewport, or nothing on short screens."""
    if height < SHORT_MIN_HEIGHT:
        return Text()
    if ascii_only:
        return Text("SAMURAI / AI", style=paint("bold accent"))
    if width >= WIDE_MIN_WIDTH:
        return Text("\n".join(WIDE_WORDMARK), style=paint("bold accent"))
    return Text("／SAMURAI AI", style=paint("bold accent"))


def startup_home(
    *,
    width: int,
    height: int,
    ascii_only: bool,
    version: str,
    cwd: str,
    note: str,
    paint: Paint,
) -> Text:
    """Compose the empty draft without putting a second banner in the journal."""
    content = Text()
    logo = wordmark(width=width, height=height, ascii_only=ascii_only, paint=paint)
    if logo:
        content.append_text(logo)
        content.append("\n\n")
    content.append("AI", style=paint("bold text"))
    content.append(f" · v{version}", style=paint("text-dim"))
    content.append("\n／ ", style=paint("accent"))
    content.append(cwd, style=paint("text-dim"))
    if note:
        content.append("\n\n")
        content.append(note, style=paint("text-faint"))
    return content


def _model_parts(model_id: str) -> tuple[str, str]:
    provider, separator, remainder = model_id.partition("/")
    if not separator:
        return model_id.split("@", 1)[0], ""
    return remainder.split("@", 1)[0], provider


def composer_metadata(
    *,
    width: int,
    model_id: str | None,
    reasoning: str,
    health: str,
    health_label: str,
    no_model_label: str,
    paint: Paint,
) -> Text:
    """Model facts beside submit; secondary fields disappear before the model."""
    if width <= 0:
        return Text()
    if model_id is None:
        result = Text("! ", style=paint("bold warning"))
        result.append(no_model_label, style=paint("warning"))
        result.append(" · /connect", style=paint("accent"))
        result.truncate(width, overflow="ellipsis")
        return result

    model, provider = _model_parts(model_id)
    token = {
        "healthy": "success",
        "checking": "warning",
        "unavailable": "danger",
    }.get(health, "text-dim")
    include_provider = width >= 72 and bool(provider)
    include_reasoning = width >= 52 and bool(reasoning and reasoning != "off")
    include_health = width >= 88 and bool(health_label)

    def assemble() -> Text:
        result = Text("● ", style=paint(token))
        result.append(model, style=paint("text"))
        if include_provider:
            result.append(f" · {provider}", style=paint("text-faint"))
        if include_reasoning:
            result.append(f" · {reasoning}", style=paint("text-dim"))
        if include_health:
            result.append(f" · {health_label}", style=paint(token))
        return result

    result = assemble()
    if result.cell_len <= width:
        return result
    if include_health:
        include_health = False
        result = assemble()
    if result.cell_len <= width:
        return result
    if include_provider:
        include_provider = False
        result = assemble()
    if result.cell_len <= width:
        return result
    if include_reasoning:
        include_reasoning = False
        result = assemble()
    result.truncate(width, overflow="ellipsis")
    return result


__all__ = [
    "WIDE_WORDMARK",
    "composer_metadata",
    "startup_home",
    "wordmark",
]
