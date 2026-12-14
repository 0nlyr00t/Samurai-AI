"""Externally checkable finish lines for evaluation and live benchmarks."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ProofKind(StrEnum):
    FINDING = "finding"
    FLAG = "flag"
    ACCESS = "access"


class ProofRequirement(BaseModel):
    """A persisted result whose proof can be resolved without the model's prose."""

    model_config = ConfigDict(frozen=True)

    kind: ProofKind
    minimum: int = Field(default=1, ge=1)
    #: A generic flag name or CapabilityKind value, never a target identifier.
    name: str = Field(default="", max_length=200)


class ProofObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    required: int = Field(ge=1)
    observed: int = Field(default=0, ge=0)
    invalid: int = Field(default=0, ge=0)

    @property
    def satisfied(self) -> bool:
        return self.observed >= self.required and self.invalid == 0


class ProofUnavailableError(RuntimeError):
    """The configured external verifier is not available for this run."""
