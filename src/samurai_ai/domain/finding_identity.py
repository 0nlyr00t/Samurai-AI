"""Canonical finding identity shared by creation, playbooks and swarm merge."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.kernel import Artifact, Finding

_WHITESPACE = re.compile(r"\s+")


def _text(value: str) -> str:
    return _WHITESPACE.sub(" ", value.strip().lower())


def _asset(value: str) -> str:
    normalized = _text(value)
    parts = urlsplit(normalized)
    if not parts.scheme or not parts.netloc:
        return normalized.rstrip("/")
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = 443 if parts.scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme, netloc, path, parts.query, ""))


def evidence_identity_hash(artifacts: Iterable[Artifact]) -> str:
    """Immutable evidence content, independent of artifact IDs and ordering."""
    digests = sorted({artifact.sha256 for artifact in artifacts})
    if not digests:
        return ""
    return hashlib.sha256("\n".join(digests).encode("utf-8")).hexdigest()


class FindingIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    asset: str = Field(default="", max_length=2048)
    parameter: str = Field(default="", max_length=512)
    root_cause: str = Field(default="", max_length=512)
    actor: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=256)
    summary: str = Field(default="", max_length=4096)
    evidence_hash: str = Field(default="", max_length=64)

    @property
    def structured(self) -> bool:
        return bool(self.asset.strip() and self.root_cause.strip())

    @property
    def key(self) -> str:
        components: tuple[str, ...]
        if self.structured:
            # Title and evidence are deliberately excluded: two runs can describe
            # and prove the same asset/parameter/root-cause/actor issue differently.
            components = (
                "structured-v1",
                _asset(self.asset),
                _text(self.parameter),
                _text(self.root_cause),
                _text(self.actor),
            )
        else:
            # Legacy/agent rows often lack structured metadata. Do not merge them
            # by title alone: summary and immutable evidence must also agree.
            if not all((self.title.strip(), self.summary.strip(), self.evidence_hash)):
                return ""
            components = (
                "fallback-v1",
                _text(self.title),
                _text(self.summary),
                self.evidence_hash,
            )
        raw = json.dumps(components, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def from_finding(cls, finding: Finding) -> FindingIdentity:
        evidence_hash = finding.evidence_hash
        if not evidence_hash and finding.evidence_ids:
            # Legacy rows have no artifact digest snapshot. IDs are a conservative
            # fallback: they avoid title-only merges without inventing content proof.
            evidence_hash = hashlib.sha256(
                "\n".join(sorted(finding.evidence_ids)).encode("utf-8")
            ).hexdigest()
        return cls(
            asset=finding.asset,
            parameter=finding.parameter,
            root_cause=finding.root_cause,
            actor=finding.actor,
            title=finding.title,
            summary=finding.summary,
            evidence_hash=evidence_hash,
        )


def finding_dedup_key(finding: Finding) -> str:
    return finding.dedup_key or FindingIdentity.from_finding(finding).key


__all__ = ["FindingIdentity", "evidence_identity_hash", "finding_dedup_key"]
