"""Bounded evidence that a turn is going in circles, and why a turn ended.

The model has no clock and no memory of what it already tried: a third
`curl` against the same host looks exactly like the first. Nothing here
decides anything — the detector only names the repetition, the loop hands
it to the model and the operator, and the turn carries on.

The shape follows ARTEX's `detectStagnation` (agent/tools.go): count
repeats of one direction, and disarm the whole thing as soon as a finding
appears, because a direction that produced something is not stuck.
"""

from __future__ import annotations

import re
import shlex
from collections import Counter, deque
from enum import StrEnum

#: How many identical directions in the window count as a loop.
THRESHOLD = 3
#: The window a repeat is counted in; small so an old streak cannot fire.
WINDOW = 8

_UUID_TOKEN = re.compile(r"\{?[0-9a-f]{8}(?:-[0-9a-f]{4,})+\}?\Z", re.IGNORECASE)


class TerminalReason(StrEnum):
    """Why a turn stopped. Lives in the transcript as `chat.turn.end`.

    One value per operator story, because one ``blocked`` for six causes could
    not be acted on: "a limit ran out, resume it" is not "a human is needed" is
    not "it broke". See ``chat.frame-reason.*`` for how each reads.
    """

    COMPLETED = "completed"
    #: a limit ran out with work open — resumable, nothing to decide
    PARKED = "parked"
    #: a human decision the harness cannot take: approval, blocker, dead judge
    NEEDS_OPERATOR = "needs_operator"
    #: a human stopped it: ESC, a declined call
    HALTED = "halted"
    #: provider, guard or a collapsed run — the work itself broke
    FAILED = "failed"


def direction(command: str) -> str | None:
    """The shape of a command: binary plus its first non-flag argument.

    Flags are dropped, so `nmap -sV 10.0.0.1` and `nmap -p- 10.0.0.1` are the
    same direction while `curl` against two hosts is not.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if not tokens:
        return None
    binary = tokens[0].rsplit("/", 1)[-1].lower()
    rest = tokens[1:]
    if binary == "prlctl":
        # a guest-exec wrapper: the interesting command is the one it runs
        # remotely, and its uuid would otherwise be the same for every call — but
        # only a uuid-shaped token goes, not a remote command that happens to
        # carry dashes (`bash -c 'nmap -p- …'` is not a uuid)
        rest = [
            token
            for token in rest
            if token != "exec" and not _UUID_TOKEN.fullmatch(token.strip("'\""))
        ]
    plain = [token for token in rest if not token.startswith("-")]
    if not plain:
        return binary
    if binary == "prlctl":
        binary = plain[0].rsplit("/", 1)[-1].lower()
        plain = plain[1:]
        # `prlctl exec <uuid> id` leaves nothing behind the remote binary —
        # the direction is that binary alone, not a crash on plain[-1]
        if not plain:
            return binary
    # A flag value (`-p 443`) sits among the plain tokens too; a target usually
    # carries a dot, a slash or a colon, so prefer the first such token and only
    # fall back to the last plain one.
    target = next((token for token in plain if any(mark in token for mark in "./:")), plain[-1])
    lower = target.lower()
    # a URL carries many endpoints under one host; the last path-bearing token
    # is what makes /login and /checkout different places
    deeper = [token for token in plain if token != target and "://" in token]
    if deeper:
        return f"{binary} {lower} {deeper[-1].lower()}"
    return f"{binary} {lower}"


class Stagnation:
    """Counts repeats of the current direction and reports each streak once."""

    def __init__(self, threshold: int = THRESHOLD, window: int = WINDOW) -> None:
        self._window: deque[str] = deque(maxlen=window)
        self._reported: set[str] = set()
        self._threshold = threshold
        #: The direction that went stale since the loop last looked.
        self.last_stuck: str | None = None

    def record(self, command: str) -> str | None:
        """Feed one executed command; the direction when it just went stale."""
        shape = direction(command)
        if shape is None:
            return None
        return self.record_shape(shape)

    def record_shape(self, shape: str) -> str | None:
        """Feed a direction that is already normalised, e.g. an intent title."""
        self._window.append(shape)
        if shape in self._reported:
            return None
        if Counter(self._window)[shape] < self._threshold:
            return None
        self._reported.add(shape)
        return shape

    def finding_seen(self) -> None:
        """A finding disarms every streak: the direction did produce something."""
        self._reported.clear()

    def reset(self) -> None:
        self._window.clear()
        self._reported.clear()
