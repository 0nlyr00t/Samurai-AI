"""Pure prioritization of the one existing object that needs operator attention."""

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class NextAction:
    kind: str
    ref: str
    title: str


_PRIORITY = ("approval", "blocker", "validation", "gate", "intent", "todo")


def choose_next_action(candidates: Iterable[NextAction]) -> NextAction | None:
    """Stable priority, then insertion order; choosing never executes anything."""
    chosen = min(
        enumerate(candidates),
        key=lambda item: (
            _PRIORITY.index(item[1].kind) if item[1].kind in _PRIORITY else len(_PRIORITY),
            item[0],
        ),
        default=None,
    )
    return chosen[1] if chosen is not None else None
