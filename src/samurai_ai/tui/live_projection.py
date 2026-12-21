"""Canonical live-answer projection outside the bounded UI queue.

A worker thread updates the full partial text, latest tool states and a
monotonic revision under a lock.  The UI drains immutable snapshots at a
bounded rate; hidden runtimes keep only the revision/overflow marker, never a
delta per token.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

#: dirty revisions kept before the suspended journal must resync
LIVE_UI_PENDING_LIMIT = 32
#: UI streaming flush interval (<= 20 Hz with a small margin for final flush)
LIVE_FLUSH_INTERVAL = 0.06
#: maximum live tool-state entries retained for the current turn
MAX_LIVE_TOOL_STATES = 32


@dataclass(frozen=True)
class LiveToolState:
    block_id: str
    revision: int
    title: str
    body: tuple[str, ...]
    body_style: str = ""
    run_id: str | None = None
    failed: bool = False
    artifact_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveSnapshot:
    operation_id: str
    block_id: str
    generation: int
    revision: int
    text: str
    tool_states: tuple[LiveToolState, ...] = ()
    finalized: bool = False
    finalized_revision: int = 0
    overflowed: bool = False
    pending_revisions: int = 0
    last_token_at: float | None = None


@dataclass
class LiveProjection:
    """Thread-safe canonical projection of one live answer block."""

    operation_id: str
    block_id: str
    generation: int
    pending_limit: int = LIVE_UI_PENDING_LIMIT
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _text: str = ""
    _revision: int = 0
    _delivered_revision: int = 0
    _pending_revisions: int = 0
    _overflowed: bool = False
    _finalized: bool = False
    _finalized_revision: int = 0
    _tool_states: dict[str, LiveToolState] = field(default_factory=dict)
    _last_token_at: float | None = None

    def _snapshot_locked(self) -> LiveSnapshot:
        return LiveSnapshot(
            operation_id=self.operation_id,
            block_id=self.block_id,
            generation=self.generation,
            revision=self._revision,
            text=self._text,
            tool_states=tuple(self._tool_states.values()),
            finalized=self._finalized,
            finalized_revision=self._finalized_revision,
            overflowed=self._overflowed,
            pending_revisions=self._pending_revisions,
            last_token_at=self._last_token_at,
        )

    def snapshot(self) -> LiveSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _bump_locked(self) -> None:
        self._revision += 1
        self._pending_revisions = min(self.pending_limit + 1, self._pending_revisions + 1)
        if self._pending_revisions > self.pending_limit:
            self._overflowed = True

    def append_token(self, token: str) -> LiveSnapshot:
        with self._lock:
            if self._finalized:
                return self._snapshot_locked()
            self._text += token
            self._last_token_at = time.perf_counter()
            self._bump_locked()
            return self._snapshot_locked()

    def reset(self) -> LiveSnapshot:
        with self._lock:
            if self._finalized:
                return self._snapshot_locked()
            self._text = ""
            self._last_token_at = time.perf_counter()
            self._bump_locked()
            return self._snapshot_locked()

    def update_tool_state(
        self,
        block_id: str,
        title: str,
        body: tuple[str, ...] | list[str],
        *,
        body_style: str = "",
        run_id: str | None = None,
        failed: bool = False,
        artifact_ids: tuple[str, ...] = (),
    ) -> LiveSnapshot:
        with self._lock:
            if self._finalized:
                return self._snapshot_locked()
            self._bump_locked()
            state = LiveToolState(
                block_id=block_id,
                revision=self._revision,
                title=title,
                body=tuple(body),
                body_style=body_style,
                run_id=run_id,
                failed=failed,
                artifact_ids=tuple(artifact_ids),
            )
            if block_id in self._tool_states:
                del self._tool_states[block_id]
            self._tool_states[block_id] = state
            while len(self._tool_states) > MAX_LIVE_TOOL_STATES:
                oldest = next(iter(self._tool_states))
                del self._tool_states[oldest]
            return self._snapshot_locked()

    def finalize(self, final_text: str | None = None) -> LiveSnapshot:
        with self._lock:
            if self._finalized:
                return self._snapshot_locked()
            if final_text is not None:
                self._text = final_text
            self._bump_locked()
            self._finalized = True
            self._finalized_revision = self._revision
            return self._snapshot_locked()

    def acknowledge(self, snapshot: LiveSnapshot) -> None:
        """Confirm a snapshot reached the UI and release its dirty marker."""
        with self._lock:
            if snapshot.generation != self.generation:
                return
            if snapshot.revision < self._delivered_revision:
                return
            self._delivered_revision = snapshot.revision
            if snapshot.revision >= self._revision:
                self._pending_revisions = 0
                self._overflowed = False
                return
            remaining = self._revision - snapshot.revision
            self._pending_revisions = min(self.pending_limit + 1, remaining)
            self._overflowed = self._pending_revisions > self.pending_limit

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def finalized(self) -> bool:
        with self._lock:
            return self._finalized

    @property
    def pending_revisions(self) -> int:
        with self._lock:
            return self._pending_revisions

    @property
    def overflowed(self) -> bool:
        with self._lock:
            return self._overflowed


__all__ = [
    "LIVE_FLUSH_INTERVAL",
    "LIVE_UI_PENDING_LIMIT",
    "MAX_LIVE_TOOL_STATES",
    "LiveProjection",
    "LiveSnapshot",
    "LiveToolState",
]
