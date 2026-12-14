"""Bounded parameter campaigns composed from governed WebSession tool runs."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from samurai_ai.domain.execution import (
    ApprovalRequiredError,
    ExternalOutcome,
    FailureClass,
    ToolExecutionError,
    ToolRunStatus,
    ToolValidationError,
)
from samurai_ai.domain.fuzzing import (
    FUZZER_VERSION,
    BaselineProfile,
    CampaignLimits,
    CampaignStatus,
    FuzzCampaign,
    FuzzCampaignResult,
    FuzzCandidate,
    FuzzParameter,
    FuzzRequest,
    FuzzSeed,
    ParameterLocation,
    RequestRole,
    RequestStatus,
    builtin_corpus,
    request_fingerprint,
    response_cluster,
    stable_fingerprint,
)
from samurai_ai.domain.kernel import ArtifactError
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.traffic import TrafficPair
from samurai_ai.domain.web import RequestTemplate
from samurai_ai.execution.api_schemas import (
    extract_parameters,
    parse_custom_seeds,
    parse_schema_artifact,
)
from samurai_ai.services.fuzz_responses import build_baseline, classify_probe
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.fuzzing import FuzzRepository
from samurai_ai.storage.traffic import TrafficRepository

if TYPE_CHECKING:
    from samurai_ai.services.execution import ToolExecutionService

_MAX_ARTIFACT_BYTES = 1_048_576
_FORBIDDEN_FUZZ_HEADERS = {
    "host",
    "content-length",
    "connection",
    "transfer-encoding",
    "trailer",
    "upgrade",
    "expect",
    "set-cookie",
    "cookie",
}


class FuzzingService:
    """Plans and resumes probes; every external request is a separate ToolRun."""

    def __init__(
        self,
        operations: OperationService,
        execution: ToolExecutionService,
        kernel: KernelService,
        repository: FuzzRepository | None = None,
        *,
        traffic: TrafficRepository | None = None,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.operations = operations
        self.execution = execution
        self.kernel = kernel
        self.repository = repository or FuzzRepository(operations.repository.database)
        self.traffic = traffic or TrafficRepository(operations.repository.database)
        self.wall_clock = wall_clock or (lambda: datetime.now(UTC))

    def plan(self, operation_id: str, params: dict[str, Any]) -> FuzzCampaignResult:
        self.operations.get(operation_id)
        session_id = str(params["session_id"])
        template_id = str(params["template_id"])
        template = self.execution.web_sessions.request_template(
            operation_id, session_id, template_id
        )
        template_json = template.model_dump_json()
        if (
            "[redacted]" in template_json
            or _has_secret(self.execution, template.model_dump())
            or self.execution.redactor.redact(template_json).count
        ):
            raise ToolValidationError("secret-bearing request templates cannot enter fuzzing")
        auth_context = str(params.get("auth_context") or "default")
        identity = self.execution.web_sessions.identity_id(operation_id, session_id, auth_context)
        auth_fingerprint = self.execution.web_sessions.auth_fingerprint(
            operation_id, session_id, auth_context
        )
        if auth_fingerprint and not identity:
            raise ToolValidationError("authenticated fuzz campaigns require identity_id metadata")
        allow_state_changing = bool(params.get("allow_state_changing", False))
        if (
            template.method == "POST"
            and not _read_only_graphql(template)
            and not allow_state_changing
        ):
            raise ToolValidationError(
                "state-changing POST fuzzing requires explicit allow_state_changing"
            )
        schema_id = str(params.get("schema_artifact_id") or "")
        openapi: dict[str, Any] | None = None
        graphql: dict[str, Any] | None = None
        if schema_id:
            schema_kind = str(params.get("schema_kind") or "")
            if schema_kind not in ("openapi", "graphql"):
                raise ToolValidationError("schema_kind must be openapi or graphql")
            _, schema_data = self._artifact(operation_id, schema_id, max_bytes=_MAX_ARTIFACT_BYTES)
            parsed = parse_schema_artifact(schema_data, kind=schema_kind)
            if schema_kind == "openapi":
                openapi = parsed
            else:
                graphql = parsed
        parameters = extract_parameters(
            template,
            openapi=openapi,
            graphql_schema=graphql,
            schema_artifact_id=schema_id,
        )
        custom_values: tuple[str, ...] = ()
        custom_provenance = "operator-inline-v1"
        seed_artifact_id = str(params.get("seed_artifact_id") or "")
        if seed_artifact_id:
            _, seed_data = self._artifact(operation_id, seed_artifact_id, max_bytes=65536)
            custom_values = parse_custom_seeds(seed_data)
            custom_provenance = f"artifact:{seed_artifact_id}"
        limits = CampaignLimits.model_validate(params.get("limits", {}))
        corpus = builtin_corpus(
            parameters,
            custom_values=custom_values,
            custom_provenance=custom_provenance,
            max_per_parameter=limits.max_corpus_per_parameter,
        )
        if (
            _has_secret(self.execution, [seed.value for seed in corpus])
            or self.execution.redactor.redact(
                json.dumps([seed.value for seed in corpus], ensure_ascii=True)
            ).count
        ):
            raise ToolValidationError(
                "secret-bearing fuzz seeds cannot enter a persistent campaign"
            )
        campaign = FuzzCampaign(
            operation_id=operation_id,
            session_id=session_id,
            auth_context=auth_context,
            identity_id=identity,
            authentication_fingerprint=auth_fingerprint,
            source_template_id=template.id,
            source_template_version=template.version,
            target_asset=template.url,
            method=template.method,
            source_headers=template.headers,
            source_body=template.body,
            parameters=parameters,
            corpus=corpus,
            limits=limits,
            allow_state_changing=allow_state_changing,
        )
        requests = self._initial_requests(campaign)
        self.repository.create(campaign, requests)
        self._event(
            operation_id,
            "fuzz.campaign.planned",
            {
                "campaign_id": campaign.id,
                "source_template_version": campaign.source_template_version,
                "parameter_count": len(parameters),
                "request_count": len(requests),
                "corpus_count": len(corpus),
                "limits": limits.model_dump(mode="json"),
            },
        )
        return self.status(operation_id, campaign.id)

    def status(self, operation_id: str, campaign_id: str) -> FuzzCampaignResult:
        campaign = self._campaign(operation_id, campaign_id)
        requests = self.repository.requests(operation_id, campaign_id)
        candidates = self._candidates(campaign, requests)
        return FuzzCampaignResult(
            campaign_id=campaign.id,
            status=campaign.status,
            requests_executed=sum(
                item.external_outcome is not ExternalOutcome.NOT_ATTEMPTED for item in requests
            ),
            pending=sum(item.status is RequestStatus.PENDING for item in requests),
            settled=sum(item.status is RequestStatus.SETTLED for item in requests),
            unknown=sum(item.status is RequestStatus.UNKNOWN for item in requests),
            blocked=sum(item.status is RequestStatus.BLOCKED for item in requests),
            candidates=candidates,
            stop_reason=campaign.stop_reason,
        )

    def run(
        self,
        operation_id: str,
        campaign_id: str,
        *,
        web_approval_id: str,
        task_id: str | None = None,
        intent_id: str | None = None,
        session_id: str | None = None,
        max_new_requests: int | None = None,
    ) -> FuzzCampaignResult:
        self.operations.get(operation_id)
        if max_new_requests is not None and (
            type(max_new_requests) is not int or not 1 <= max_new_requests <= 128
        ):
            raise ToolValidationError("max_new_requests must be an integer from 1 to 128")
        campaign = self._campaign(operation_id, campaign_id)
        if campaign.status in (
            CampaignStatus.COMPLETED,
            CampaignStatus.INCONCLUSIVE,
            CampaignStatus.BLOCKED,
            CampaignStatus.EXHAUSTED,
        ):
            return self.status(operation_id, campaign_id)
        recovered = self.repository.recover_running(operation_id, campaign_id)
        if recovered:
            campaign = self._save(
                campaign,
                CampaignStatus.INCONCLUSIVE,
                "interrupted-request-unknown",
            )
            return self.status(operation_id, campaign_id)
        campaign = self._rebind(campaign, session_id or campaign.session_id)
        campaign = self._save(campaign, CampaignStatus.RUNNING)
        executed_this_call = 0
        while True:
            if max_new_requests is not None and executed_this_call >= max_new_requests:
                campaign = self._save(campaign, CampaignStatus.READY, "batch-limit")
                break
            requests = self.repository.requests(operation_id, campaign.id)
            stop = self._budget_stop(campaign, requests)
            if stop:
                campaign = self._save(campaign, CampaignStatus.EXHAUSTED, stop)
                break
            claimed = self.repository.claim_next(operation_id, campaign.id)
            if claimed is None:
                unknown = any(item.status is RequestStatus.UNKNOWN for item in requests)
                blocked = any(item.status is RequestStatus.BLOCKED for item in requests)
                terminal_status = (
                    CampaignStatus.INCONCLUSIVE
                    if unknown
                    else CampaignStatus.BLOCKED
                    if blocked
                    else CampaignStatus.COMPLETED
                )
                campaign = self._save(campaign, terminal_status)
                break
            self._wait_for_rate(campaign)
            stop = self._budget_stop(campaign, requests)
            if stop:
                self.repository.release(claimed)
                campaign = self._save(campaign, CampaignStatus.EXHAUSTED, stop)
                break
            campaign = self.repository.save_campaign(
                campaign,
                status=campaign.status,
                stop_reason=campaign.stop_reason,
                last_attempt_at=self.wall_clock(),
            )
            request_started = self.clock()
            try:
                result = self.execution.run_tool(
                    operation_id,
                    "web.session",
                    self._tool_params(campaign, claimed),
                    task_id=task_id,
                    intent_id=intent_id,
                    approval_id=web_approval_id,
                )
            except ApprovalRequiredError:
                self.repository.release(claimed)
                self._save(campaign, CampaignStatus.READY, "approval-required")
                raise
            except ToolExecutionError as exc:
                if exc.external_outcome is ExternalOutcome.NOT_ATTEMPTED and exc.failure_class in (
                    FailureClass.POLICY,
                    FailureClass.BUDGET,
                ):
                    self.repository.release(claimed)
                    self._save(campaign, CampaignStatus.READY, exc.failure_class.value)
                    raise
                request_status = (
                    RequestStatus.UNKNOWN
                    if exc.external_outcome is ExternalOutcome.UNOBSERVED
                    else RequestStatus.BLOCKED
                )
                self.repository.finish(
                    claimed,
                    status=request_status,
                    failure_class=exc.failure_class,
                    external_outcome=exc.external_outcome,
                    latency_ms=(self.clock() - request_started) * 1000,
                )
                campaign = self._save(
                    campaign,
                    CampaignStatus.INCONCLUSIVE
                    if request_status is RequestStatus.UNKNOWN
                    else CampaignStatus.BLOCKED,
                    exc.failure_class.value,
                )
                break
            except Exception:
                self.repository.finish(
                    claimed,
                    status=RequestStatus.UNKNOWN,
                    failure_class=FailureClass.INTERNAL,
                    external_outcome=ExternalOutcome.UNOBSERVED,
                    latency_ms=(self.clock() - request_started) * 1000,
                )
                self._save(campaign, CampaignStatus.INCONCLUSIVE, "internal-unobserved")
                raise
            executed_this_call += 1
            finished, candidate, stop = self._settle(campaign, claimed, result, request_started)
            self._event(
                operation_id,
                "fuzz.request.terminal",
                {
                    "campaign_id": campaign.id,
                    "request_id": finished.id,
                    "status": finished.status.value,
                    "run_id": finished.run_id,
                    "traffic_id": finished.traffic_id,
                    "response_cluster": (
                        finished.response_cluster.fingerprint
                        if finished.response_cluster is not None
                        else None
                    ),
                    "failure_class": (
                        finished.failure_class.value if finished.failure_class else None
                    ),
                },
            )
            if candidate is not None:
                self._event(
                    operation_id,
                    "fuzz.candidate",
                    {
                        "campaign_id": campaign.id,
                        "candidate_id": candidate.id,
                        "request_id": candidate.request_id,
                        "source_run_id": candidate.source_run_id,
                        "reproduction_traffic_id": candidate.reproduction_traffic_id,
                        "control_traffic_id": candidate.control_traffic_id,
                        "cluster": candidate.cluster.fingerprint,
                        "reason": candidate.reason,
                    },
                )
                self._expand(campaign, finished)
            if stop:
                campaign = self._save(
                    campaign,
                    CampaignStatus.INCONCLUSIVE
                    if finished.status is RequestStatus.UNKNOWN
                    or (finished.status is RequestStatus.SETTLED and stop != "rate-limit-or-waf")
                    else CampaignStatus.BLOCKED,
                    stop,
                )
                break
        return self.status(operation_id, campaign.id)

    def _settle(
        self,
        campaign: FuzzCampaign,
        claimed: FuzzRequest,
        result: Any,
        started: float,
    ) -> tuple[FuzzRequest, FuzzCandidate | None, str]:
        latency = (self.clock() - started) * 1000
        run = result.run
        pair = self._final_pair(campaign.operation_id, run.id)
        if (
            run.status is ToolRunStatus.UNKNOWN
            or run.external_outcome is ExternalOutcome.UNOBSERVED
        ):
            return (
                self.repository.finish(
                    claimed,
                    status=RequestStatus.UNKNOWN,
                    run_id=run.id,
                    traffic_id=pair.id if pair else None,
                    failure_class=run.failure_class or FailureClass.TRANSPORT_UNKNOWN,
                    external_outcome=ExternalOutcome.UNOBSERVED,
                    latency_ms=latency,
                ),
                None,
                "unknown-not-replayed",
            )
        if run.external_outcome is ExternalOutcome.NOT_ATTEMPTED:
            return (
                self.repository.finish(
                    claimed,
                    status=RequestStatus.BLOCKED,
                    run_id=run.id,
                    failure_class=run.failure_class,
                    external_outcome=run.external_outcome,
                    latency_ms=latency,
                ),
                None,
                "not-attempted",
            )
        if run.status is not ToolRunStatus.COMPLETED or pair is None:
            return (
                self.repository.finish(
                    claimed,
                    status=RequestStatus.SETTLED,
                    run_id=run.id,
                    traffic_id=pair.id if pair else None,
                    response_status=pair.status if pair else None,
                    failure_class=run.failure_class or FailureClass.PARSER,
                    external_outcome=run.external_outcome,
                    latency_ms=latency,
                ),
                None,
                "response-evidence-missing-or-failed",
            )
        template_id = None if claimed.role is RequestRole.BASELINE else f"fz_{claimed.id}"
        template_version = None
        if template_id is not None:
            try:
                template_version = self.execution.web_sessions.request_template(
                    campaign.operation_id, campaign.session_id, template_id
                ).version
            except ToolExecutionError:
                return (
                    self.repository.finish(
                        claimed,
                        status=RequestStatus.SETTLED,
                        run_id=run.id,
                        traffic_id=pair.id,
                        response_status=pair.status,
                        failure_class=FailureClass.PARSER,
                        external_outcome=ExternalOutcome.OBSERVED,
                        latency_ms=latency,
                    ),
                    None,
                    "response-template-missing",
                )
        if claimed.role is RequestRole.BASELINE:
            cluster = response_cluster(pair.status, pair.response_body, latency)
            reason = ""
        elif claimed.role is RequestRole.SOFT_404_CONTROL:
            cluster = response_cluster(pair.status, pair.response_body, latency)
            reason = ""
        else:
            baseline = self._baseline(campaign)
            if baseline is None:
                cluster = response_cluster(pair.status, pair.response_body, latency)
                reason = ""
            else:
                control = self._soft_404(campaign)
                cluster, reason = classify_probe(baseline, pair, latency, soft_404=control)
        evidence_stop = ""
        if pair.truncated or "***REDACTED***" in pair.response_body:
            reason = ""
            evidence_stop = "truncated-or-redacted-evidence"
        elif claimed.role is RequestRole.PROBE and self._baseline(campaign) is None:
            evidence_stop = "baseline-unavailable"
        finished = self.repository.finish(
            claimed,
            status=RequestStatus.SETTLED,
            run_id=run.id,
            traffic_id=pair.id,
            request_template_id=template_id,
            request_template_version=template_version,
            response_status=pair.status,
            response_cluster=cluster,
            candidate_reason=reason,
            external_outcome=ExternalOutcome.OBSERVED,
            latency_ms=latency,
        )
        candidate = self._candidate(campaign, finished) if reason else None
        stop = evidence_stop
        if pair.status == 429 or _waf_block(pair.response_body):
            stop = "rate-limit-or-waf"
        return finished, candidate, stop

    def _initial_requests(self, campaign: FuzzCampaign) -> tuple[FuzzRequest, ...]:
        requests: list[FuzzRequest] = []
        for index in range(2):
            requests.append(
                self._request(
                    campaign, len(requests), RequestRole.BASELINE, seed_id=f"baseline-{index + 1}"
                )
            )
        if campaign.method in ("GET", "HEAD"):
            requests.append(
                self._request(
                    campaign,
                    len(requests),
                    RequestRole.SOFT_404_CONTROL,
                    seed_id="missing-path",
                    url=_missing_path(campaign.target_asset),
                )
            )
        for parameter in campaign.parameters:
            seeds = [seed for seed in campaign.corpus if seed.parameter_key == parameter.key]
            for seed in seeds[: campaign.limits.initial_seeds_per_parameter]:
                requests.append(self._seed_request(campaign, len(requests), parameter, seed))
        return tuple(requests[: campaign.limits.max_requests])

    def _expand(self, campaign: FuzzCampaign, finished: FuzzRequest) -> None:
        if not finished.parameter_key:
            return
        parameter = next(item for item in campaign.parameters if item.key == finished.parameter_key)
        queued = {
            item.seed_id for item in self.repository.requests(campaign.operation_id, campaign.id)
        }
        remaining = [
            seed
            for seed in campaign.corpus
            if seed.parameter_key == parameter.key and seed.id not in queued
        ]
        if not remaining:
            return
        requests = self.repository.requests(campaign.operation_id, campaign.id)
        if len(requests) >= campaign.limits.max_requests:
            return
        request = self._seed_request(campaign, len(requests), parameter, remaining[0])
        self.repository.append(campaign, (request,))

    def _seed_request(
        self,
        campaign: FuzzCampaign,
        ordinal: int,
        parameter: FuzzParameter,
        seed: FuzzSeed,
    ) -> FuzzRequest:
        method, url, headers, body = _render_seed(campaign, parameter, seed)
        return self._request(
            campaign,
            ordinal,
            RequestRole.PROBE,
            parameter=parameter,
            seed=seed,
            method=method,
            url=url,
            headers=headers,
            body=body,
        )

    @staticmethod
    def _request(
        campaign: FuzzCampaign,
        ordinal: int,
        role: RequestRole,
        *,
        parameter: FuzzParameter | None = None,
        seed: FuzzSeed | None = None,
        seed_id: str = "",
        method: str | None = None,
        url: str | None = None,
        headers: dict[str, str] | None = None,
        body: str | None = None,
    ) -> FuzzRequest:
        actual_method = method or campaign.method
        actual_url = url or campaign.target_asset
        actual_headers = campaign.source_headers if headers is None else headers
        actual_body = campaign.source_body if body is None else body
        return FuzzRequest(
            campaign_id=campaign.id,
            operation_id=campaign.operation_id,
            ordinal=ordinal,
            role=role,
            parameter_key=parameter.key if parameter else "",
            seed_id=seed.id if seed else seed_id,
            seed_class=seed.seed_class if seed else None,
            seed_provenance=seed.provenance if seed else (),
            method=actual_method,
            url=actual_url,
            headers=actual_headers,
            body=actual_body,
            fingerprint=request_fingerprint(
                campaign_id=campaign.id,
                role=role,
                parameter_key=parameter.key if parameter else "",
                seed_id=seed.id if seed else seed_id,
                method=actual_method,
                url=actual_url,
                headers=actual_headers,
                body=actual_body,
            ),
        )

    def _tool_params(self, campaign: FuzzCampaign, request: FuzzRequest) -> dict[str, Any]:
        save_as = "" if request.role is RequestRole.BASELINE else f"fz_{request.id}"
        return {
            "action": "request",
            "session_id": campaign.session_id,
            "auth_context": campaign.auth_context,
            "method": request.method,
            "url": request.url,
            "headers": request.headers,
            "body": request.body,
            "max_redirects": campaign.limits.max_redirects,
            "save_as": save_as,
        }

    def _rebind(self, campaign: FuzzCampaign, session_id: str) -> FuzzCampaign:
        web = self.execution.web_sessions
        identity = web.identity_id(campaign.operation_id, session_id, campaign.auth_context)
        fingerprint = web.auth_fingerprint(campaign.operation_id, session_id, campaign.auth_context)
        if identity != campaign.identity_id or bool(fingerprint) != bool(
            campaign.authentication_fingerprint
        ):
            raise ToolValidationError(
                "fuzz resume requires the same identity and authentication presence"
            )
        web.restore_template(
            campaign.operation_id,
            session_id,
            RequestTemplate(
                id=campaign.source_template_id,
                version=campaign.source_template_version,
                method=campaign.method,
                url=campaign.target_asset,
                body=campaign.source_body,
                headers=campaign.source_headers,
            ),
        )
        for request in self.repository.requests(campaign.operation_id, campaign.id):
            if request.request_template_id and request.request_template_version:
                web.restore_template(
                    campaign.operation_id,
                    session_id,
                    RequestTemplate(
                        id=request.request_template_id,
                        version=request.request_template_version,
                        method=request.method,
                        url=request.url,
                        headers=request.headers,
                        body=request.body,
                    ),
                )
        if session_id != campaign.session_id:
            return self.repository.save_campaign(
                campaign, status=campaign.status, session_id=session_id
            )
        return campaign

    def _baseline(self, campaign: FuzzCampaign) -> BaselineProfile | None:
        requests = [
            item
            for item in self.repository.requests(campaign.operation_id, campaign.id)
            if item.role is RequestRole.BASELINE and item.status is RequestStatus.SETTLED
        ]
        if len(requests) != 2 or any(not item.traffic_id for item in requests):
            return None
        first = self.traffic.get(requests[0].traffic_id or "")
        second = self.traffic.get(requests[1].traffic_id or "")
        if first is None or second is None or first.truncated or second.truncated:
            return None
        return build_baseline(first, second, requests[0].latency_ms, requests[1].latency_ms)

    def _soft_404(self, campaign: FuzzCampaign) -> TrafficPair | None:
        control = next(
            (
                item
                for item in self.repository.requests(campaign.operation_id, campaign.id)
                if item.role is RequestRole.SOFT_404_CONTROL
                and item.status is RequestStatus.SETTLED
                and item.traffic_id
            ),
            None,
        )
        if control is None or control.traffic_id is None:
            return None
        pair = self.traffic.get(control.traffic_id)
        return pair if pair is not None and not pair.truncated else None

    def _candidates(
        self, campaign: FuzzCampaign, requests: list[FuzzRequest]
    ) -> tuple[FuzzCandidate, ...]:
        return tuple(
            candidate
            for item in requests
            if item.candidate_reason
            for candidate in (self._candidate(campaign, item),)
            if candidate is not None
        )

    def _candidate(self, campaign: FuzzCampaign, request: FuzzRequest) -> FuzzCandidate | None:
        if not (
            request.candidate_reason
            and request.response_cluster is not None
            and request.run_id
            and request.traffic_id
            and request.request_template_id
            and request.request_template_version
            and request.seed_class
        ):
            return None
        baseline = next(
            (
                item
                for item in self.repository.requests(campaign.operation_id, campaign.id)
                if item.role is RequestRole.BASELINE
                and item.status is RequestStatus.SETTLED
                and item.traffic_id
            ),
            None,
        )
        if baseline is None or baseline.traffic_id is None:
            return None
        return FuzzCandidate(
            id=f"fzx_{hashlib.sha256(request.id.encode()).hexdigest()[:16]}",
            campaign_id=campaign.id,
            request_id=request.id,
            parameter_key=request.parameter_key,
            seed_class=request.seed_class,
            cluster=request.response_cluster,
            reason=request.candidate_reason,
            target_asset=request.url,
            session_id=campaign.session_id,
            auth_context=campaign.auth_context,
            request_template_id=request.request_template_id,
            request_template_version=request.request_template_version,
            control_template_id=campaign.source_template_id,
            control_template_version=campaign.source_template_version,
            source_run_id=request.run_id,
            reproduction_traffic_id=request.traffic_id,
            control_traffic_id=baseline.traffic_id,
        )

    def _campaign(self, operation_id: str, campaign_id: str) -> FuzzCampaign:
        campaign = self.repository.get(operation_id, campaign_id)
        if campaign is None:
            raise ToolValidationError("fuzz campaign is missing or belongs to another operation")
        return campaign

    def _artifact(
        self, operation_id: str, artifact_id: str, *, max_bytes: int
    ) -> tuple[Any, bytes]:
        try:
            return self.kernel.read_artifact(operation_id, artifact_id, max_bytes=max_bytes)
        except ArtifactError as exc:
            raise ToolValidationError(f"invalid fuzz input artifact: {exc}") from exc

    def _final_pair(self, operation_id: str, run_id: str) -> TrafficPair | None:
        pairs = [
            pair
            for pair in self.traffic.for_operation(operation_id)
            if pair.source_run_id == run_id and pair.status > 0
        ]
        return pairs[-1] if pairs else None

    def _budget_stop(self, campaign: FuzzCampaign, requests: list[FuzzRequest]) -> str:
        elapsed = (self.wall_clock() - campaign.created_at).total_seconds()
        if elapsed >= campaign.limits.max_seconds:
            return "campaign-time-budget"
        attempted = [
            item for item in requests if item.external_outcome is not ExternalOutcome.NOT_ATTEMPTED
        ]
        if len(attempted) >= campaign.limits.max_requests:
            return "campaign-request-budget"
        endpoint = [item for item in attempted if item.role is not RequestRole.SOFT_404_CONTROL]
        if len(endpoint) >= campaign.limits.max_per_endpoint:
            return "endpoint-request-budget"
        return ""

    def _wait_for_rate(self, campaign: FuzzCampaign) -> None:
        if campaign.last_attempt_at is None:
            return
        elapsed = (self.wall_clock() - campaign.last_attempt_at).total_seconds()
        delay = campaign.limits.min_interval_seconds - elapsed
        if delay > 0:
            time.sleep(delay)

    @staticmethod
    def clock() -> float:
        return time.monotonic()

    def _save(
        self,
        campaign: FuzzCampaign,
        status: CampaignStatus,
        stop_reason: str = "",
        *,
        session_id: str | None = None,
    ) -> FuzzCampaign:
        saved = self.repository.save_campaign(
            campaign, status=status, stop_reason=stop_reason, session_id=session_id
        )
        self._event(
            campaign.operation_id,
            "fuzz.campaign.status",
            {
                "campaign_id": campaign.id,
                "status": status.value,
                "stop_reason": stop_reason,
                "version": saved.version,
            },
        )
        return saved

    def _event(self, operation_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.operations.repository.append_event(
            OperationEvent(operation_id=operation_id, event_type=event_type, payload=payload)
        )


def _has_secret(execution: ToolExecutionService, value: Any) -> bool:
    if isinstance(value, str):
        return execution.redactor.redact(value).count > 0
    if isinstance(value, dict):
        return any(
            _has_secret(execution, key) or _has_secret(execution, item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_has_secret(execution, item) for item in value)
    return False


def _render_seed(
    campaign: FuzzCampaign, parameter: FuzzParameter, seed: FuzzSeed
) -> tuple[str, str, dict[str, str], str]:
    parsed = urllib.parse.urlsplit(campaign.target_asset)
    headers = dict(campaign.source_headers)
    body = campaign.source_body
    if parameter.location is ParameterLocation.QUERY:
        query = [
            (name, value)
            for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            if name != parameter.name
        ]
        query.append((parameter.name, seed.value))
        url = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
    elif parameter.location is ParameterLocation.PATH:
        expected = parameter.path_template.strip("/").split("/")
        actual = parsed.path.strip("/").split("/")
        if len(expected) != len(actual) or "{" + parameter.name + "}" not in expected:
            raise ToolValidationError("path parameter no longer matches the saved template")
        actual[expected.index("{" + parameter.name + "}")] = urllib.parse.quote(seed.value, safe="")
        url = urllib.parse.urlunsplit(parsed._replace(path="/" + "/".join(actual)))
    elif parameter.location is ParameterLocation.HEADER:
        if (
            parameter.name.casefold() in _FORBIDDEN_FUZZ_HEADERS
            or "\r" in seed.value
            or "\n" in seed.value
        ):
            raise ToolValidationError("unsafe header parameter or seed")
        headers = {
            name: value
            for name, value in headers.items()
            if name.casefold() != parameter.name.casefold()
        }
        headers[parameter.name] = seed.value
        url = campaign.target_asset
    else:
        try:
            document = json.loads(campaign.source_body)
        except json.JSONDecodeError as exc:
            raise ToolValidationError("body fuzzing requires a JSON request template") from exc
        if not isinstance(document, dict):
            raise ToolValidationError("body fuzzing requires a JSON object")
        target = document
        if parameter.location is ParameterLocation.GRAPHQL_VARIABLE:
            variables = document.get("variables", {})
            if not isinstance(variables, dict):
                raise ToolValidationError("GraphQL variables must be an object")
            document["variables"] = variables
            target = variables
        target[parameter.name] = seed.json_value(parameter.schema_type)
        body = json.dumps(document, sort_keys=True, separators=(",", ":"))
        url = campaign.target_asset
    if len(url) > 2048 or len(body) > 65536:
        raise ToolValidationError("rendered fuzz request exceeds the bounded schema")
    return campaign.method, url, headers, body


def _missing_path(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    parent = parts[:-1] if parts != [""] else []
    marker = "__samurai_missing_" + stable_fingerprint(parsed.path)[:12]
    path = "/" + "/".join([*parent, marker])
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _read_only_graphql(template: RequestTemplate) -> bool:
    if template.method != "POST":
        return True
    try:
        body = json.loads(template.body)
    except json.JSONDecodeError:
        return False
    return isinstance(body, dict) and isinstance(body.get("query"), str)


def _waf_block(body: str) -> bool:
    folded = body.casefold()
    return any(
        marker in folded for marker in ("web application firewall", "waf block", "rate limit")
    )


__all__ = ["FUZZER_VERSION", "FuzzingService"]
