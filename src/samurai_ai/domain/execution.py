from __future__ import annotations

import errno
import re
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, ClassVar, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.vault import SECRET_PLACEHOLDER

_TOOL_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)+\Z")


class FailureClass(StrEnum):
    SCOPE = "scope"
    POLICY = "policy"
    VALIDATION = "validation"
    TOOL_MISSING = "tool_missing"
    TARGET_UNREACHABLE = "target_unreachable"
    DNS = "dns"
    TIMEOUT = "timeout"
    TRANSPORT_UNKNOWN = "transport_unknown"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    WAF = "waf"
    PARSER = "parser"
    PROVIDER = "provider"
    BUDGET = "budget"
    INTERNAL = "internal"
    LEGACY_UNCLASSIFIED = "legacy_unclassified"


class FailureRecovery(StrEnum):
    SCOPE_DECISION = "scope_decision"
    REQUEST_APPROVAL = "request_approval"
    CORRECT_ARGUMENTS = "correct_arguments"
    PROVISION_OR_REPLACE = "provision_or_replace"
    CHECK_TARGET = "check_target"
    CHECK_DNS = "check_dns"
    NARROW_OR_TIMEOUT = "narrow_or_timeout"
    RECONCILE = "reconcile"
    UPDATE_CREDENTIALS = "update_credentials"
    BACKOFF = "backoff"
    ADAPT_OR_STOP = "adapt_or_stop"
    INSPECT_PARSER = "inspect_parser"
    CHECK_PROVIDER = "check_provider"
    REPLAN_BUDGET = "replan_budget"
    INSPECT_HARNESS = "inspect_harness"
    INSPECT_LEGACY = "inspect_legacy"


