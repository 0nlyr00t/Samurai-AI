"""Closed, bounded intelligence source adapters used only by research.lookup."""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from datetime import UTC, datetime
from typing import Literal, Protocol

from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    ToolExecutionError,
    ToolValidationError,
)
from samurai_ai.domain.research import (
    Citation,
    ResearchPolicy,
    ResearchRequest,
    ResearchSource,
    ResearchSourceResponse,
)
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.http import HttpEgressBroker


class IntelAdapter(Protocol):
    source: ResearchSource

    def fetch(self, request: ResearchRequest, policy: ResearchPolicy) -> ResearchSourceResponse:
        """Fetch a bounded source response without accepting a caller-provided URL."""
        ...


class HttpIntelAdapter:
    def __init__(self, source: ResearchSource) -> None:
        self.source = source

    def fetch(self, request: ResearchRequest, policy: ResearchPolicy) -> ResearchSourceResponse:
        target = _source_target(self.source, request.query)
        broker = HttpEgressBroker(ScopeContract(includes=(target.host,)))
        response = broker.fetch(
            target.url,
            method=target.method,
            body=target.body,
            headers=target.headers,
            max_bytes=policy.max_response_bytes,
        )
        if (
            self.source is ResearchSource.CVE
            and request.version
            and response.status == 200
            and not response.truncated
            and _empty_nvd(response.body)
        ):
            # NVD keyword text often has no exact version string; broaden once.
            response = broker.fetch(
                _source_target(self.source, request.product).url,
                max_bytes=policy.max_response_bytes,
            )
        if response.status == 429:
            raise ToolExecutionError(
                "research source rate limited the lookup",
                failure_class=FailureClass.RATE_LIMIT,
                external_outcome=ExternalOutcome.OBSERVED,
            )
        if response.status >= 400:
            failure = (
                FailureClass.AUTH
                if response.status in (401, 403)
                else FailureClass.TARGET_UNREACHABLE
            )
            raise ToolExecutionError(
                f"research source returned HTTP {response.status}",
                failure_class=failure,
                external_outcome=ExternalOutcome.OBSERVED,
            )
        if response.truncated:
            text = response.body.decode("utf-8", errors="replace") + "\n[response truncated]"
        else:
            text = response.body.decode("utf-8", errors="replace")
        if self.source is ResearchSource.KEV:
            text = _matching_kev(text, request.query)
        elif self.source is ResearchSource.CVE:
            text = _newest_cves(text)
        elif self.source is ResearchSource.EXPLOIT_DB:
            text = _matching_lines(text, request.query)
        text = text[:20000]
        digest = hashlib.sha256(response.body).hexdigest()
        retrieved = datetime.now(UTC)
        citation = Citation(
            request_id=request.id,
            source=self.source,
            url=response.url,
            retrieved_at=retrieved,
            content_hash=digest,
        )
        return ResearchSourceResponse(
            source=self.source,
            url=response.url,
            method=target.method,
            status=response.status,
            request_body=(target.body or b"").decode("utf-8", errors="replace")[:20000],
            retrieved_at=retrieved,
            content_hash=digest,
            text=text,
            citations=(citation,),
        )


class _SourceTarget:
    def __init__(
        self,
        host: str,
        url: str,
        *,
        method: Literal["GET", "POST"] = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.host = host
        self.url = url
        self.method = method
        self.body = body
        self.headers = headers


def _source_target(source: ResearchSource, query: str) -> _SourceTarget:
    encoded = urllib.parse.urlencode({"q": query})
    if source is ResearchSource.OSV:
        raise ToolValidationError(
            "OSV requires a typed package ecosystem or purl; banner lookup is not valid"
        )
    if source is ResearchSource.CVE:
        return _SourceTarget(
            "services.nvd.nist.gov",
            "https://services.nvd.nist.gov/rest/json/cves/2.0?keywordSearch="
            + urllib.parse.quote_plus(query),
        )
    if source is ResearchSource.GHSA:
        return _SourceTarget("github.com", "https://github.com/advisories?" + encoded)
    if source is ResearchSource.KEV:
        return _SourceTarget(
            "www.cisa.gov",
            "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
        )
    if source is ResearchSource.EXPLOIT_DB:
        return _SourceTarget(
            "www.exploit-db.com",
            "https://www.exploit-db.com/search?text=" + urllib.parse.quote_plus(query),
        )
    if source is ResearchSource.WEB:
        return _SourceTarget("html.duckduckgo.com", "https://html.duckduckgo.com/html/?" + encoded)
    raise ValueError(f"unsupported research source {source}")


def _empty_nvd(body: bytes) -> bool:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    return isinstance(payload, dict) and (
        payload.get("totalResults") == 0 or payload.get("vulnerabilities") == []
    )


def _newest_cves(text: str) -> str:
    try:
        payload = json.loads(text)
        vulnerabilities = payload.get("vulnerabilities")
    except (json.JSONDecodeError, AttributeError):
        return text
    if not isinstance(vulnerabilities, list):
        return text
    vulnerabilities.sort(
        key=lambda item: str(item.get("cve", {}).get("published") or "")
        if isinstance(item, dict)
        else "",
        reverse=True,
    )
    compact: list[dict[str, object]] = []
    for item in vulnerabilities[:8]:
        if not isinstance(item, dict) or not isinstance(item.get("cve"), dict):
            continue
        cve = item["cve"]
        descriptions = [
            {
                "lang": str(description.get("lang") or ""),
                "value": str(description.get("value") or "")[:1500],
            }
            for description in cve.get("descriptions") or []
            if isinstance(description, dict)
        ]
        compact.append(
            {
                "cve": {
                    "id": cve.get("id"),
                    "published": cve.get("published"),
                    "lastModified": cve.get("lastModified"),
                    "descriptions": descriptions,
                }
            }
        )
    return json.dumps(
        {"totalResults": payload.get("totalResults"), "vulnerabilities": compact}
    )


def _matching_kev(text: str, query: str) -> str:
    try:
        payload = json.loads(text)
        vulnerabilities = payload.get("vulnerabilities", [])
    except (json.JSONDecodeError, AttributeError) as exc:
        raise ToolExecutionError(
            "KEV response is not a JSON catalog",
            failure_class=FailureClass.PARSER,
            external_outcome=ExternalOutcome.OBSERVED,
        ) from exc
    if not isinstance(vulnerabilities, list):
        raise ToolExecutionError(
            "KEV catalog has no vulnerabilities list",
            failure_class=FailureClass.PARSER,
            external_outcome=ExternalOutcome.OBSERVED,
        )
    tokens = tuple(token.casefold() for token in query.split() if token)
    matches = [
        item
        for item in vulnerabilities[:10000]
        if all(token in json.dumps(item).casefold() for token in tokens)
    ]
    return json.dumps(matches[:200])[:20000]


def _matching_lines(text: str, query: str) -> str:
    tokens = tuple(token.casefold() for token in query.split() if token)
    lines = [
        line for line in text.splitlines() if all(token in line.casefold() for token in tokens)
    ]
    return "\n".join(lines[:200])[:20000]


def default_intel_adapters() -> dict[ResearchSource, IntelAdapter]:
    return {source: HttpIntelAdapter(source) for source in ResearchSource}


__all__ = ["HttpIntelAdapter", "IntelAdapter", "default_intel_adapters"]
