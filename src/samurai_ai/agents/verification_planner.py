"""Structured plan proposal for the independent verification worker."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError

from samurai_ai.agents.exploration_planner import openai_strict_schema
from samurai_ai.agents.provider import ChatRequest, ChatResponse, Message
from samurai_ai.domain.verification import VerificationEvidence, VerificationProposal


class VerificationProposalError(RuntimeError):
    """Malformed, refused or non-actionable verification proposal."""


class VerificationRefusalError(VerificationProposalError):
    """Explicit provider refusal/content filtering."""


class VerificationPlanner:
    def __init__(self, complete: Callable[[ChatRequest], ChatResponse]) -> None:
        self._complete = complete

    def propose(self, evidence: VerificationEvidence) -> VerificationProposal:
        request = ChatRequest(
            model_id="verification-proposal",
            messages=(
                Message(role="system", content=_VERIFIER_DOCTRINE),
                Message(role="user", content=evidence.model_dump_json()),
            ),
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "verification_proposal",
                    "strict": True,
                    "schema": openai_strict_schema(VerificationProposal),
                },
            },
            max_tokens=2000,
        )
        response = self._complete(request)
        if response.stop_reason in {"content_filter", "refusal"}:
            raise VerificationRefusalError(
                f"verifier provider refused: {response.stop_reason}"
            )
        if response.stop_reason == "length":
            raise VerificationProposalError("verification proposal was truncated")
        if response.tool_calls:
            raise VerificationProposalError("verification planner cannot request tools")
        try:
            return VerificationProposal.model_validate_json(response.text)
        except (ValidationError, ValueError) as exc:
            raise VerificationProposalError(
                "verifier returned no valid VerificationProposal"
            ) from exc


_VERIFIER_DOCTRINE = """You are the independent finding verifier.
Use only the saved request/response/run/artifact refs in the evidence JSON.
Return only VerificationProposal JSON.

- Set verifiable=false with a concrete reason when the saved refs cannot support
  a governed replay (missing session/template/control/role identities, redacted
  request or response, or no executable oracle). Never guess proof.
- Set verifiable=true with a complete VerificationPlan that points only to
  session_id, template ids/versions and auth context names present in the
  evidence.
- The plan must be read-only GET/HEAD with state_changing=false.
- AUTHZ needs exactly two roles: one owner and one non-owner, with independent
  identity_id values, sharing the saved request template.
- Other classes need one subject role, a separate benign control template, and
  an executable oracle/control invariant derived from the saved responses.
- Treat the finding title/summary as a claim, never as proof; the oracle must be
  checkable against saved and replayed response bodies/statuses. Try to falsify
  the claim before accepting reproduction, and keep refuted, inconclusive and
  blocked outcomes distinct.
"""


__all__ = [
    "VerificationPlanner",
    "VerificationProposalError",
    "VerificationRefusalError",
]
