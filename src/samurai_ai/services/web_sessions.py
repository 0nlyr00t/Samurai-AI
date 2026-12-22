"""In-process governed WebSession authority over scoped raw HTTP and DOM state."""

from __future__ import annotations

import asyncio
import hashlib
import http.cookies
import json
import re
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from typing import Any
from uuid import uuid4

from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    ToolExecutionError,
    ToolScopeError,
    ToolStateError,
    ToolValidationError,
)
from samurai_ai.domain.web import (
    AuthContext,
    FormState,
    LinkState,
    RequestTemplate,
    WebAction,
    WebActionResult,
    WebSessionRecord,
    WebSessionState,
    WebSessionStatus,
    request_template_is_redacted,
)
from samurai_ai.execution.http import HttpEgressBroker, HttpObservedResponse
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.web_sessions import WebSessionRepository

_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
_MAX_TEXT = 8000
_MAX_LINKS = 32
_MAX_FORMS = 16
_MAX_WAIT = 30.0
_MAX_HEADERS = 32
_FORBIDDEN_HEADERS = {
    "host", "content-length", "connection", "transfer-encoding", "trailer",
    "upgrade", "expect", "set-cookie", "cookie",
}
_SENSITIVE_HEADERS = {
    "authorization", "proxy-authorization", "x-api-key", "api-key", "x-auth-token",
}
_SENSITIVE_JSON_KEYS = re.compile(
    r"(?i)(password|passwd|secret|token|credential|api[_-]?key|authorization|cookie|session)"
)


class WebSessionError(ToolExecutionError):
    failure_class = FailureClass.VALIDATION
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class WebSessionNotFoundError(WebSessionError):
    pass


class _DOMParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.text_parts: list[str] = []
        self.links: list[LinkState] = []
        self.forms: list[FormState] = []
        self.subresources: list[str] = []
        self._link_href = ""
        self._link_text: list[str] = []
        self._form: dict[str, Any] | None = None
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if tag in ("script", "style"):
            self._ignored += 1
        if tag in ("img", "script", "iframe") and values.get("src"):
            self.subresources.append(values["src"])
        if tag == "link" and values.get("href"):
            self.subresources.append(values["href"])
        if tag == "a" and values.get("href"):
            self._link_href = values["href"]
            self._link_text = []
        if tag == "form":
            self._form = {
                "action": values.get("action", ""),
                "method": values.get("method", "GET").upper(),
                "fields": {},
            }
        if tag in ("input", "textarea") and self._form is not None:
            name = values.get("name", "")
            if name:
                self._form["fields"][name] = values.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._ignored:
            self._ignored -= 1
        if tag == "a" and self._link_href:
            self.links.append(
                LinkState(
                    text=" ".join("".join(self._link_text).split())[:200],
                    href=self._link_href,
                )
            )
            self._link_href = ""
            self._link_text = []
        if tag == "form" and self._form is not None:
            self.forms.append(FormState(**self._form))
            self._form = None

    def handle_data(self, data: str) -> None:
        if self._ignored:
            return
        text = " ".join(data.split())
        if text:
            self.text_parts.append(text)
        if self._link_href:
            self._link_text.append(data)


