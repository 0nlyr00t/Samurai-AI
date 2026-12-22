"""Pure planning, request construction, and assessment for differential probes.

No function in this module performs network I/O or creates a finding. The three
request envelopes are inputs for the governed web-session execution boundary.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from samurai_ai.domain.differential import (
    ProbeAssessment,
    ProbeLocation,
    ProbeRequest,
    ProbeRequestRole,
    ProbeResponse,
    ProbeSignal,
    ProbeSpec,
)

MIN_TIMING_DELTA_MS = 1_000.0
TIMING_RATIO = 3.0
_CONTEXT_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")


def build_probe_requests(
    spec: ProbeSpec, *, session_id: str, auth_context: str = "default"
) -> tuple[ProbeRequest, ProbeRequest, ProbeRequest]:
    """Build three governed web-session params in baseline/control/mutation order."""
    _validate_context_name(session_id, "session_id")
    _validate_context_name(auth_context, "auth_context")
    baseline = _request_params(spec, session_id, auth_context, value=None)
    control = _request_params(spec, session_id, auth_context, value=spec.control_value)
    mutation = _request_params(spec, session_id, auth_context, value=spec.mutation_value)
    return (
        ProbeRequest(role=ProbeRequestRole.BASELINE, params=baseline),
        ProbeRequest(role=ProbeRequestRole.CONTROL, params=control),
        ProbeRequest(role=ProbeRequestRole.MUTATION, params=mutation),
    )


def assess_probe(
    baseline: ProbeResponse,
    control: ProbeResponse,
    mutation: ProbeResponse,
) -> ProbeAssessment:
    """Return a candidate signal only after baseline and control agree."""
    threshold = _timing_threshold(baseline, control)
    if not _stable_pair(baseline, control):
        return ProbeAssessment(
            signal=ProbeSignal.NONE,
            information_gain=0,
            summary=(
                "Inconclusive: unstable baseline/control responses; "
                "mutation is not assessed as a candidate."
            ),
        )

    dimensions: list[ProbeSignal] = []
    if mutation.status != baseline.status:
        dimensions.append(ProbeSignal.STATUS)
    if _content(mutation) != _content(baseline):
        dimensions.append(ProbeSignal.CONTENT)
    reference_ms = max(baseline.elapsed_ms, control.elapsed_ms)
    if mutation.elapsed_ms >= reference_ms + threshold:
        dimensions.append(ProbeSignal.TIMING)
    if not dimensions:
        return ProbeAssessment(
            signal=ProbeSignal.NONE,
            information_gain=0,
            summary="No significant differential signal; no candidate.",
        )

    signal = dimensions[0] if len(dimensions) == 1 else ProbeSignal.MIXED
    gain = 1 if signal is ProbeSignal.TIMING else min(3, len(dimensions) + 1)
    return ProbeAssessment(
        signal=signal,
        information_gain=gain,
        summary=(
            f"Candidate {signal.value} differential signal; not a finding. "
            "Repeat under controlled timing and scope before interpretation."
        ),
    )


def plan_probe(intent: object) -> ProbeSpec | None:
    """Plan only from explicit structured fields; never parse title/next_test prose."""
    target = _field(intent, "target")
    parameter = _field(intent, "parameter")
    mutation = _field(intent, "mutation")
    if not all(isinstance(value, str) and value.strip() for value in (target, parameter, mutation)):
        return None
    if _field(intent, "read_only", True) is not True:
        return None
    rationale = _field(intent, "next_test") or _field(intent, "title")
    if not isinstance(rationale, str) or not rationale.strip():
        return None
    control = _field(intent, "control_value", "")
    location = _field(intent, "location", ProbeLocation.QUERY)
    identity = json.dumps(
        [target, parameter, location, control, mutation],
        separators=(",", ":"),
        default=str,
    )
    return ProbeSpec(
        id=f"dp_{hashlib.sha256(identity.encode()).hexdigest()[:16]}",
        target=target,
        parameter=parameter,
        location=location,
        control_value=control,
        mutation_value=mutation,
        rationale=rationale,
        read_only=True,
    )


def _field(intent: object, name: str, default: Any = None) -> Any:
    if isinstance(intent, Mapping):
        return intent.get(name, default)
    return getattr(intent, name, default)


def _validate_context_name(value: str, field: str) -> None:
    if not _CONTEXT_NAME.fullmatch(value):
        raise ValueError(f"{field} must be a bounded web context slug")


def _request_params(
    spec: ProbeSpec, session_id: str, auth_context: str, *, value: str | None
) -> dict[str, Any]:
    method = "POST" if spec.location is ProbeLocation.BODY else "GET"
    params: dict[str, Any] = {
        "action": "request",
        "session_id": session_id,
        "auth_context": auth_context,
        "method": method,
        "url": spec.target,
        "headers": {},
        "body": "",
        "max_redirects": 0,
    }
    if value is None:
        return params
    if spec.location is ProbeLocation.QUERY:
        params["url"] = _query_url(spec.target, spec.parameter, value)
    elif spec.location is ProbeLocation.HEADER:
        params["headers"] = {spec.parameter: value}
    else:
        params["body"] = urlencode({spec.parameter: value})
        params["headers"] = {"Content-Type": "application/x-www-form-urlencoded"}
    return params


def _query_url(target: str, parameter: str, value: str) -> str:
    parsed = urlsplit(target)
    query = [
        (name, value if name == parameter else current)
        for name, current in parse_qsl(parsed.query, keep_blank_values=True)
    ]
    if not any(name == parameter for name, _ in query):
        query.append((parameter, value))
    return urlunsplit(parsed._replace(query=urlencode(query)))


def _content(response: ProbeResponse) -> tuple[bytes, str]:
    media_type = response.content_type.partition(";")[0].strip()
    return response.body, media_type


def _stable_pair(baseline: ProbeResponse, control: ProbeResponse) -> bool:
    if baseline.status != control.status or _content(baseline) != _content(control):
        return False
    threshold = _timing_threshold(baseline, control)
    return not (
        baseline.elapsed_ms >= control.elapsed_ms + threshold
        or control.elapsed_ms >= baseline.elapsed_ms + threshold
    )


def _timing_threshold(baseline: ProbeResponse, control: ProbeResponse) -> float:
    return max(MIN_TIMING_DELTA_MS, min(baseline.elapsed_ms, control.elapsed_ms) * TIMING_RATIO)


__all__ = [
    "MIN_TIMING_DELTA_MS",
    "TIMING_RATIO",
    "assess_probe",
    "build_probe_requests",
    "plan_probe",
]
