"""Observation-driven research queue with governed, cached source lookups."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime

from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    PromptInjectionScanner,
    ToolExecutionError,
)
from samurai_ai.domain.observations import Observation, ObservationKind
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.research import (
    ResearchDraft,
    ResearchPolicy,
    ResearchRequest,
    ResearchResult,
    ResearchSource,
    ResearchSourceResponse,
    ResearchStatus,
    cache_is_fresh,
)
from samurai_ai.execution.intel import IntelAdapter, default_intel_adapters
from samurai_ai.services.observations import technology_observations
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.research import ResearchRepository

_IDENTIFIER = re.compile(
    r"\b(?:CVE-\d{4}-\d{4,7}|GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4})\b", re.I
)
_FIELD = re.compile(r"(?:^|\s)(product|version)=([^\s]+)")


class ResearcherService:
    def __init__(
        self,
        operations: OperationService,
        repository: ResearchRepository,
        *,
        adapters: dict[ResearchSource, IntelAdapter] | None = None,
        policy: ResearchPolicy | None = None,
        scanner: PromptInjectionScanner | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.operations = operations
        self.repository = repository
        self.adapters = adapters if adapters is not None else default_intel_adapters()
        self.policy = policy or ResearchPolicy()
        self.scanner = scanner or PromptInjectionScanner()
        self.clock = clock or (lambda: datetime.now(UTC))

    def on_observation(self, observation: Observation) -> ResearchRequest | None:
        """Commit a bounded queue entry; never perform lookup or model work here."""
        if observation.kind not in (ObservationKind.SERVICE, ObservationKind.VERSION):
            return None
        product, version = _product_version(observation.value)
        if not product:
            return None
        product, product_warnings = self.scanner.sanitize(product[:200])
        version, version_warnings = self.scanner.sanitize(version[:200])
        product = product[:200]
        version = version[:200]
        confidence = observation.confidence if version else min(observation.confidence, 0.4)
        fingerprint = hashlib.sha256(
            json.dumps(
                {"product": product.strip().casefold(), "version": version.strip().casefold()},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        existing = self.repository.get_by_fingerprint(observation.operation_id, fingerprint)
        if existing is not None:
            self._event(
                observation.operation_id,
                "research.duplicate",
                existing.id,
                observation.id,
                existing.status,
            )
            return existing
        over_budget = self.repository.count(observation.operation_id) >= self.policy.queue_budget
        request = ResearchRequest(
            operation_id=observation.operation_id,
            observation_id=observation.id,
            fingerprint=fingerprint,
            product=product.strip(),
            version=version.strip(),
            confidence=confidence,
            asset_refs=observation.asset_refs,
            status=ResearchStatus.BLOCKED if over_budget else ResearchStatus.PENDING,
            reason="research queue budget exhausted" if over_budget else "",
        )
        persisted, _ = self.repository.enqueue(request)
        self._event(
            observation.operation_id,
            "research.queued",
            persisted.id,
            observation.id,
            persisted.status,
            warnings=(*product_warnings, *version_warnings),
        )
        return persisted

    def backfill(self, observations: list[Observation]) -> None:
        """Recover research leads already stored as generic shell output."""
        for observation in observations:
            if observation.kind is not ObservationKind.GENERIC:
                continue
            for draft in technology_observations(observation.value, observation):
                self.on_observation(
                    observation.model_copy(
                        update={
                            "kind": draft.kind,
                            "value": draft.value,
                            "confidence": draft.confidence,
                            "parser_version": draft.parser_version,
                        }
                    )
                )

    def lookup(
        self, operation_id: str, request_id: str, *, source: ResearchSource | None = None
    ) -> ResearchResult:
        request = self.repository.get(operation_id, request_id)
        if request is None:
            raise ValueError("research request is missing or belongs to another operation")
        selected = source or ResearchSource.CVE
        operation = self.operations.get(operation_id)
        cached = self.repository.cache_get(operation_id, request.fingerprint, selected)
        if (
            request.status is ResearchStatus.BLOCKED
            and request.reason == "research queue budget exhausted"
        ):
            return self._finish(request, selected, ResearchStatus.BLOCKED, reason=request.reason)
        if selected not in self.policy.allowed_sources:
            return self._finish(
                request,
                selected,
                ResearchStatus.BLOCKED,
                reason="source is denied by OPSEC policy",
                failure_class=FailureClass.POLICY,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
        if cached is not None and cache_is_fresh(cached, self.policy, now=self.clock()):
            return self._finish(
                request,
                selected,
                ResearchStatus.COMPLETED,
                response=cached,
                cache_hit=True,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
        if operation.offline:
            return self._finish(
                request,
                selected,
                ResearchStatus.STALE if cached is not None else ResearchStatus.BLOCKED,
                response=cached,
                cache_hit=cached is not None,
                reason="offline operation permits fresh local cache only",
                failure_class=FailureClass.POLICY,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
        adapter = self.adapters.get(selected)
        if adapter is None:
            return self._finish(
                request,
                selected,
                ResearchStatus.STALE if cached is not None else ResearchStatus.BLOCKED,
                response=cached,
                cache_hit=cached is not None,
                reason="research source is unavailable",
                failure_class=FailureClass.TOOL_MISSING,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
        try:
            response = adapter.fetch(request, self.policy)
            if response.source is not selected or any(
                citation.request_id != request.id or citation.source is not selected
                for citation in response.citations
            ):
                raise ToolExecutionError(
                    "research adapter returned inconsistent citations",
                    failure_class=FailureClass.PARSER,
                    external_outcome=ExternalOutcome.OBSERVED,
                )
            sanitized, warnings = self.scanner.sanitize(response.text)
            response = response.model_copy(update={"text": sanitized[:20000]})
        except ToolExecutionError as exc:
            return self._finish(
                request,
                selected,
                ResearchStatus.STALE if cached is not None else ResearchStatus.BLOCKED,
                response=cached,
                cache_hit=cached is not None,
                reason=f"source lookup failed: {exc.failure_class.value}",
                failure_class=exc.failure_class,
                external_outcome=exc.external_outcome,
            )
        self.repository.cache_put(operation_id, request.fingerprint, response)
        if "[response truncated]" in response.text:
            warnings = (*warnings, "source-truncated")
        return self._finish(
            request,
            selected,
            ResearchStatus.COMPLETED,
            response=response,
            warnings=warnings,
        )

    def _finish(
        self,
        request: ResearchRequest,
        source: ResearchSource,
        status: ResearchStatus,
        *,
        response: ResearchSourceResponse | None = None,
        cache_hit: bool = False,
        warnings: tuple[str, ...] = (),
        reason: str = "",
        failure_class: FailureClass | None = None,
        external_outcome: ExternalOutcome = ExternalOutcome.OBSERVED,
    ) -> ResearchResult:
        citations = response.citations if response is not None else ()
        drafts = _drafts(request, response) if response is not None else ()
        result = ResearchResult(
            request_id=request.id,
            source=source,
            status=status,
            cache_hit=cache_hit,
            drafts=drafts,
            citations=citations,
            warnings=warnings,
            reason=reason,
            response=response,
            failure_class=failure_class,
            external_outcome=external_outcome,
        )
        self.repository.set_status(request.operation_id, request.id, status, reason)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=request.operation_id,
                event_type=f"research.{status.value}",
                payload={
                    "request_id": request.id,
                    "observation_id": request.observation_id,
                    "source": source.value,
                    "cache_hit": cache_hit,
                    "citation_ids": [citation.id for citation in citations],
                    "draft_count": len(drafts),
                    "warnings": list(warnings),
                    "reason": reason,
                },
            )
        )
        return result

    def _event(
        self,
        operation_id: str,
        event_type: str,
        request_id: str,
        observation_id: str,
        status: ResearchStatus,
        *,
        warnings: tuple[str, ...] = (),
    ) -> None:
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type=event_type,
                payload={
                    "request_id": request_id,
                    "observation_id": observation_id,
                    "status": status.value,
                    "warnings": list(warnings),
                },
            )
        )


def _product_version(value: str) -> tuple[str, str]:
    fields = dict(_FIELD.findall(value))
    product = fields.get("product", "")
    version = fields.get("version", "")
    if product:
        return product, version
    technology = value.partition("technology=")[2].strip()
    if not technology:
        return "", ""
    match = re.fullmatch(r"(.+?)[/ ]([0-9][A-Za-z0-9._-]*)", technology)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return technology, ""


def _nvd_metadata(text: str) -> dict[str, tuple[str, str]]:
    try:
        payload = json.loads(text)
        vulnerabilities = payload.get("vulnerabilities", [])
    except (json.JSONDecodeError, AttributeError):
        return {}
    metadata: dict[str, tuple[str, str]] = {}
    for item in vulnerabilities:
        if not isinstance(item, dict) or not isinstance(item.get("cve"), dict):
            continue
        cve = item["cve"]
        identifier = str(cve.get("id") or "").upper()
        descriptions = cve.get("descriptions") or []
        english = next(
            (
                str(description.get("value") or "")
                for description in descriptions
                if isinstance(description, dict) and description.get("lang") == "en"
            ),
            "",
        )
        if identifier:
            metadata[identifier] = (str(cve.get("published") or ""), english[:1200])
    return metadata


def _drafts(
    request: ResearchRequest, response: ResearchSourceResponse
) -> tuple[ResearchDraft, ...]:
    nvd_metadata = _nvd_metadata(response.text)
    identifiers = tuple(
        dict.fromkeys(match.group(0).upper() for match in _IDENTIFIER.finditer(response.text))
    )
    if identifiers:
        return tuple(
            ResearchDraft(
                kind="hypothesis",
                title=f"Investigate {identifier} for {request.product}"[:300],
                detail=(
                    (
                        f"published={nvd_metadata[identifier][0]}\n"
                        f"{nvd_metadata[identifier][1]}\n"
                        if identifier in nvd_metadata
                        else ""
                    )
                    + f"Source-reported advisory for {request.query}; verify with a safe "
                    "class-specific verifier before creating or validating a finding."
                )[:2000],
                confidence=request.confidence,
                citations=response.citations,
            )
            for identifier in identifiers[:8]
        )
    return (
        ResearchDraft(
            kind="context",
            title=f"Research context for {request.product}"[:300],
            detail=response.text[:2000],
            confidence=request.confidence,
            citations=response.citations,
        ),
    )


__all__ = ["ResearcherService"]