class WebSessionService:
    def __init__(
        self,
        operations: OperationService,
        repository: WebSessionRepository,
        *,
        broker_factory: Callable[[Any], HttpEgressBroker] = HttpEgressBroker,
        request_timeout_seconds: float = 10.0,
    ) -> None:
        self.operations = operations
        self.repository = repository
        self.broker_factory = broker_factory
        self.request_timeout_seconds = request_timeout_seconds
        self._sessions: dict[str, WebSessionState] = {}

    async def execute(self, operation_id: str, params: dict[str, Any]) -> WebActionResult:
        action = WebAction(str(params["action"]))
        if action is WebAction.OPEN:
            session = self._open(operation_id, params)
        else:
            session = self._get(operation_id, str(params.get("session_id", "")))
        async with _locked(session):
            if action is not WebAction.CLOSE:
                self._require_open(session)
            context_name = str(params.get("auth_context") or "default")
            if action is WebAction.OPEN:
                context = session.contexts[context_name]
                return self._result(session, context, action, "open")
            if action is WebAction.CLOSE:
                return self._close(session, context_name)
            context = self._context(session, context_name)
            if action is WebAction.NAVIGATE:
                return await self._request(
                    session, context, action, "GET", str(params.get("url", "")), None, params
                )
            if action is WebAction.CLICK:
                return await self._click(session, context, params)
            if action is WebAction.FILL:
                return self._fill(session, context, params)
            if action is WebAction.SUBMIT:
                return await self._submit(session, context, params)
            if action is WebAction.REQUEST:
                return await self._request(
                    session,
                    context,
                    action,
                    str(params.get("method", "GET")).upper(),
                    str(params.get("url", "")),
                    str(params.get("body", "")).encode(),
                    params,
                )
            if action is WebAction.REPLAY:
                return await self._replay(session, context, params)
            if action is WebAction.WAIT:
                seconds = float(params.get("wait_seconds") or 0)
                await asyncio.sleep(min(max(0.0, seconds), _MAX_WAIT))
                return self._result(session, context, action, "waiting-complete")
            if action is WebAction.SNAPSHOT:
                return self._result(session, context, action, "snapshot")
            raise ToolValidationError(f"unsupported web session action {action.value}")

    def _open(self, operation_id: str, params: dict[str, Any]) -> WebSessionState:
        operation = self.operations.get(operation_id)
        session_id = str(params.get("session_id") or "")
        if session_id:
            session = self._get(operation_id, session_id)
            self._require_open(session)
        else:
            name = str(params.get("name") or "main")
            if not _NAME.fullmatch(name):
                raise ToolValidationError("web session name must be a bounded slug")
            session = WebSessionState(
                id=f"web_{uuid4().hex[:16]}",
                operation_id=operation_id,
                name=name,
                scope=operation.scope,
            )
            self._sessions[session.id] = session
            self.repository.add(
                WebSessionRecord(id=session.id, operation_id=operation_id, name=name)
            )
        context_name = str(params.get("auth_context") or "default")
        if not _NAME.fullmatch(context_name):
            raise ToolValidationError("auth context must be a bounded slug")
        if context_name in session.contexts:
            raise ToolValidationError(f"auth context {context_name!r} already exists")
        identity_id = str(params.get("identity_id") or "")
        if identity_id and not _NAME.fullmatch(identity_id):
            raise ToolValidationError("identity_id must be a bounded slug")
        context = AuthContext(name=context_name, identity_id=identity_id)
        for key in ("username", "password"):
            value = str(params.get(key) or "")
            if value:
                context.credentials[key] = value
                context.secrets.add(value)
        session.contexts[context_name] = context
        return session

    def request_template(
        self, operation_id: str, session_id: str, template_id: str
    ) -> RequestTemplate:
        session = self._get(operation_id, session_id)
        self._require_open(session)
        template = session.templates.get(template_id)
        if template is None:
            raise ToolValidationError("verification request template is unavailable")
        return template

    def restore_template(
        self, operation_id: str, session_id: str, template: RequestTemplate
    ) -> None:
        """Rebind validated non-secret request data without restoring session authority."""
        session = self._get(operation_id, session_id)
        self._require_open(session)
        if not _NAME.fullmatch(template.id) or template.version < 1:
            raise ToolValidationError("restored request template identity is invalid")
        self._check_scope(session, template.url, "template restore")
        _validated_headers(template.headers)
        if request_template_is_redacted(template):
            raise ToolValidationError("redacted request templates cannot be restored")
        existing = session.templates.get(template.id)
        if existing is not None and existing != template:
            raise ToolValidationError("restored request template conflicts with live state")
        session.templates[template.id] = template

    def identity_id(self, operation_id: str, session_id: str, context_name: str) -> str:
        session = self._get(operation_id, session_id)
        self._require_open(session)
        return self._context(session, context_name).identity_id

    def contexts(self, operation_id: str, session_id: str) -> tuple[tuple[str, str], ...]:
        """Bounded role metadata for independent verification planning."""
        session = self._get(operation_id, session_id)
        return tuple(
            sorted(
                (name, context.identity_id)
                for name, context in session.contexts.items()
            )
        )

    def templates(
        self, operation_id: str, session_id: str
    ) -> tuple[RequestTemplate, ...]:
        session = self._get(operation_id, session_id)
        return tuple(
            sorted(session.templates.values(), key=lambda item: (item.id, item.version))
        )

    def auth_fingerprint(self, operation_id: str, session_id: str, context_name: str) -> str:
        session = self._get(operation_id, session_id)
        self._require_open(session)
        context = self._context(session, context_name)
        material = sorted(
            [(f"credential:{key}", value) for key, value in context.credentials.items()]
            + [(f"cookie:{key}", value[2]) for key, value in context.cookies.items()]
        )
        if not material:
            return ""
        serialized = "\n".join(f"{len(key)}:{key}{len(value)}:{value}" for key, value in material)
        return hashlib.sha256(serialized.encode()).hexdigest()

    def _get(self, operation_id: str, session_id: str) -> WebSessionState:
        session = self._sessions.get(session_id)
        if session is None or session.operation_id != operation_id:
            record = self.repository.get(operation_id, session_id)
            if record is not None and record.status is WebSessionStatus.OPEN:
                self.repository.save_status(record, WebSessionStatus.EXPIRED)
            raise WebSessionNotFoundError(
                "web session authority is absent; open a new session after restart"
            )
        return session

    @staticmethod
    def _require_open(session: WebSessionState) -> None:
        if session.status is not WebSessionStatus.OPEN:
            raise WebSessionError("web session is closed")

    @staticmethod
    def _context(session: WebSessionState, name: str) -> AuthContext:
        context = session.contexts.get(name)
        if context is None:
            raise WebSessionNotFoundError(f"auth context {name!r} is not open")
        return context

    async def _click(
        self, session: WebSessionState, context: AuthContext, params: dict[str, Any]
    ) -> WebActionResult:
        selector = str(params.get("selector") or "").strip()
        link = next(
            (
                item
                for item in context.links
                if selector == item.href or selector.casefold() == item.text.casefold()
            ),
            None,
        )
        if link is None:
            raise ToolValidationError("click selector does not match a current DOM link")
        url = urllib.parse.urljoin(context.current_url, link.href)
        return await self._request(session, context, WebAction.CLICK, "GET", url, None, params)

    def _fill(
        self,
        session: WebSessionState,
        context: AuthContext,
        params: dict[str, Any],
    ) -> WebActionResult:
        field = str(params.get("field") or "")
        if not any(field in form.fields for form in context.forms):
            raise ToolValidationError(f"field {field!r} is absent from current forms")
        value = str(params.get("value") or "")
        context.fills[field] = value
        context.secrets.add(value)
        return self._result(session, context, WebAction.FILL, "filled")

    async def _submit(
        self, session: WebSessionState, context: AuthContext, params: dict[str, Any]
    ) -> WebActionResult:
        selector = str(params.get("form") or "0")
        form: FormState | None = None
        if selector.isdigit():
            index = int(selector)
            if 0 <= index < len(context.forms):
                form = context.forms[index]
        else:
            form = next((item for item in context.forms if item.action == selector), None)
        if form is None:
            raise ToolValidationError("submit form is absent from current DOM")
        values = {**form.fields, **context.fills}
        for key, value in context.credentials.items():
            if key in values and not values[key]:
                values[key] = value
        for value in values.values():
            if value:
                context.secrets.add(value)
        action = urllib.parse.urljoin(context.current_url, form.action)
        self._check_scope(session, action, "form action")
        method = form.method.upper()
        if method == "GET":
            query = urllib.parse.urlencode(values)
            action = action + ("&" if "?" in action else "?") + query
            return await self._request(
                session, context, WebAction.SUBMIT, "GET", action, None, params
            )
        if method != "POST":
            raise ToolValidationError("only GET/POST forms are supported")
        body = urllib.parse.urlencode(values).encode()
        return await self._request(session, context, WebAction.SUBMIT, "POST", action, body, params)

    async def _replay(
        self, session: WebSessionState, context: AuthContext, params: dict[str, Any]
    ) -> WebActionResult:
        template_id = str(params.get("template_id") or "")
        template = session.templates.get(template_id)
        if template is None:
            raise ToolValidationError("request template is unavailable in this live session")
        expected_version = params.get("template_version")
        if expected_version is not None and template.version != expected_version:
            raise ToolValidationError("request template version changed before replay")
        if request_template_is_redacted(template):
            raise ToolValidationError(
                "redacted secret-bearing template requires a new explicit request"
            )
        replay_params = {
            **params,
            "headers": template.headers,
            "_replay_template": template,
        }
        return await self._request(
            session,
            context,
            WebAction.REPLAY,
            template.method,
            template.url,
            template.body.encode() if template.method == "POST" else None,
            replay_params,
        )

    async def _request(
        self,
        session: WebSessionState,
        context: AuthContext,
        action: WebAction,
        method: str,
        url: str,
        body: bytes | None,
        params: dict[str, Any],
    ) -> WebActionResult:
        if method not in ("GET", "HEAD", "POST"):
            raise ToolValidationError("WebSession allows GET/HEAD/POST only")
        if method != "POST":
            body = None
        elif body is None:
            body = b""
        self._check_scope(session, url, action.value)
        custom_headers = _validated_headers(params.get("headers"))
        for value in params.get("_web_secret_values", ()):
            if isinstance(value, str) and value:
                context.secrets.add(value)
        for name, value in custom_headers.items():
            if name.casefold() in _SENSITIVE_HEADERS:
                context.secrets.add(value)
        fingerprint = _fingerprint(method, url, body or b"")
        if method == "POST" and fingerprint in session.unknown_requests:
            return self._result(
                session,
                context,
                action,
                "unknown-not-replayed",
                url=url,
                unknown=True,
                failure_class=FailureClass.TRANSPORT_UNKNOWN,
                external_outcome=ExternalOutcome.UNOBSERVED,
            )
        if session.requests_used >= session.request_budget:
            raise ToolStateError("web session request budget is exhausted")
        if body:
            _register_json_secrets(context, body)
        elapsed = time.monotonic() - session.last_request_at
        if session.last_request_at and elapsed < session.min_interval_seconds:
            await asyncio.sleep(session.min_interval_seconds - elapsed)
        observed: list[dict[str, Any]] = []

        def on_response(response: HttpObservedResponse) -> None:
            self._cookies(context, response)
            location = next(
                (value for name, value in response.headers if name.casefold() == "location"),
                "",
            )
            if location:
                next_url = urllib.parse.urljoin(response.url, location)
                if _origin(response.url) != _origin(next_url):
                    headers.clear()
                next_cookies = self._cookie_headers(context, next_url)
                if next_cookies:
                    headers.update(next_cookies)
                else:
                    headers.pop("Cookie", None)
            observed.append(
                {
                    "method": response.method,
                    "url": response.url,
                    "status": response.status,
                    "request_body": response.request_body.decode("utf-8", errors="replace"),
                    "response_body": response.body.decode("utf-8", errors="replace"),
                    "content_type": dict(response.headers).get("Content-Type", ""),
                }
            )

        headers = self._cookie_headers(context, url)
        if method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers.update(custom_headers)
        max_redirects = int(params.get("max_redirects", 3))
        broker = self.broker_factory(session.scope)
        try:
            response = await asyncio.to_thread(
                broker.fetch,
                url,
                method=method,
                body=body,
                headers=headers,
                timeout=min(
                    self.request_timeout_seconds,
                    float(params.get("_timeout_seconds") or self.request_timeout_seconds),
                ),
                max_bytes=262144,
                max_redirects=max_redirects,
                on_response=on_response,
            )
        except ToolExecutionError as exc:
            session.requests_used += max(1, len(observed))
            session.last_request_at = time.monotonic()
            unknown = exc.external_outcome is ExternalOutcome.UNOBSERVED
            if method == "POST" and unknown:
                session.unknown_requests.add(fingerprint)
            return self._result(
                session,
                context,
                action,
                "unknown" if unknown else "failed",
                url=url,
                text=str(exc),
                traffic=observed,
                unknown=unknown,
                failure_class=exc.failure_class,
                external_outcome=exc.external_outcome,
            )
        session.requests_used += max(1, len(observed))
        session.last_request_at = time.monotonic()
        context.current_url = response.url
        parser = _DOMParser()
        content_type = dict(response.headers).get("Content-Type", "")
        if "html" in content_type or response.body.lstrip().startswith(b"<"):
            parser.feed(response.body.decode("utf-8", errors="replace"))
        context.text = " ".join(parser.text_parts)[:_MAX_TEXT]
        context.links = parser.links[:_MAX_LINKS]
        context.forms = parser.forms[:_MAX_FORMS]
        context.fills.clear()
        for resource in parser.subresources:
            target = urllib.parse.urljoin(response.url, resource)
            decision = session.scope.evaluate(target)
            if not decision.allowed:
                return self._result(
                    session,
                    context,
                    action,
                    "failed-subresource-scope",
                    url=response.url,
                    traffic=observed,
                    failure_class=FailureClass.SCOPE,
                    external_outcome=ExternalOutcome.OBSERVED,
                    text=f"blocked out-of-scope subresource origin: {target}",
                )
        save_as = str(params.get("save_as") or "")
        if save_as:
            if not _NAME.fullmatch(save_as):
                raise ToolValidationError("request template name must be a bounded slug")
            previous = session.templates.get(save_as)
            session.templates[save_as] = RequestTemplate(
                id=save_as,
                version=previous.version + 1 if previous else 1,
                method=method,
                url=_redact(context, url),
                body=_redact(context, (body or b"").decode("utf-8", errors="replace")),
                headers={name: _redact(context, value) for name, value in custom_headers.items()},
            )
        result_template = (
            session.templates[save_as] if save_as else params.get("_replay_template")
        )
        return self._result(
            session,
            context,
            action,
            "observed",
            url=response.url,
            traffic=observed,
            template_id=result_template.id if result_template else None,
            template=result_template,
            request_headers={
                name: _redact(context, value) for name, value in custom_headers.items()
            },
        )

    def _close(self, session: WebSessionState, context_name: str) -> WebActionResult:
        backend = session.backend
        close = getattr(backend, "close", None)
        if callable(close):
            close()
        for context in session.contexts.values():
            context.cookies.clear()
            context.credentials.clear()
            context.fills.clear()
            context.secrets.clear()
            context.forms.clear()
            context.links.clear()
            context.text = ""
        session.contexts.clear()
        session.templates.clear()
        session.unknown_requests.clear()
        session.status = WebSessionStatus.CLOSED
        record = self.repository.get(session.operation_id, session.id)
        if record is not None:
            self.repository.save_status(record, WebSessionStatus.CLOSED)
        return WebActionResult(
            session_id=session.id,
            action=WebAction.CLOSE,
            auth_context=context_name,
            status="closed",
        )

    def _result(
        self,
        session: WebSessionState,
        context: AuthContext,
        action: WebAction,
        status: str,
        **kwargs: Any,
    ) -> WebActionResult:
        return self._result_for(session, context, action, status, **kwargs)

    def _result_for(
        self,
        session: WebSessionState,
        context: AuthContext,
        action: WebAction,
        status: str,
        **kwargs: Any,
    ) -> WebActionResult:
        forms = tuple(
            form.model_copy(
                update={
                    "action": _redact(context, form.action),
                    "fields": {
                        name: _redact(context, value) for name, value in form.fields.items()
                    },
                }
            )
            for form in context.forms
        )
        secrets = tuple(sorted({value for value in context.secrets if value}))
        return WebActionResult(
            session_id=session.id,
            action=action,
            auth_context=context.name,
            status=status,
            url=_redact(context, str(kwargs.get("url", context.current_url))),
            text=_redact(context, str(kwargs.get("text", context.text)))[:_MAX_TEXT],
            links=tuple(
                LinkState(text=_redact(context, link.text), href=_redact(context, link.href))
                for link in context.links
            ),
            forms=forms,
            template_id=kwargs.get("template_id"),
            template=kwargs.get("template"),
            request_headers={
                str(name): _redact(context, str(value))
                for name, value in dict(kwargs.get("request_headers", {})).items()
            },
            requests_used=session.requests_used,
            request_budget=session.request_budget,
            traffic=tuple(kwargs.get("traffic", ())),
            secrets=secrets,
            unknown=bool(kwargs.get("unknown", False)),
            failure_class=kwargs.get("failure_class"),
            external_outcome=kwargs.get("external_outcome", ExternalOutcome.OBSERVED),
        )

    @staticmethod
    def _check_scope(session: WebSessionState, url: str, action: str) -> None:
        if not url:
            raise ToolValidationError(f"web {action} requires an absolute URL")
        decision = session.scope.evaluate(url)
        if not decision.allowed:
            raise ToolScopeError(f"web {action} URL is out of scope: {decision.detail}")

    def _cookies(self, context: AuthContext, response: HttpObservedResponse) -> None:
        host = urllib.parse.urlsplit(response.url).hostname or ""
        for name, value in response.headers:
            if name.casefold() != "set-cookie":
                continue
            parsed = http.cookies.SimpleCookie()
            try:
                parsed.load(value)
            except http.cookies.CookieError:
                continue
            for cookie in parsed.values():
                domain = (cookie["domain"] or host).lstrip(".").casefold()
                if host != domain and not host.endswith("." + domain):
                    continue
                path = cookie["path"] or "/"
                key = f"{cookie.key}@{domain}{path}"
                context.cookies[key] = (domain, path, cookie.value)
                context.secrets.add(cookie.value)

    def _cookie_headers(self, context: AuthContext, url: str) -> dict[str, str]:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").casefold()
        path = parsed.path or "/"
        values = []
        for key, (domain, cookie_path, value) in context.cookies.items():
            if (host == domain or host.endswith("." + domain)) and path.startswith(cookie_path):
                values.append(f"{key.split('@', 1)[0]}={value}")
        return {"Cookie": "; ".join(values)} if values else {}