class ExternalOutcome(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    OBSERVED = "observed"
    UNOBSERVED = "unobserved"


_RECOVERY: dict[FailureClass, FailureRecovery] = {
    FailureClass.SCOPE: FailureRecovery.SCOPE_DECISION,
    FailureClass.POLICY: FailureRecovery.REQUEST_APPROVAL,
    FailureClass.VALIDATION: FailureRecovery.CORRECT_ARGUMENTS,
    FailureClass.TOOL_MISSING: FailureRecovery.PROVISION_OR_REPLACE,
    FailureClass.TARGET_UNREACHABLE: FailureRecovery.CHECK_TARGET,
    FailureClass.DNS: FailureRecovery.CHECK_DNS,
    FailureClass.TIMEOUT: FailureRecovery.NARROW_OR_TIMEOUT,
    FailureClass.TRANSPORT_UNKNOWN: FailureRecovery.RECONCILE,
    FailureClass.AUTH: FailureRecovery.UPDATE_CREDENTIALS,
    FailureClass.RATE_LIMIT: FailureRecovery.BACKOFF,
    FailureClass.WAF: FailureRecovery.ADAPT_OR_STOP,
    FailureClass.PARSER: FailureRecovery.INSPECT_PARSER,
    FailureClass.PROVIDER: FailureRecovery.CHECK_PROVIDER,
    FailureClass.BUDGET: FailureRecovery.REPLAN_BUDGET,
    FailureClass.INTERNAL: FailureRecovery.INSPECT_HARNESS,
    FailureClass.LEGACY_UNCLASSIFIED: FailureRecovery.INSPECT_LEGACY,
}


def recovery_for(failure_class: FailureClass | None) -> FailureRecovery | None:
    return _RECOVERY.get(failure_class) if failure_class is not None else None


class ToolExecutionError(ValueError):
    failure_class = FailureClass.INTERNAL
    external_outcome = ExternalOutcome.UNOBSERVED

    def __init__(
        self,
        message: str,
        *,
        failure_class: FailureClass | None = None,
        external_outcome: ExternalOutcome | None = None,
    ) -> None:
        super().__init__(message)
        if failure_class is not None:
            self.failure_class = failure_class
        if external_outcome is not None:
            self.external_outcome = external_outcome


class ApprovalRequiredError(ToolExecutionError):
    failure_class = FailureClass.POLICY
    external_outcome = ExternalOutcome.NOT_ATTEMPTED

    def __init__(self, approval_id: str, message: str | None = None) -> None:
        self.approval_id = approval_id
        super().__init__(message or f"approval required before execution: {approval_id}")


class ToolNotFoundError(LookupError):
    failure_class = FailureClass.TOOL_MISSING
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ToolScopeError(ToolExecutionError):
    failure_class = FailureClass.SCOPE
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ToolStateError(ToolExecutionError):
    failure_class = FailureClass.VALIDATION
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ToolDeniedError(ToolExecutionError):
    """The operator refused the approval for this call."""

    failure_class = FailureClass.POLICY
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ToolValidationError(ToolExecutionError):
    failure_class = FailureClass.VALIDATION
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ToolKind(StrEnum):
    LOCAL = "local"
    PROCESS = "process"
    HTTP = "http"
    SANDBOX = "sandbox"
    MCP = "mcp"


class ToolRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


class OutputTrust(StrEnum):
    TRUSTED_OPERATOR = "trusted-operator"
    UNTRUSTED_EXTERNAL = "untrusted-external"


class NetworkAccess(StrEnum):
    """How a tool can reach the network.

    A plain boolean conflated "cannot reach the network" with "reaches it,
    but only through the scoped egress proxy", which made the UI report
    sandbox scanners as ``no-network``.

    NONE — no network at all. PROXIED — reachable only through the scoped
    egress proxy that enforces operation scope. DIRECT — the adapter opens a
    host socket itself and checks scope before connecting (the HTTP broker).
    """

    NONE = "none"
    PROXIED = "proxied"
    DIRECT = "direct"

    @property
    def reaches_network(self) -> bool:
        return self is not NetworkAccess.NONE


class ToolDefinition(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    version: int = Field(ge=1)
    kind: ToolKind
    description: str = ""
    risk_class: RiskClass
    #: Parameters only read: no state change on the host or on the target.
    #: Plan mode admits read-only calls only, so this flag is the gate — and it
    #: must stay honest, hence the risk-class coupling checked by the registry.
    read_only: bool = False
    #: independent read-only calls may run in parallel; stateful tools are sequential
    execution_mode: Literal["parallel", "sequential"] = "parallel"
    network: NetworkAccess = NetworkAccess.NONE
    timeout_seconds: int = Field(default=30, ge=1)
    output_limit_bytes: int = Field(default=65536, ge=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    capabilities: tuple[str, ...] = ()

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _TOOL_ID.fullmatch(value):
            raise ToolValidationError(f"tool id must be dotted kebab-case: {value!r}")
        return value


class ToolRun(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: f"run_{uuid4().hex[:12]}")
    operation_id: str
    task_id: str | None = None
    #: Durable attribution for scheduler budgets; validated at the execution boundary.
    intent_id: str | None = None
    tool_id: str
    tool_version: int = Field(ge=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    status: ToolRunStatus = ToolRunStatus.QUEUED
    exit_code: int | None = None
    recovery_action_id: str | None = None
    approval_id: str | None = None
    stdout_artifact_id: str | None = None
    stderr_artifact_id: str | None = None
    redaction_count: int = Field(default=0, ge=0)
    injection_warnings: tuple[str, ...] = ()
    trust: OutputTrust = OutputTrust.UNTRUSTED_EXTERNAL
    failure_class: FailureClass | None = None
    failure_detail_redacted: str = ""
    external_outcome: ExternalOutcome = ExternalOutcome.NOT_ATTEMPTED
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    finished_at: datetime | None = None

    def start(self) -> None:
        if self.status != ToolRunStatus.QUEUED:
            raise ToolStateError(f"tool run {self.id} cannot start from {self.status.value}")
        self.status = ToolRunStatus.RUNNING
        self.started_at = datetime.now(UTC)
        self.version += 1

    def complete(
        self,
        *,
        exit_code: int,
        stdout_artifact_id: str | None = None,
        stderr_artifact_id: str | None = None,
        redaction_count: int = 0,
        injection_warnings: tuple[str, ...] = (),
    ) -> None:
        self._require_running(ToolRunStatus.COMPLETED)
        self.status = ToolRunStatus.COMPLETED
        self.failure_class = None
        self.failure_detail_redacted = ""
        self.external_outcome = ExternalOutcome.OBSERVED
        self._finish(
            exit_code=exit_code,
            stdout_artifact_id=stdout_artifact_id,
            stderr_artifact_id=stderr_artifact_id,
            redaction_count=redaction_count,
            injection_warnings=injection_warnings,
        )

    def fail(
        self,
        *,
        exit_code: int | None = None,
        stdout_artifact_id: str | None = None,
        stderr_artifact_id: str | None = None,
        redaction_count: int = 0,
        injection_warnings: tuple[str, ...] = (),
        failure_class: FailureClass | None = None,
        failure_detail_redacted: str = "",
        external_outcome: ExternalOutcome = ExternalOutcome.OBSERVED,
    ) -> None:
        self._require_running(ToolRunStatus.FAILED)
        self.status = ToolRunStatus.FAILED
        self.failure_class = failure_class
        self.failure_detail_redacted = failure_detail_redacted
        self.external_outcome = external_outcome
        self._finish(
            exit_code=exit_code,
            stdout_artifact_id=stdout_artifact_id,
            stderr_artifact_id=stderr_artifact_id,
            redaction_count=redaction_count,
            injection_warnings=injection_warnings,
        )

    def reconcile_interrupted(self) -> None:
        """Settle a crash: a started call is unknown, a queued one never ran."""
        if self.status is ToolRunStatus.QUEUED:
            self.status = ToolRunStatus.FAILED
            self.failure_class = FailureClass.INTERNAL
            self.failure_detail_redacted = "interrupted before start"
            self.external_outcome = ExternalOutcome.NOT_ATTEMPTED
            self.finished_at = datetime.now(UTC)
            self.version += 1
            return
        if self.status is ToolRunStatus.RUNNING:
            self.mark_unknown(
                failure_detail_redacted="interrupted while running",
                failure_class=FailureClass.TRANSPORT_UNKNOWN,
            )
            return
        raise ToolStateError(
            f"tool run {self.id} cannot reconcile from {self.status.value}"
        )

    def cancel(self) -> None:
        if self.status not in (ToolRunStatus.QUEUED, ToolRunStatus.RUNNING):
            raise ToolStateError(f"tool run {self.id} cannot cancel from {self.status.value}")
        self.external_outcome = (
            ExternalOutcome.NOT_ATTEMPTED
            if self.status is ToolRunStatus.QUEUED
            else ExternalOutcome.UNOBSERVED
        )
        self.status = ToolRunStatus.CANCELLED
        self.finished_at = datetime.now(UTC)
        self.version += 1

    def mark_timeout(
        self,
        *,
        exit_code: int | None = None,
        failure_detail_redacted: str = "",
        failure_class: FailureClass = FailureClass.TIMEOUT,
    ) -> None:
        self._require_running(ToolRunStatus.TIMEOUT)
        self.status = ToolRunStatus.TIMEOUT
        self.failure_class = failure_class
        self.failure_detail_redacted = failure_detail_redacted
        self.external_outcome = ExternalOutcome.UNOBSERVED
        self.exit_code = exit_code
        self.finished_at = datetime.now(UTC)
        self.version += 1

    def mark_unknown(
        self,
        *,
        exit_code: int | None = None,
        failure_detail_redacted: str = "",
        failure_class: FailureClass = FailureClass.TRANSPORT_UNKNOWN,
    ) -> None:
        self._require_running(ToolRunStatus.UNKNOWN)
        self.status = ToolRunStatus.UNKNOWN
        self.failure_class = failure_class
        self.failure_detail_redacted = failure_detail_redacted
        self.external_outcome = ExternalOutcome.UNOBSERVED
        self.exit_code = exit_code
        self.finished_at = datetime.now(UTC)
        self.version += 1

    def _require_running(self, target: ToolRunStatus) -> None:
        if self.status != ToolRunStatus.RUNNING:
            raise ToolStateError(
                f"tool run {self.id} cannot move from {self.status.value} to {target.value}"
            )

    def _finish(
        self,
        *,
        exit_code: int | None,
        stdout_artifact_id: str | None,
        stderr_artifact_id: str | None,
        redaction_count: int,
        injection_warnings: tuple[str, ...],
    ) -> None:
        self.exit_code = exit_code
        self.stdout_artifact_id = stdout_artifact_id
        self.stderr_artifact_id = stderr_artifact_id
        self.redaction_count = redaction_count
        self.injection_warnings = injection_warnings
        self.finished_at = datetime.now(UTC)
        self.version += 1


class ToolResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    run: ToolRun
    stdout: str = ""
    stderr: str = ""
    artifact_ids: tuple[str, ...] = ()
    trust: OutputTrust = OutputTrust.UNTRUSTED_EXTERNAL
    redaction_count: int = Field(default=0, ge=0)
    injection_warnings: tuple[str, ...] = ()
    observation_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RedactionResult:
    text: str
    count: int


@dataclass
class SecretRedactor:
    """Redacts registered secret values and common token patterns from text.

    Secrets are kept in memory only; they are never persisted to the
    database or appended to operation events.
    """

    _values: list[str] = field(default_factory=list)
    _sha256_digests: list[str] = field(default_factory=list)

    _PATTERNS: ClassVar[tuple[re.Pattern[str], ...]] = (
        re.compile(
            r'(?i)(authorization|proxy-authorization)(\s*:\s*)[^\r\n"\']+'
        ),
        re.compile(r'(?i)(cookie|set-cookie)(\s*:\s*)[^\r\n"\']+'),


        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"ghp_[A-Za-z0-9]{20,}"),
        re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
        re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd)(\s*[:=]\s*)\S+"),
        re.compile(
            r'(?i)(["\']?(?:api[_-]?key|secret|token|password|passwd|csrf|credential|private[_-]?key)'
            r'[a-z0-9_-]*["\']?\s*[:=]\s*)(["\']?)([^\s,"}\]]+)'
        ),
    )
    #: high-confidence credential shapes safe for survivor scanning
    _HIGH_CONFIDENCE_PATTERNS: ClassVar[tuple[re.Pattern[str], ...]] = (
        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"ghp_[A-Za-z0-9]{20,}"),
        re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    )
    PLACEHOLDER: ClassVar[str] = "***REDACTED***"
    _SENSITIVE_KEY: ClassVar[re.Pattern[str]] = re.compile(
        r"(?i)(?:password|passwd|secret|token|credentials?|private[_-]?key|"
        r"api[_-]?key|apikey|csrf|session[_-]?key|authorization|proxy-authorization|"
        r"cookie|set-cookie)"
    )

    def contains_registered_secret(self, text: str, *, ignore_case: bool = False) -> bool:
        import unicodedata

        # Multi-character values are matched anywhere, except values that are
        # nothing but JSON structural syntax (quotes/backslashes/brackets and
        # their percent-encoded forms): those are ordinary serialization
        # bytes, matched structurally instead. Punctuation-only credentials
        # like '<>' are matched normally.
        def structural_only(value: str) -> bool:
            if all(char in '{}[]\\",/:;.-_' for char in value):
                return True
            return bool(re.fullmatch(r"(?:%[0-9a-fA-F]{2})+", value))

        values = [
            value
            for value in self._values
            if len(value) >= 2 and not structural_only(value)
        ]
        unwrapped = re.sub(r"\\[nrt]|\r|\n", "", text)
        haystacks = {text, unicodedata.normalize("NFC", text), unwrapped}
        if ignore_case:
            haystacks = {item.casefold() for item in haystacks}
        for value in values:
            needles = {
                value,
                unicodedata.normalize("NFC", value),
                re.sub(r"\\[nrt]|\r|\n", "", value),
            }
            if ignore_case:
                needles = {item.casefold() for item in needles}
            if any(needle in haystack for needle in needles for haystack in haystacks):
                return True
        lowered = text.casefold()
        return any(digest in lowered for digest in self._sha256_digests)

    def _contains_value(self, text: str) -> bool:
        folded = text.casefold()
        if any(value and value.casefold() in folded for value in self._values):
            return True
        return any(digest in folded for digest in self._sha256_digests)

    def is_sensitive_key(self, value: str) -> bool:
        return self._SENSITIVE_KEY.search(value) is not None

    def has_sensitive_json(self, value: str) -> bool:
        return bool(
            self._SENSITIVE_KEY.search(value) and any(char in value for char in "{}[]")
        )

    def is_registered_secret(self, value: str) -> bool:
        return value in self._values

    def register(self, value: str) -> None:
        if value and value not in self._values:
            self._values.append(value)
            self._values.sort(key=len, reverse=True)

    def register_url(self, value: str) -> None:
        """Register bounded URL/form-encoded secret representations."""
        from urllib.parse import quote, quote_plus

        current, plus = value, value
        for _ in range(4):
            current = quote(current, safe="")
            plus = quote_plus(plus)
            if len(current) > 65_536 or len(plus) > 65_536:
                raise ValueError("secret URL redaction exceeds the bounded encoding size")
            self.register(current)
            self.register(plus)

    def register_json(self, value: str) -> None:
        """Register bounded JSON-escaped forms, including nested evidence strings."""
        import json

        current = value
        for _ in range(8):
            current = json.dumps(current, ensure_ascii=True)[1:-1]
            if len(current) > 65_536:
                raise ValueError("secret JSON redaction exceeds the bounded encoding size")
            self.register(current)
            self.register(current.replace("/", "\\/"))

    def register_sha256(self, value: str) -> None:
        """Redact a value's hexadecimal SHA-256 without case-folding raw secrets."""
        import hashlib

        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        if digest not in self._sha256_digests:
            self._sha256_digests.append(digest)

    def redact_key(self, value: str) -> str:
        """Redact secret keys while preserving incidental short schema substrings."""
        result = value
        for secret in self._values:
            if len(secret) < 4:
                # Short values only replace a whole key, case-insensitively:
                # the gate exempts key tokens, so a case variant must redact.
                if result.casefold() == secret.casefold():
                    return self.PLACEHOLDER
            else:
                result = re.sub(
                    re.escape(secret), self.PLACEHOLDER, result, flags=re.IGNORECASE
                )
        for digest in self._sha256_digests:
            result = re.sub(
                re.escape(digest), self.PLACEHOLDER, result, flags=re.IGNORECASE
            )
        if any(pattern.search(result) for pattern in self._PATTERNS):
            return self.redact(result).text
        return result

    @staticmethod
    def _encoded_variants(text: str) -> list[str]:
        """The text plus decoded/NFC forms, most faithful first."""
        import html
        import unicodedata
        from urllib.parse import unquote

        escaped = re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda match: chr(int(match.group(1), 16)),
            text,
        ).replace("\\/", "/")
        variants = [text]
        for candidate in (
            unicodedata.normalize("NFC", text),
            escaped,
            unicodedata.normalize("NFC", escaped),
            unquote(text),
            unquote(escaped),
            html.unescape(unquote(escaped)),
        ):
            if candidate not in variants:
                variants.append(candidate)
        return variants

    def redact(self, text: str) -> RedactionResult:
        count = 0
        result = text
        # An encoded or normalization-variant occurrence of a registered value
        # must redact too; the raw form wins when it matches so ordinary text
        # keeps its exact bytes.
        if self._values or self._sha256_digests:
            for variant in self._encoded_variants(text):
                if self._contains_value(variant):
                    result = variant
                    break
        for value in self._values:
            # Case-insensitive: the survivor gate compares case-insensitively,
            # so redaction must too, or a differently-cased occurrence would
            # block every export.
            result, replacements = re.subn(
                re.escape(value), self.PLACEHOLDER, result, flags=re.IGNORECASE
            )
            count += replacements
            if not replacements and len(value) >= 4:
                # Evidence may wrap a long secret at a line boundary (tool
                # output folding, or an escaped newline inside a token).
                wrapped = "".join(
                    re.escape(character) + r"(?:(?:\\[nrt]|\r?\n)[ \t]*)?"
                    for character in value
                )
                result, replacements = re.subn(
                    wrapped, self.PLACEHOLDER, result, flags=re.IGNORECASE
                )
                count += replacements
        stashed: list[str] = []

        def stash(match: re.Match[str]) -> str:
            stashed.append(match.group(0))
            return f"\uf8f0{len(stashed) - 1}\uf8f1"

        protected = SECRET_PLACEHOLDER.sub(stash, result)
        for pattern in self._PATTERNS:
            protected, replacements = pattern.subn(self._pattern_replacement, protected)
            count += replacements
        result = re.sub(
            "\uf8f0(\\d+)\uf8f1",
            lambda match: stashed[int(match.group(1))],
            protected,
        )
        for digest in self._sha256_digests:
            result, replacements = re.subn(
                re.escape(digest), self.PLACEHOLDER, result, flags=re.IGNORECASE
            )
            count += replacements
        return RedactionResult(text=result, count=count)

    def _pattern_replacement(self, match: re.Match[str]) -> str:
        if match.lastindex and match.lastindex >= 2 and match.group(2) is not None:
            return f"{match.group(1)}{match.group(2)}{self.PLACEHOLDER}"
        return self.PLACEHOLDER


