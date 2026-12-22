"""Shared, theme-neutral presentation rules for operator-facing rows."""

from __future__ import annotations

from collections.abc import Iterable

from rich.cells import cell_len, set_cell_size

_STATUS = {
    "done": ("✓", "success"),
    "passed": ("✓", "success"),
    "completed": ("✓", "success"),
    "validated": ("✓", "success"),
    "running": ("▶", "warning"),
    "in-progress": ("▶", "warning"),
    "active": ("▶", "warning"),
    "blocked": ("×", "danger"),
    "failed": ("×", "danger"),
    "error": ("×", "danger"),
    "skipped": ("–", "text-dim"),
    "paused": ("Ⅱ", "warning"),
    "exhausted": ("✗", "danger"),
}


def fit_cell(value: str, width: int, *, align: str = "left") -> str:
    """Exact terminal-cell width, including Cyrillic and wide glyphs."""
    if width <= 0:
        return ""
    if cell_len(value) > width:
        value = set_cell_size(value, width - 1) + "…"
    padding = " " * max(0, width - cell_len(value))
    return padding + value if align == "right" else value + padding


def format_tokens(value: int) -> str:
    """Current window occupancy without rounding small readings down to 0k."""
    if value < 1_000:
        return str(value)
    return f"{value / 1_000:.1f}".removesuffix(".0") + "k"


def status_mark(status: str) -> tuple[str, str]:
    """One visual language for every task, hypothesis and worker row."""
    return _STATUS.get(status, ("○", "text-faint"))


def progress_bar(done: int, total: int, width: int = 12) -> str:
    filled = width if not total else round(done * width / total)
    return "█" * filled + "░" * (width - filled)


def tool_trend(statuses: Iterable[str], *, width: int = 16) -> str:
    """Chronological terminal outcomes, never a decorative/random sparkline."""
    recent = list(statuses)[-width:]
    if not recent:
        return ""
    marks = {
        "failed": "×",
        "error": "×",
        "completed": "█",
        "succeeded": "█",
    }
    return "".join(marks.get(status, "▁") for status in recent)
