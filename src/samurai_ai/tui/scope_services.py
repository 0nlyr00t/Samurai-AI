"""Structured open-service projection for the Scope view."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from samurai_ai.domain.observations import Observation, ObservationKind
from samurai_ai.domain.scope import ScopeContract

_SERVICE = re.compile(
    r"^service=(?P<service>.*?) port=(?P<port>\d{1,5})/(?P<protocol>tcp|udp) "
    r"status=(?P<status>\w+) product=(?P<product>.*?) version=(?P<version>.*)$"
)


@dataclass(frozen=True)
class ScopeService:
    host: str
    port: int
    protocol: str
    service: str
    product: str
    version: str
    observation_id: str


def collect_services(
    observations: Iterable[Observation], scope: ScopeContract
) -> dict[str, list[ScopeService]]:
    """Latest observation wins per host/port; closed and out-of-scope stay out."""
    by_host: dict[str, dict[tuple[int, str], ScopeService]] = {}
    for observation in observations:
        if observation.kind is not ObservationKind.SERVICE:
            continue
        match = _SERVICE.match(observation.value)
        if match is None or match["status"] != "open":
            continue
        for host in observation.asset_refs:
            if not scope.evaluate(host).allowed:
                continue
            service = ScopeService(
                host=host,
                port=int(match["port"]),
                protocol=match["protocol"],
                service=match["service"] or "unknown",
                product=match["product"],
                version=match["version"],
                observation_id=observation.id,
            )
            by_host.setdefault(host, {})[(service.port, service.protocol)] = service
    return {
        host: sorted(services.values(), key=lambda item: (item.port, item.protocol))
        for host, services in sorted(by_host.items())
    }


def compact_service_label(
    host: str, services: list[ScopeService], *, max_ports: int = 3
) -> str:
    visible = services[:max_ports]
    ports = " · ".join(f"{item.port}/{item.protocol} {item.service}" for item in visible)
    remainder = len(services) - len(visible)
    suffix = f"  +{remainder}" if remainder else ""
    return f"{host}  {ports}{suffix}"


__all__ = ["ScopeService", "collect_services", "compact_service_label"]