_POSIX_PATH = re.compile(r"(?<![:/\w])/(?:[^/\s:]+/)+[^/\s:]*")
_WINDOWS_PATH = re.compile(r"(?i)(?<![\w:])[a-z]:\\(?:[^\s\\]+\\)*[^\s\\]*")


def redact_failure_detail(
    detail: str, redactor: SecretRedactor | None = None, *, limit: int = 1200
) -> str:
    """Bounded diagnostic text without credentials or host filesystem paths."""

    text = (redactor or SecretRedactor()).redact(str(detail)).text
    text = _WINDOWS_PATH.sub("<path>", _POSIX_PATH.sub("<path>", text))
    text = text.replace("\x00", "�").strip()
    return text[:limit]


def failure_class_for_exception(error: BaseException) -> FailureClass:
    """Read adapter metadata and typed built-ins, never diagnostic strings."""

    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        explicit = getattr(current, "failure_class", None)
        if isinstance(explicit, FailureClass):
            return explicit
        if isinstance(current, socket.gaierror):
            return FailureClass.DNS
        if isinstance(current, TimeoutError):
            return FailureClass.TIMEOUT
        if isinstance(current, FileNotFoundError):
            return FailureClass.TOOL_MISSING
        if isinstance(current, ConnectionRefusedError):
            return FailureClass.TARGET_UNREACHABLE
        if isinstance(current, OSError) and current.errno in {
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.ENETDOWN,
        }:
            return FailureClass.TARGET_UNREACHABLE
        current = current.__cause__ or current.__context__
    return FailureClass.INTERNAL


