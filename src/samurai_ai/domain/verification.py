"""Typed, evidence-producing verification plans and verdicts."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from samurai_ai.domain.evidence import EvidenceRef, FindingProof


class HypothesisClass(StrEnum):
    AUTHZ = "authz"
    INJECTION = "injection"
    TRAVERSAL = "traversal"
    SSRF = "ssrf"
    UPLOAD = "upload"
    MISCONFIGURATION = "misconfiguration"
    BUSINESS_LOGIC = "business-logic"


class RoleOwnership(StrEnum):
    OWNER = "owner"
    NON_OWNER = "non-owner"
    SUBJECT = "subject"


class RoleContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    identity_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    ownership: RoleOwnership


class ResponseInvariant(BaseModel):
    model_config = ConfigDict(frozen=True)

    statuses: tuple[int, ...] = ()
    contains: str | None = Field(default=None, min_length=1, max_length=512)
    not_contains: tuple[str, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def _executable(self) -> ResponseInvariant:
        if not self.statuses and self.contains is None and not self.not_contains:
            raise ValueError("response invariant needs a status or body predicate")
        if any(not item or len(item) > 512 for item in self.not_contains):
            raise ValueError("negative response predicates must be bounded and non-empty")
        return self

    def matches(self, *, status: int, body: str) -> bool:
        return (
            (not self.statuses or status in self.statuses)
            and (self.contains is None or self.contains in body)
            and all(item not in body for item in self.not_contains)
        )


class VerificationPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str = Field(min_length=1, max_length=64)
    hypothesis_class: HypothesisClass
    target_asset: str = Field(min_length=1, max_length=2048)
    request_template: str = Field(min_length=1, max_length=64)
    request_version: int = Field(default=1, ge=1)
    control_template: str | None = Field(default=None, max_length=64)
    control_version: int = Field(default=1, ge=1)
    roles: tuple[RoleContext, ...] = Field(min_length=1, max_length=2)
    oracle: ResponseInvariant
    control: ResponseInvariant = ResponseInvariant(statuses=(200,))
    safe_budget: int = Field(default=4, ge=4, le=4)
    state_changing: bool = False

    @model_validator(mode="after")
    def _roles_and_templates(self) -> VerificationPlan:
        if self.hypothesis_class is HypothesisClass.AUTHZ:
            if len(self.roles) != 2 or {role.ownership for role in self.roles} != {
                RoleOwnership.OWNER,
                RoleOwnership.NON_OWNER,
            }:
                raise ValueError("authz requires one owner and one non-owner identity")
            if len({role.identity_id for role in self.roles}) != 2:
                raise ValueError("authz roles must name independent identities")
            if self.control_template not in (None, self.request_template):
                raise ValueError("authz owner and non-owner must replay the same template")
        else:
            if len(self.roles) != 1 or self.roles[0].ownership is not RoleOwnership.SUBJECT:
                raise ValueError("differential verification requires one subject role")
            if not self.control_template or self.control_template == self.request_template:
                raise ValueError("differential verification needs a separate benign control")
        return self

    @property
    def fingerprint(self) -> str:
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


class VerificationVerdict(StrEnum):
    REPRODUCED = "reproduced"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"
    BLOCKED = "blocked"


class VerificationObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    phase: Literal["baseline", "control", "probe"]
    auth_context: str
    run_id: str
    traffic_id: str | None = None
    status: int | None = None
    oracle_matched: bool = False
    stable: bool = True


class VerificationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    plan_fingerprint: str = Field(min_length=64, max_length=64)
    hypothesis_class: HypothesisClass
    verdict: VerificationVerdict
    reason: str = Field(min_length=1, max_length=500)
    evidence_refs: tuple[EvidenceRef, ...] = ()
    observations: tuple[VerificationObservation, ...] = ()

    def verification_run_id(self) -> str:
        """The terminal verifying ToolRun; every verdict decision names it."""
        for ref in self.evidence_refs:
            if ref.kind.value == "run" and ref.role.value == "source":
                return ref.id
        return ""

    def finding_proof(self) -> FindingProof:
        if self.verdict is not VerificationVerdict.REPRODUCED:
            raise ValueError("only reproduced verification can produce finding proof")
        sources = [
            ref
            for ref in self.evidence_refs
            if ref.kind.value == "run" and ref.role.value == "source"
        ]
        reproductions = [
            ref
            for ref in self.evidence_refs
            if ref.kind.value == "traffic" and ref.role.value == "reproduction"
        ]
        controls = [ref for ref in self.evidence_refs if ref.role.value == "control"]
        if len(sources) != 1 or len(reproductions) != 1 or len(controls) != 1:
            raise ValueError("reproduced verification needs one source, proof and control")
        return FindingProof(source=sources[0], reproduction=reproductions[0], control=controls[0])


class _EvidenceModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VerificationProposal(_EvidenceModel):
    """Structured answer from the independent verification worker model."""

    verifiable: StrictBool
    reason: str = Field(default="", max_length=500)
    plan: VerificationPlan | None = None

    @model_validator(mode="after")
    def _complete(self) -> VerificationProposal:
        if self.verifiable:
            if self.plan is None:
                raise ValueError("a verifiable proposal needs a VerificationPlan")
        else:
            if self.plan is not None:
                raise ValueError("an unverifiable proposal cannot carry a plan")
            if not self.reason.strip():
                raise ValueError("an unverifiable proposal needs a reason")
        return self


class VerificationRunEvidence(_EvidenceModel):
    run_id: str = Field(min_length=1, max_length=128)
    tool_id: str = Field(min_length=1, max_length=128)
    tool_version: int = Field(ge=1)
    status: str = Field(max_length=32)
    task_id: str | None = Field(default=None, max_length=128)
    intent_id: str | None = Field(default=None, max_length=128)
    parameters: dict[str, object] = Field(default_factory=dict)
    exit_code: int | None = None


class VerificationArtifactEvidence(_EvidenceModel):
    artifact_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(max_length=64)
    source_run_id: str | None = Field(default=None, max_length=128)
    sha256: str = Field(max_length=64)
    summary: str = Field(default="", max_length=500)
    content: str = Field(default="", max_length=2000)


class VerificationTrafficEvidence(_EvidenceModel):
    traffic_id: str = Field(min_length=1, max_length=128)
    source_run_id: str | None = Field(default=None, max_length=128)
    method: str = Field(max_length=16)
    url: str = Field(max_length=2048)
    status: int = Field(ge=0, le=999)
    request_body: str = Field(default="", max_length=2000)
    response_body: str = Field(default="", max_length=2000)
    truncated: bool = False


class VerificationTemplateEvidence(_EvidenceModel):
    session_id: str = Field(min_length=1, max_length=64)
    source_run_id: str | None = Field(default=None, max_length=128)
    template_id: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    method: str = Field(max_length=16)
    url: str = Field(max_length=2048)
    has_body: bool = False
    redacted: bool = False
    headers: dict[str, str] = Field(default_factory=dict)


class VerificationContextEvidence(_EvidenceModel):
    session_id: str = Field(min_length=1, max_length=64)
    auth_context: str = Field(min_length=1, max_length=64)
    identity_id: str = Field(default="", max_length=64)


class VerificationEvidence(_EvidenceModel):
    """Bounded saved evidence handed to the independent verifier model."""

    finding_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=4000)
    severity: str = Field(max_length=32)
    status: str = Field(max_length=32)
    proposed_by: str = Field(default="", max_length=200)
    asset: str = Field(default="", max_length=2048)
    parameter: str = Field(default="", max_length=512)
    root_cause: str = Field(default="", max_length=512)
    proposing_run_ids: tuple[str, ...] = ()
    runs: tuple[VerificationRunEvidence, ...] = ()
    artifacts: tuple[VerificationArtifactEvidence, ...] = ()
    traffic: tuple[VerificationTrafficEvidence, ...] = ()
    templates: tuple[VerificationTemplateEvidence, ...] = ()
    contexts: tuple[VerificationContextEvidence, ...] = ()



__all__ = [
    "HypothesisClass",
    "ResponseInvariant",
    "RoleContext",
    "RoleOwnership",
    "VerificationArtifactEvidence",
    "VerificationContextEvidence",
    "VerificationEvidence",
    "VerificationObservation",
    "VerificationPlan",
    "VerificationProposal",
    "VerificationResult",
    "VerificationRunEvidence",
    "VerificationTemplateEvidence",
    "VerificationTrafficEvidence",
    "VerificationVerdict",
]
