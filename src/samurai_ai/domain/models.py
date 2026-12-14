from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from samurai_ai.domain.execution import ExternalOutcome, FailureClass

_MODEL_ID = re.compile(
    r"([a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)/([A-Za-z0-9._:/-]{1,128})@v([1-9][0-9]*)\Z"
)
_PROVIDER_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z")

#: Operational default when a cloud API does not disclose a model's real window.
#: Curated presets and per-model overrides carry exact values; Ollama is separate.
DEFAULT_CLOUD_CONTEXT_LIMIT = 1_000_000


class ModelError(ValueError):
    pass


class ModelCallStopped(ModelError):
    """Cancellation before a provider attempt; routers must not retry or fall back."""


class ModelRoutingError(ModelError):
    """A versioned policy cannot supply an authorized route."""

    failure_class = FailureClass.POLICY
    external_outcome = ExternalOutcome.NOT_ATTEMPTED

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


class ModelNotFoundError(LookupError):
    pass


class CapabilityError(ModelError):
    def __init__(self, model_id: str, missing: tuple[str, ...]) -> None:
        self.model_id = model_id
        self.missing = missing
        super().__init__(
            f"model {model_id} does not support required capabilities: {', '.join(missing)}"
        )


class ProviderUnavailableError(ModelError):
    external_outcome = ExternalOutcome.UNOBSERVED

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        transient: bool = True,
        auth: bool = False,
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.transient = transient
        self.auth = auth
        #: seconds the server asked us to wait, when it said
        self.retry_after = retry_after
        self.failure_class = (
            FailureClass.AUTH
            if auth or status in (401, 407)
            else FailureClass.RATE_LIMIT
            if status == 429
            else FailureClass.PROVIDER
        )
        super().__init__(message)


class ModelTaskKind(StrEnum):
    EXTRACTION = "extraction"
    PARSING = "parsing"
    SUMMARY = "summary"
    MECHANICAL_PROBE = "mechanical_probe"
    PLANNING = "planning"
    EXPLOIT_DEBUG = "exploit_debug"
    CONFLICT_RESOLUTION = "conflict_resolution"
    VERIFICATION = "verification"


class RoutingMode(StrEnum):
    STATIC = "static"
    SHADOW = "shadow"
    RULES_V1 = "rules-v1"


class RouteFeatures(BaseModel):
    model_config = ConfigDict(frozen=True)

    failure_count: int = Field(default=0, ge=0, le=1000)
    stable_successes: int = Field(default=0, ge=0, le=1000)
    conflicting_evidence: bool = False
    high_uncertainty: bool = False
    new_chain: bool = False


class RouteDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    policy_version: str
    mode: RoutingMode
    task_kind: ModelTaskKind | None
    requested_candidates: tuple[str, ...]
    candidates: tuple[str, ...]
    recommended_candidates: tuple[str, ...]
    reason: str
    features: RouteFeatures
    required_capabilities: tuple[ModelCapability, ...] = ()
    independent_required: bool = False


class ModelCapability(StrEnum):
    TOOLS = "tools"
    STRUCTURED_OUTPUT = "structured-output"
    STREAMING = "streaming"
    VISION = "vision"


class ApiFamily(StrEnum):
    OPENAI_COMPATIBLE = "openai-compatible"
    OLLAMA = "ollama"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"


class ProviderDefinition(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    api_family: ApiFamily
    base_url: str
    display_name: str = ""
    secret_name: str | None = None
    default_headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    local: bool = False
    verify_tls: bool = True

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _PROVIDER_ID.fullmatch(value):
            raise ModelError(f"invalid provider id: {value!r}")
        return value

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.rstrip("/")
        # Operators often paste the full completion endpoint copied from API
        # examples; the client appends /chat/completions itself.
        for suffix in ("/chat/completions",):
            if value.endswith(suffix):
                value = value[: -len(suffix)]
        if not value.startswith(("http://", "https://")):
            raise ModelError(f"provider base_url must be http(s): {value!r}")
        return value


class ModelDefinition(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    provider_id: str
    display_name: str = ""
    api_family: ApiFamily = ApiFamily.OPENAI_COMPATIBLE
    context_limit: int = Field(default=8192, ge=1)
    max_output_tokens: int = Field(default=4096, ge=1)
    capabilities: frozenset[ModelCapability] = Field(default_factory=frozenset)
    cost_input_per_m: float = Field(default=0.0, ge=0.0)
    cost_output_per_m: float = Field(default=0.0, ge=0.0)
    local: bool = False

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _MODEL_ID.fullmatch(value):
            raise ModelError(f"model id must look like <provider>/<model>@v<N>: {value!r}")
        return value

    @property
    def price_known(self) -> bool:
        """Whether the tariff is known; a local model is known to be free.

        A cloud model with no tariff on file is *unknown*, not free — showing
        ``$0.0000`` for it would read as a measurement it never made.
        """
        return self.local or bool(self.cost_input_per_m or self.cost_output_per_m)

    @property
    def model_name(self) -> str:
        return self.id.split("/", 1)[1].rsplit("@", 1)[0]

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            prompt_tokens * self.cost_input_per_m / 1_000_000
            + completion_tokens * self.cost_output_per_m / 1_000_000,
            6,
        )


def parse_model_id(model_id: str) -> tuple[str, str]:
    match = _MODEL_ID.fullmatch(model_id)
    if match is None:
        raise ModelError(f"invalid model id {model_id!r}; expected <provider>/<model>@v<N>")
    return match.group(1), match.group(2)
