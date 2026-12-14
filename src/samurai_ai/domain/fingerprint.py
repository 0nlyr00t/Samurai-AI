"""Stable, content-only fingerprints for compatible benchmark comparisons."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def config_fingerprint(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = ["config_fingerprint"]