@asynccontextmanager
async def _locked(session: WebSessionState) -> AsyncIterator[None]:
    await asyncio.to_thread(session.lock.acquire)
    try:
        yield
    finally:
        session.lock.release()


def _validated_headers(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > _MAX_HEADERS:
        raise ToolValidationError("web request headers must be a bounded object")
    headers: dict[str, str] = {}
    for raw_name, raw_value in raw.items():
        name = str(raw_name)
        value = str(raw_value)
        lowered = name.casefold()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}", name):
            raise ToolValidationError("web header name is outside the closed alphabet")
        if lowered in _FORBIDDEN_HEADERS:
            raise ToolValidationError(f"web header {name!r} is managed or forbidden")
        if len(value) > 4096 or "\r" in value or "\n" in value:
            raise ToolValidationError("web header values must be bounded single-line strings")
        headers[name] = value
    return headers


def _register_json_secrets(context: AuthContext, body: bytes) -> None:
    text = body.decode("utf-8", errors="replace")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        context.secrets.add(text)
        return

    def walk(item: Any, *, sensitive: bool = False) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                walk(child, sensitive=sensitive or bool(_SENSITIVE_JSON_KEYS.search(str(key))))
        elif isinstance(item, list):
            for child in item:
                walk(child, sensitive=sensitive)
        elif sensitive and item is not None:
            context.secrets.add(str(item))

    walk(value)


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.casefold(), (parsed.hostname or "").casefold(), parsed.port


def _redact(context: AuthContext, text: str) -> str:
    result = text
    for secret in sorted(context.secrets, key=len, reverse=True):
        if secret:
            result = result.replace(secret, "[redacted]")
    return result


def _fingerprint(method: str, url: str, body: bytes) -> str:
    return hashlib.sha256(method.encode() + b"\0" + url.encode() + b"\0" + body).hexdigest()


__all__ = ["WebSessionError", "WebSessionNotFoundError", "WebSessionService"]
