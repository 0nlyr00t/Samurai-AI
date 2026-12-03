"""Operator-facing model discovery diagnostics shared by provider dialogs."""

from __future__ import annotations

import ssl
from urllib.error import HTTPError

from samurai_ai.domain.models import ProviderUnavailableError
from samurai_ai.i18n import Translator


def _caused_by_timeout(error: Exception) -> bool:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        if isinstance(current, TimeoutError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def discovery_error_text(translator: Translator, error: Exception) -> str:
    """Name the failure class without hiding the original provider error."""
    text = str(error)
    status: int | None = None
    if isinstance(error, HTTPError):
        status = error.code
    elif isinstance(error, ProviderUnavailableError):
        status = error.status

    if status in (401, 403) or (
        isinstance(error, ProviderUnavailableError) and error.auth
    ):
        key = "model.discovery-auth"
    elif _caused_by_timeout(error):
        key = "model.discovery-timeout"
    elif isinstance(error, ssl.SSLError) or any(
        marker in text.lower() for marker in ("certificate", "tls", "ssl")
    ):
        key = "model.discovery-tls"
    elif status is not None:
        key = "model.discovery-http"
    elif isinstance(error, ProviderUnavailableError) and error.transient:
        key = "model.discovery-unavailable"
    else:
        key = "model.custom-failed"
    return translator.t(key, error=text, status=status or 0)


__all__ = ["discovery_error_text"]
