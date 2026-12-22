"""Compact, secret-free activity lines for the autonomous engine journal."""

from __future__ import annotations

from typing import Any

ACTIVITY_EVENT_TYPES = frozenset(
    {
        "exploration.engine.round",
        "intent.time.extended",
        "intent.time.cancel-requested",
        "agent.run.start",
        "agent.step",
        "model.route.selected",
        "model.call",
        "tool.run.queued",
        "tool.run.started",
        "tool.run.completed",
        "tool.run.failed",
        "tool.run.timeout",
        "tool.run.unknown",
    }
)


def activity_category(event_type: str) -> str:
    if event_type.startswith("tool.run."):
        return "tools"
    if event_type.startswith("model."):
        return "model"
    return "facts"


def activity_line(
    event_type: str,
    payload: dict[str, Any],
    *,
    intent_title: str = "",
) -> str:
    """One bounded operator-facing line, or an empty string for internal noise."""
    if event_type.startswith("intent.time."):
        action = str(payload.get("action") or "review")
        reason = str(payload.get("reason") or "")
        return f"time · {action} · {reason[:100]}"
    if event_type == "exploration.engine.round":
        progress = payload.get("progress") or {}
        if not isinstance(progress, dict):
            return ""
        return (
            f"engine · round {int(progress.get('round_number') or 0)} · "
            f"{progress.get('state') or 'active'} · "
            f"ready {int(progress.get('ready_count') or 0)} / "
            f"running {int(progress.get('running_count') or 0)}"
        )
    if event_type == "agent.run.start":
        title = intent_title or str(payload.get("task_id") or "work")
        return f"agent · {title[:100]}"
    if event_type == "agent.step":
        title = str(payload.get("title") or "")
        if not title:
            commands = payload.get("commands") or []
            if commands and isinstance(commands[0], dict):
                title = str(commands[0].get("tool_id") or commands[0].get("type") or "")
        if not title:
            return ""
        step = int(payload.get("step") or 0)
        return f"step {step} · {title[:100]}"
    if event_type in {"model.route.selected", "model.call"}:
        model = str(payload.get("model_id") or "").split("/")[-1].split("@")[0]
        if event_type == "model.route.selected":
            candidates = payload.get("candidates") or []
            if not model and candidates:
                model = str(candidates[0]).split("/")[-1].split("@")[0]
            kind = str(payload.get("task_kind") or "call")
            return f"model · {model} · {kind}"
        latency = int(payload.get("latency_ms") or 0)
        return f"model · {model} · {latency} ms"
    if event_type.startswith("tool.run."):
        tool = str(payload.get("tool_id") or "")
        if not tool:
            return ""
        state = event_type.removeprefix("tool.run.")
        return f"tool · {tool} · {state}"
    return ""