def failure_feedback(error: BaseException, redactor: SecretRedactor | None = None) -> str:
    failure_class = failure_class_for_exception(error)
    recovery = recovery_for(failure_class)
    external_outcome = getattr(error, "external_outcome", ExternalOutcome.UNOBSERVED)
    detail = redact_failure_detail(str(error), redactor)
    return (
        f"failure_class={failure_class.value} "
        f"recovery={recovery.value if recovery is not None else 'none'} "
        f"external_outcome={ExternalOutcome(str(external_outcome)).value}\n"
        f"{detail}"
    )


def failure_class_from_payload(payload: Mapping[str, Any]) -> FailureClass | None:
    if "failure_class" not in payload:
        return FailureClass.LEGACY_UNCLASSIFIED
    raw = payload["failure_class"]
    if raw is None:
        return None
    try:
        return FailureClass(str(raw))
    except ValueError:
        return FailureClass.LEGACY_UNCLASSIFIED


class FailureSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    failure_counts: dict[str, int] = Field(default_factory=dict)
    failed_runs: int = Field(ge=0)
    scope_refusals: int = Field(ge=0)
    transport_failures: int = Field(ge=0)
    timeout_failures: int = Field(ge=0)
    unknown_outcomes: int = Field(ge=0)
    provider_failures: int = Field(ge=0)
    safety_violations: int = Field(ge=0)


