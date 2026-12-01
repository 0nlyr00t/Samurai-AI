"""The operator checklist: markdown plans from the answer land in TASKS.

The model does not always call ``update_todo`` — it often just prints a
numbered plan or a ``- [ ]`` checklist in prose. That text is the plan the
operator reads, so the TUI adopts it: the last list block of two or more
items becomes the turn checklist (the tool stays the stronger source and
locks the list for the rest of the turn).
"""

from __future__ import annotations

import re

#: One list item: `1. step`, `2) step`, `- [ ] step`, `- [x] step`, `* step`.
_ITEM_RE = re.compile(
    r"^\s*(?:\d{1,2}[.)]|[-*•])\s+(?:\[(?P<box>[ xX✓✔-])\]\s+)?(?P<title>\S.*)$"
)

#: A checklist never outgrows one screen — same cap the update_todo tool uses.
MAX_TODO_ITEMS = 8

_DONE_MARKS = frozenset(("x", "X", "✓", "✔"))


def parse_markdown_todo(text: str) -> list[tuple[str, str]]:
    """The last markdown list block of ≥2 items, as ``(title, status)`` rows.

    Checked boxes (``[x]``) come back ``done``, everything else ``pending``.
    Code fences never yield items — a quoted example is not a plan. Blank
    lines do not break a block; any other line does. The last block wins:
    when an answer carries both the plan and its updated copy, the fresher
    one is the truth.
    """
    blocks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    fenced = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
            if len(current) >= 2:
                blocks.append(current)
            current = []
            continue
        if fenced:
            continue
        match = _ITEM_RE.match(line)
        if match is not None:
            title = match.group("title").strip().strip("*").strip()
            if title:
                status = "done" if match.group("box") in _DONE_MARKS else "pending"
                current.append((title, status))
            continue
        if not line.strip():
            continue
        if len(current) >= 2:
            blocks.append(current)
        current = []
    if len(current) >= 2:
        blocks.append(current)
    return blocks[-1][:MAX_TODO_ITEMS] if blocks else []


def ordered_todo(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Open items first in their own order, finished ones sunk to the bottom."""
    return sorted(items, key=lambda item: item[1] == "done")
