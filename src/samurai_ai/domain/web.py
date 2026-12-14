"""Typed WebSession state; persisted records never carry cookies or credentials."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.execution import ExternalOutcome, FailureClass, SecretRedactor
from samurai_ai.domain.scope import ScopeContract


class WebAction(StrEnum):
    OPEN = "open"
    NAVIGATE = "navigate"
    CLICK = "click"
    FILL = "fill"
    SUBMIT = "submit"
    WAIT = "wait"
    REQUEST = "request"
    REPLAY = "replay"
    SNAPSHOT = "snapshot"
    CLOSE = "close"


class WebSessionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    EXPIRED = "expired"


class WebSessionRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    name: str
    status: WebSessionStatus = WebSessionStatus.OPEN
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RequestTemplate(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    version: int = Field(default=1, ge=1)
    method: str
    url: str
    body: str = ""
    headers: dict[str, str] = Field(default_factory=dict, max_length=32)
    redacted: bool = True


class RequestTemplateRecord(BaseModel):
    """A redacted immutable replay snapshot; it grants no live session authority."""

    model_config = ConfigDict(frozen=True)

    operation_id: str
    session_id: str
    source_run_id: str
    template: RequestTemplate
    sha256: str = Field(min_length=64, max_length=64)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def request_template_is_redacted(template: RequestTemplate) -> bool:
    serialized = template.model_dump_json()
    return SecretRedactor.PLACEHOLDER in serialized or "[redacted]" in serialized


class LinkState(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str = ""
    href: str


class FormState(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: str = ""
    method: str = "GET"
    fields: dict[str, str] = Field(default_factory=dict)


@dataclass
class AuthContext:
    name: str
    identity_id: str = ""
    cookies: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    credentials: dict[str, str] = field(default_factory=dict)
    current_url: str = ""
    text: str = ""
    links: list[LinkState] = field(default_factory=list)
    forms: list[FormState] = field(default_factory=list)
    fills: dict[str, str] = field(default_factory=dict)
    secrets: set[str] = field(default_factory=set)


@dataclass
class WebSessionState:
    id: str
    operation_id: str
    name: str
    scope: ScopeContract
    contexts: dict[str, AuthContext] = field(default_factory=dict)
    status: WebSessionStatus = WebSessionStatus.OPEN
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    request_budget: int = 100
    requests_used: int = 0
    min_interval_seconds: float = 0.05
    last_request_at: float = 0.0
    unknown_requests: set[str] = field(default_factory=set)
    templates: dict[str, RequestTemplate] = field(default_factory=dict)
    backend: Any = None


class WebActionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    action: WebAction
    auth_context: str
    status: str
    url: str = ""
    text: str = ""
    links: tuple[LinkState, ...] = ()
    forms: tuple[FormState, ...] = ()
    template_id: str | None = None
    template: RequestTemplate | None = None
    request_headers: dict[str, str] = Field(default_factory=dict)
    requests_used: int = 0
    request_budget: int = 100
    traffic: tuple[dict[str, Any], ...] = ()
    secrets: tuple[str, ...] = ()
    unknown: bool = False
    failure_class: FailureClass | None = None
    external_outcome: ExternalOutcome = ExternalOutcome.OBSERVED

    def public(self) -> dict[str, Any]:
        """Model/operator payload; secrets and raw traffic stay on the boundary."""
        return self.model_dump(exclude={"traffic", "secrets", "template"}, mode="json")


__all__ = [
    "AuthContext",
    "FormState",
    "LinkState",
    "RequestTemplate",
    "RequestTemplateRecord",
    "request_template_is_redacted",
    "WebAction",
    "WebActionResult",
    "WebSessionRecord",
    "WebSessionState",
    "WebSessionStatus",
]