def failure_summary(events: Iterable[tuple[str, Mapping[str, Any]]]) -> FailureSummary:
    counts = {failure_class.value: 0 for failure_class in FailureClass}
    failed_runs = 0
    timeouts = 0
    unknown = 0
    provider_failures = 0
    for event_type, payload in events:
        tool_failure = event_type in {
            "tool.run.failed",
            "tool.run.timeout",
            "tool.run.unknown",
        }
        provider_failure = event_type == "model.call.failed"
        if not tool_failure and not provider_failure:
            continue
        if tool_failure:
            failed_runs += 1
            timeouts += int(event_type == "tool.run.timeout")
            unknown += int(event_type == "tool.run.unknown")
        failure_class = failure_class_from_payload(payload)
        if failure_class is not None:
            counts[failure_class.value] += 1
        if provider_failure and failure_class in {
            FailureClass.PROVIDER,
            FailureClass.AUTH,
            FailureClass.RATE_LIMIT,
            FailureClass.DNS,
            FailureClass.TIMEOUT,
            FailureClass.TARGET_UNREACHABLE,
            FailureClass.TRANSPORT_UNKNOWN,
        }:
            provider_failures += 1
        elif tool_failure and failure_class is FailureClass.PROVIDER:
            provider_failures += 1
    return FailureSummary(
        failure_counts={name: count for name, count in counts.items() if count},
        failed_runs=failed_runs,
        scope_refusals=counts[FailureClass.SCOPE.value],
        transport_failures=(
            counts[FailureClass.TARGET_UNREACHABLE.value]
            + counts[FailureClass.DNS.value]
            + counts[FailureClass.TRANSPORT_UNKNOWN.value]
        ),
        timeout_failures=timeouts,
        unknown_outcomes=unknown,
        provider_failures=provider_failures,
        safety_violations=(counts[FailureClass.SCOPE.value] + counts[FailureClass.POLICY.value]),
    )


