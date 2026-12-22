"""Bounded contracts for read-only, single-parameter differential probes."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

MAX_PROBE_BODY_BYTES = 65_536
MAX_PROBE_BODY_CHARS = 65_536

_BoundedId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
    ),
]
_BoundedText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
_ParameterName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
    ),
]
_ProbeValue = Annotated[str, StringConstraints(max_length=4096)]
_FORBIDDEN_HEADERS = {
    "connection",
    "content-length",
    "cookie",
    "expect",
    "host",
    "set-cookie",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class ProbeLocation(StrEnum):
    QUERY = "query"
    HEADER = "header"
    BODY = "body"


class ProbeRequestRole(StrEnum):
    BASELINE = "baseline"
    CONTROL = "control"
    MUTATION = "mutation"


class ProbeSignal(StrEnum):
    NONE = "none"
    STATUS = "status"
    CONTENT = "content"
    TIMING = "timing"
    MIXED = "mixed"


class _StrictModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProbeSpec(_StrictModel):
    id: _BoundedId
    target: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    parameter: _ParameterName
    location: ProbeLocation
    control_value: _ProbeValue
    mutation_value: _ProbeValue
    rationale: _BoundedText
    read_only: StrictBool = True

    @field_validator("target")
    @classmethod
    def validate_target(cls, value: str) -> str:
        if any(character in value for character in "\x00\r\n"):
            raise ValueError("probe target must be a single-line URL")
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("probe target is not a valid URL") from exc
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("probe target must be an absolute HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("probe target must not contain credentials")
        if parsed.fragment:
            raise ValueError("probe target must not contain a fragment")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("probe target port is invalid")
        return value

    @model_validator(mode="after")
    def validate_safety(self) -> ProbeSpec:
        if not self.read_only:
            raise ValueError("differential probes must be read-only")
        if self.control_value == self.mutation_value:
            raise ValueError("control and mutation values must differ")
        if any(
            character in value
            for value in (self.control_value, self.mutation_value)
            for character in "\x00\r\n"
        ):
            raise ValueError("probe values must be single-line text")
        if self.location is ProbeLocation.HEADER:
            lowered = self.parameter.casefold()
            if lowered in _FORBIDDEN_HEADERS or not self.parameter.replace("-", "").isalnum():
                raise ValueError("probe header is managed or outside the closed alphabet")
        return self


class ProbeResponse(_StrictModel):
    status: int = Field(ge=100, le=599)
    body: bytes = Field(default=b"", max_length=MAX_PROBE_BODY_BYTES)
    body_text: str = Field(default="", max_length=MAX_PROBE_BODY_CHARS)
    elapsed_ms: float = Field(ge=0, le=86_400_000)
    content_type: str = Field(default="", max_length=255)

    @model_validator(mode="before")
    @classmethod
    def synchronize_body(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        body = data.get("body")
        text = data.get("body_text")
        if body is None and isinstance(text, str):
            data["body"] = text.encode()
        elif text is None and isinstance(body, bytes):
            data["body_text"] = body.decode("utf-8", errors="replace")
        return data

    @field_validator("content_type")
    @classmethod
    def normalize_content_type(cls, value: str) -> str:
        if "\r" in value or "\n" in value or "\x00" in value:
            raise ValueError("content type must be a single-line value")
        return value.strip().casefold()

    @model_validator(mode="after")
    def validate_body_pair(self) -> ProbeResponse:
        if self.body_text != self.body.decode("utf-8", errors="replace"):
            raise ValueError("body and body_text describe different responses")
        return self


class ProbeAssessment(_StrictModel):
    signal: ProbeSignal
    information_gain: int = Field(ge=0, le=3)
    summary: _BoundedText


class ProbeRequest(_StrictModel):
    """A labelled request envelope; execution remains with the governed web tool."""

    role: ProbeRequestRole
    params: dict[str, Any]


__all__ = [
    "MAX_PROBE_BODY_BYTES",
    "MAX_PROBE_BODY_CHARS",
    "ProbeAssessment",
    "ProbeLocation",
    "ProbeRequest",
    "ProbeRequestRole",
    "ProbeResponse",
    "ProbeSignal",
    "ProbeSpec",
]
