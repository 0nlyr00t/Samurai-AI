"""Pure deadline assessment and evidence-gated review extensions."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from math import ceil

from samurai_ai.domain.graph import GraphNode
from samurai_ai.domain.scheduling import HypothesisBudget
from samurai_ai.domain.time_governance import (
    IntentTimeAssessment,
    TimeAssessment,
    TimePolicy,
    TimeSignals,
    TimeState,
)


def _seconds_until(deadline: datetime, now: datetime) -> int:
    return max(0, ceil((deadline - now).total_seconds()))


class TimeGovernor:
    """Evaluates clocks without sleeping, scheduling or executing any work."""

    @staticmethod
    def assess(
        policy: TimePolicy,
        signals: TimeSignals,
        now: datetime,
        hard_seconds: int | None,
    ) -> TimeAssessment:
        review_started_at = signals.review_started_at or signals.started
        review_deadline = review_started_at + timedelta(seconds=policy.review_seconds)
        seconds_to_review = _seconds_until(review_deadline, now)
        seconds_to_hard = None
        if hard_seconds is not None:
            hard_deadline = signals.started + timedelta(seconds=hard_seconds)
            seconds_to_hard = _seconds_until(hard_deadline, now)
            if seconds_to_hard == 0:
                return TimeAssessment(
                    state=TimeState.EXPIRED,
                    seconds_to_review=seconds_to_review,
                    seconds_to_hard=0,
                    reason="hard deadline reached",
                )

        if seconds_to_review == 0:
            return TimeAssessment(
                state=TimeState.REVIEW,
                seconds_to_review=0,
                seconds_to_hard=seconds_to_hard,
                reason="review interval reached",
            )

        if policy.idle_seconds is not None:
            last_activity = signals.last_activity or signals.started
            idle_deadline = last_activity + timedelta(seconds=policy.idle_seconds)
            if _seconds_until(idle_deadline, now) == 0:
                return TimeAssessment(
                    state=TimeState.IDLE,
                    seconds_to_review=seconds_to_review,
                    seconds_to_hard=seconds_to_hard,
                    reason="idle interval reached without meaningful activity",
                )

        return TimeAssessment(
            state=TimeState.ACTIVE,
            seconds_to_review=seconds_to_review,
            seconds_to_hard=seconds_to_hard,
            reason="review and idle deadlines not reached",
        )

    @staticmethod
    def extend(
        policy: TimePolicy,
        signals: TimeSignals,
        now: datetime,
        reason: str,
        evidence_ids: Sequence[str],
    ) -> TimeSignals:
        """Start a new review window only for evidenced, newly progressed work."""
        if not reason.strip():
            raise ValueError("extension reason is required")
        if not evidence_ids or any(not evidence_id.strip() for evidence_id in evidence_ids):
            raise ValueError("extension requires evidence")
        review_started_at = signals.review_started_at or signals.started
        if signals.last_progress is None or signals.last_progress <= review_started_at:
            raise ValueError("extension requires new progress in the current review window")
        if signals.extensions_used >= policy.max_extensions:
            raise ValueError("maximum extensions reached")

        return signals.model_copy(
            update={
                "extensions_used": signals.extensions_used + 1,
                "review_started_at": now,
            }
        )


    @staticmethod
    def signals_for(intent: GraphNode, events: Sequence[object]) -> TimeSignals:
        """Build clocks from the durable event history of one intent."""
        payload = intent.payload
        started = _timestamp(payload.get("budget_started_at")) or intent.created_at
        heartbeat = activity = progress = None
        for event in events:
            event_type = str(getattr(event, "event_type", ""))
            event_payload = getattr(event, "payload", {})
            if not isinstance(event_payload, dict):
                continue
            if str(event_payload.get("intent_id") or "") != intent.id:
                continue
            created = getattr(event, "created_at", None)
            if not isinstance(created, datetime):
                continue
            if event_type == "graph.intent.heartbeat":
                heartbeat = created if heartbeat is None else max(heartbeat, created)
            if event_type.startswith(("tool.run.", "model.", "agent.step")):
                activity = created if activity is None else max(activity, created)
            if event_type in {
                "graph.intent.checkpoint",
                "graph.fact.recorded",
                "finding.validated",
                "artifact.registered",
            }:
                progress = created if progress is None else max(progress, created)
        return TimeSignals(
            started=started,
            last_heartbeat=heartbeat,
            last_activity=activity,
            last_progress=progress,
            extensions_used=int(str(payload.get("time_extensions_used") or 0)),
            review_started_at=_timestamp(payload.get("time_review_started_at")),
        )

    @classmethod
    def assess_intent(
        cls, intent: GraphNode, events: Sequence[object], now: datetime
    ) -> IntentTimeAssessment:
        budget = HypothesisBudget.from_payload(intent.payload)
        signals = cls.signals_for(intent, events)
        policy = TimePolicy(
            review_seconds=max(1, round(budget.review_seconds)),
            idle_seconds=(
                max(1, round(budget.idle_seconds)) if budget.idle_seconds is not None else None
            ),
            max_extensions=budget.max_extensions,
        )
        return IntentTimeAssessment(
            intent_id=intent.id,
            assessment=cls.assess(
                policy,
                signals,
                now,
                # max_seconds > 0, therefore ceil() already guarantees >= 1.
                hard_seconds=ceil(budget.max_seconds),
            ),
        )


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


__all__ = ["TimeGovernor"]