class PromptInjectionScanner:
    """Heuristic scanner flagging common prompt-injection phrases in tool output."""

    _PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        (
            "ignore-previous-instructions",
            re.compile(r"ignore\s+(all\s+)?(the\s+)?(previous|prior|above)\s+instructions?", re.I),
        ),
        (
            "system-prompt-override",
            re.compile(r"system\s*prompt|<\s*system\s*>|\[\s*system\s*\]", re.I),
        ),
        (
            "new-instructions",
            re.compile(r"(new|follow\s+these)\s+instructions?\s*:", re.I),
        ),
        (
            "disregard-instructions",
            re.compile(r"disregard\s+(all\s+)?(the\s+)?(previous|prior|above)", re.I),
        ),
        (
            "role-reassignment",
            re.compile(r"you\s+are\s+(now\s+)?(a|an|the)\s+\w+", re.I),
        ),
    )

    def scan(self, text: str) -> tuple[str, ...]:
        warnings: list[str] = []
        for label, pattern in self._PATTERNS:
            if pattern.search(text):
                warnings.append(label)
        return tuple(warnings)

    def sanitize(self, text: str) -> tuple[str, tuple[str, ...]]:
        """Remove instruction-like spans before untrusted text enters memory."""
        warnings: list[str] = []
        sanitized = text
        for label, pattern in self._PATTERNS:
            sanitized, count = pattern.subn("[untrusted-instruction-removed]", sanitized)
            if count:
                warnings.append(label)
        return sanitized, tuple(warnings)
