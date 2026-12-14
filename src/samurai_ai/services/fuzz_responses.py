"""Deterministic volatile-field normalization and response-cluster decisions."""

from __future__ import annotations

import json
import re
from typing import Any

from samurai_ai.domain.fuzzing import BaselineProfile, ResponseCluster, response_cluster
from samurai_ai.domain.traffic import TrafficPair

_VOLATILE_KEY = re.compile(
    r"(?i)(^|[_-])(timestamp|time|date|nonce|request[_-]?id|trace[_-]?id|"
    r"correlation[_-]?id|uuid|random|etag|csrf)([_-]|$)"
)
_UUID = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b"
)
_ISO_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_NONCE_TEXT = re.compile(
    r"(?i)(nonce|request[_-]?id|trace[_-]?id|csrf)([\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._-]+"
)


def build_baseline(
    first: TrafficPair, second: TrafficPair, first_latency: float, second_latency: float
) -> BaselineProfile:
    paths = _volatile_paths(first.response_body, second.response_body)
    first_body = normalize_body(first.response_body, paths)
    second_body = normalize_body(second.response_body, paths)
    first_cluster = response_cluster(first.status, first_body, first_latency)
    second_cluster = response_cluster(second.status, second_body, second_latency)
    normalized_equal = first_body == second_body
    return BaselineProfile(
        cluster=first_cluster,
        stable=(
            first.status == second.status
            and normalized_equal
            and first_cluster.structure_hash == second_cluster.structure_hash
            and "***REDACTED***" not in first_body
            and "***REDACTED***" not in second_body
        ),
        volatile=not normalized_equal,
        timing_stable=first_cluster.latency_bucket == second_cluster.latency_bucket,
        volatile_json_paths=paths,
        normalized_body=first_body[:65536],
    )


def normalize_body(body: str, paths: tuple[str, ...]) -> str:
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        text = _UUID.sub("<volatile>", body)
        text = _ISO_TIME.sub("<volatile>", text)
        return _NONCE_TEXT.sub(lambda match: match.group(1) + match.group(2) + "<volatile>", text)
    wanted = set(paths)
    normalized = _normalize_json(value, "", wanted)
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def classify_probe(
    baseline: BaselineProfile,
    pair: TrafficPair,
    latency_ms: float,
    *,
    soft_404: TrafficPair | None = None,
) -> tuple[ResponseCluster, str]:
    normalized = normalize_body(pair.response_body, baseline.volatile_json_paths)
    cluster = response_cluster(pair.status, normalized, latency_ms)
    if not baseline.stable:
        return cluster, ""
    if soft_404 is not None:
        control_body = normalize_body(soft_404.response_body, baseline.volatile_json_paths)
        if pair.status == soft_404.status and normalized == control_body:
            return cluster, ""
    if pair.status in (401, 403, 404, 429):
        return cluster, ""
    differences: list[str] = []
    if cluster.status != baseline.cluster.status:
        differences.append("status")
    if cluster.structure_hash != baseline.cluster.structure_hash:
        differences.append("structure")
    if cluster.content_hash != baseline.cluster.content_hash:
        differences.append("content")
    if cluster.size_bucket != baseline.cluster.size_bucket:
        differences.append("size")
    if cluster.latency_bucket != baseline.cluster.latency_bucket and baseline.timing_stable:
        differences.append("latency")
    return cluster, "+".join(differences)


def _volatile_paths(first: str, second: str) -> tuple[str, ...]:
    try:
        left = json.loads(first)
        right = json.loads(second)
    except json.JSONDecodeError:
        return ()
    paths: set[str] = set()

    def walk(a: Any, b: Any, path: str) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                child_path = f"{path}/{_escape(str(key))}"
                if _VOLATILE_KEY.search(str(key)):
                    paths.add(child_path)
                if key in a and key in b:
                    walk(a[key], b[key], child_path)
            return
        if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for index, (left_item, right_item) in enumerate(zip(a, b, strict=True)):
                walk(left_item, right_item, f"{path}/{index}")
            return
        if a != b and _volatile_value(a) and _volatile_value(b):
            paths.add(path)

    walk(left, right, "")
    return tuple(sorted(paths))


def _normalize_json(value: Any, path: str, paths: set[str]) -> Any:
    if path in paths:
        return "<volatile>"
    if isinstance(value, dict):
        return {
            str(key): _normalize_json(item, f"{path}/{_escape(str(key))}", paths)
            for key, item in sorted(value.items())
        }
    if isinstance(value, list):
        return [_normalize_json(item, f"{path}/{index}", paths) for index, item in enumerate(value)]
    return value


def _volatile_value(value: Any) -> bool:
    text = str(value)
    return bool(_UUID.fullmatch(text) or _ISO_TIME.fullmatch(text))


def _escape(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


__all__ = ["build_baseline", "classify_probe", "normalize_body"]
