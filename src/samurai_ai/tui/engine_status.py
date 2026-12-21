"""Read-only presentation of persisted exploration-engine status.

The values come from ``operation_exploration`` and ``planning_progress``; this
module only formats them for the Status views and never calls a master,
provider or heartbeat.
"""

from __future__ import annotations

from datetime import UTC, datetime

from samurai_ai.domain.exploration import ExplorationWriter, PlanningProgress
from samurai_ai.i18n import Translator

_REASON_LIMIT = 56


def _utc_text(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")


_REASON_KEYS = {
    "master proposed or admitted work": "engine.reason.dispatched",
    "waiting for blocking prerequisites": "engine.reason.waiting",
    "no actionable master decision": "engine.reason.no-action",
    "master returned no actionable work": "engine.reason.empty",
}


def _localized_reason(translator: Translator, reason: str) -> str:
    text = " ".join(reason.split())
    key = _REASON_KEYS.get(text)
    if key is None:
        return text
    translated = translator.t(key)
    return translated if translated != key else text


def _compact_reason(reason: str) -> str:
    text = " ".join(reason.split())
    if len(text) <= _REASON_LIMIT:
        return text
    return text[: _REASON_LIMIT - 1] + "…"


def engine_status_lines(
    translator: Translator,
    writer: ExplorationWriter,
    progress: PlanningProgress | None,
) -> list[str]:
    """Full Inspector/``/status`` lines: mode, state, reason, next wake, counts."""
    lines = [
        translator.t(
            "engine.mode",
            mode=writer.exploration_mode.value,
            scheduler=writer.scheduler_mode.value,
            epoch=writer.writer_epoch,
        )
    ]
    if progress is None:
        lines.append(translator.t("engine.no-progress"))
        return lines
    lines.append(translator.t("engine.state", state=progress.state.value))
    lines.append(
        translator.t(
            "engine.reason",
            reason=_localized_reason(translator, progress.reason.strip()) or "—",
        )
    )
    lines.append(
        translator.t("engine.next-wake", when=_utc_text(progress.next_wake_at))
    )
    lines.append(
        translator.t(
            "engine.counts",
            ready=progress.ready_count,
            running=progress.running_count,
            failures=progress.failure_count,
            round=progress.round_number,
        )
    )
    lines.append(
        translator.t(
            "engine.goals",
            goals=len(progress.open_goal_ids),
            gaps=len(progress.coverage_gap_ids),
            prerequisites=len(progress.prerequisite_ids),
        )
    )
    if progress.round_owner:
        lines.append(
            translator.t(
                "engine.lease",
                owner=progress.round_owner,
                lease=_utc_text(progress.round_lease_expires_at),
            )
        )
    if progress.last_result is not None:
        lines.append(
            translator.t("engine.result", result=progress.last_result.value)
        )
    lines.append(
        translator.t(
            "engine.updated",
            when=_utc_text(progress.updated_at),
            version=progress.version,
            fingerprint=progress.fingerprint[:12] or "—",
        )
    )
    return lines


def engine_bar_text(translator: Translator, progress: PlanningProgress | None) -> str:
    """One compact status-bar segment: state, next wake and a short reason."""
    if progress is None:
        return ""
    wake = ""
    if progress.next_wake_at is not None:
        when = progress.next_wake_at
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        utc_when = when.astimezone(UTC)
        # Same-day wakes stay compact; a future date must not read as overdue.
        if utc_when.date() == datetime.now(UTC).date():
            stamp = utc_when.strftime("%H:%M:%SZ")
        else:
            stamp = utc_when.strftime("%Y-%m-%d %H:%MZ")
        wake = translator.t("engine.bar-wake", when=stamp)
    reason = ""
    compact = _compact_reason(_localized_reason(translator, progress.reason))
    if compact:
        reason = translator.t("engine.bar-reason", reason=compact)
    return translator.t(
        "engine.bar", state=progress.state.value, wake=wake, reason=reason
    )


__all__ = ["engine_bar_text", "engine_status_lines"]
