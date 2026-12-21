"""Closed registry for non-destructive class-specific verification."""

from __future__ import annotations

from dataclasses import dataclass

from samurai_ai.domain.traffic import TrafficPair
from samurai_ai.domain.verification import (
    HypothesisClass,
    ResponseInvariant,
    RoleContext,
    RoleOwnership,
    VerificationPlan,
    VerificationVerdict,
)


@dataclass(frozen=True)
class ObservedResponse:
    run_id: str
    pair: TrafficPair
    artifact_id: str


@dataclass(frozen=True)
class VerifierDecision:
    verdict: VerificationVerdict
    reason: str


class Verifier:
    hypothesis_classes: frozenset[HypothesisClass] = frozenset()

    def control_role(self, plan: VerificationPlan) -> RoleContext:
        return plan.roles[0]

    def probe_role(self, plan: VerificationPlan) -> RoleContext:
        return plan.roles[-1]

    def evaluate(
        self,
        plan: VerificationPlan,
        controls: tuple[ObservedResponse, ...],
        probes: tuple[ObservedResponse, ...],
    ) -> VerifierDecision:
        raise NotImplementedError

    @staticmethod
    def _blocked(response: ObservedResponse) -> bool:
        body = response.pair.response_body.casefold()
        return response.pair.status == 429 or any(
            marker in body for marker in ("web application firewall", "waf block", "rate limit")
        )

    @staticmethod
    def _stable(
        responses: tuple[ObservedResponse, ...],
        *,
        oracle: ResponseInvariant,
    ) -> bool:
        first = responses[0].pair
        first_match = oracle.matches(status=first.status, body=first.response_body)
        return all(
            response.pair.status == first.status
            and oracle.matches(status=response.pair.status, body=response.pair.response_body)
            == first_match
            and response.pair.response_body == first.response_body
            for response in responses[1:]
        )


class AuthzMatrixVerifier(Verifier):
    hypothesis_classes = frozenset({HypothesisClass.AUTHZ})

    def control_role(self, plan: VerificationPlan) -> RoleContext:
        return next(role for role in plan.roles if role.ownership is RoleOwnership.OWNER)

    def probe_role(self, plan: VerificationPlan) -> RoleContext:
        return next(role for role in plan.roles if role.ownership is RoleOwnership.NON_OWNER)

    def evaluate(
        self,
        plan: VerificationPlan,
        controls: tuple[ObservedResponse, ...],
        probes: tuple[ObservedResponse, ...],
    ) -> VerifierDecision:
        if any(self._blocked(item) for item in (*controls, *probes)):
            return VerifierDecision(VerificationVerdict.INCONCLUSIVE, "WAF or rate limit observed")
        if not self._stable(controls, oracle=plan.oracle) or not self._stable(
            probes, oracle=plan.oracle
        ):
            return VerifierDecision(VerificationVerdict.INCONCLUSIVE, "unstable role baseline")
        owner_valid = all(
            plan.control.matches(status=item.pair.status, body=item.pair.response_body)
            and plan.oracle.matches(status=item.pair.status, body=item.pair.response_body)
            for item in controls
        )
        if not owner_valid:
            return VerifierDecision(
                VerificationVerdict.INCONCLUSIVE, "owner baseline does not prove resource access"
            )
        matches = [
            plan.oracle.matches(status=item.pair.status, body=item.pair.response_body)
            for item in probes
        ]
        if all(matches):
            return VerifierDecision(
                VerificationVerdict.REPRODUCED,
                "non-owner reproduced the owner-only resource invariant",
            )
        if not any(matches) and all(item.pair.status in (401, 403, 404) for item in probes):
            return VerifierDecision(
                VerificationVerdict.REFUTED, "non-owner received an explicit stable denial"
            )
        return VerifierDecision(
            VerificationVerdict.INCONCLUSIVE,
            "non-owner response is neither protected data nor an explicit denial",
        )


class DifferentialCanaryVerifier(Verifier):
    hypothesis_classes = frozenset(
        {
            HypothesisClass.INJECTION,
            HypothesisClass.TRAVERSAL,
            HypothesisClass.SSRF,
            HypothesisClass.UPLOAD,
            HypothesisClass.MISCONFIGURATION,
            HypothesisClass.BUSINESS_LOGIC,
        }
    )

    def evaluate(
        self,
        plan: VerificationPlan,
        controls: tuple[ObservedResponse, ...],
        probes: tuple[ObservedResponse, ...],
    ) -> VerifierDecision:
        if any(self._blocked(item) for item in (*controls, *probes)):
            return VerifierDecision(VerificationVerdict.INCONCLUSIVE, "WAF or rate limit observed")
        if not self._stable(controls, oracle=plan.control) or not self._stable(
            probes, oracle=plan.oracle
        ):
            return VerifierDecision(
                VerificationVerdict.INCONCLUSIVE, "unstable differential baseline"
            )
        if not all(
            plan.control.matches(status=item.pair.status, body=item.pair.response_body)
            for item in controls
        ):
            return VerifierDecision(VerificationVerdict.INCONCLUSIVE, "broken benign control")
        if any(
            plan.oracle.matches(status=item.pair.status, body=item.pair.response_body)
            for item in controls
        ):
            return VerifierDecision(
                VerificationVerdict.INCONCLUSIVE, "benign control contradicts the canary oracle"
            )
        matches = [
            plan.oracle.matches(status=item.pair.status, body=item.pair.response_body)
            for item in probes
        ]
        if all(matches):
            return VerifierDecision(
                VerificationVerdict.REPRODUCED, "canary oracle is stable and absent from control"
            )
        if not any(matches) and all(200 <= item.pair.status < 300 for item in probes):
            return VerifierDecision(
                VerificationVerdict.REFUTED, "stable successful probes lack the canary oracle"
            )
        return VerifierDecision(
            VerificationVerdict.INCONCLUSIVE, "probe result is contradictory or unsuccessful"
        )


class GovernedReplayVerifier(DifferentialCanaryVerifier):
    """Class-independent replay fallback when no specific verifier is registered.

    It still requires stable repeated control/probe responses and an explicit
    oracle absent from the benign control; an unsupported class is never an
    automatic success.
    """


_REGISTRY: tuple[Verifier, ...] = (AuthzMatrixVerifier(), DifferentialCanaryVerifier())


def verifier_for(hypothesis_class: HypothesisClass) -> Verifier:
    for verifier in _REGISTRY:
        if hypothesis_class in verifier.hypothesis_classes:
            return verifier
    raise ValueError(f"no safe verifier registered for {hypothesis_class.value}")


__all__ = [
    "AuthzMatrixVerifier",
    "DifferentialCanaryVerifier",
    "GovernedReplayVerifier",
    "ObservedResponse",
    "Verifier",
    "VerifierDecision",
    "verifier_for",
]
