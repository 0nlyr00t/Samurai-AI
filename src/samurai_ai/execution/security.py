"""Governed adapters for external security tools (threat-review waves 1-4).

Each adapter wraps a sandbox profile with a fixed argv template: the model
picks values from validated parameters, the adapter builds the command line
itself. Targets are scope-checked before the container spawns. Egress goes
through the scoped, token-authenticated proxy except on `direct`-class
profiles, where the adapter's scope check is the only gate (see
md/threat-review-security-tools.md 2.7). Tool stdout is parsed into a bounded
structured summary while the raw output stays in the artifact.

Secrets never enter argv: provider keys are passed as env names and the
value comes from the docker client environment (see
md/threat-review-security-tools.md 2.7).

See md/threat-review-security-tools.md for the decision record.
"""

from __future__ import annotations

import asyncio
import json
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from samurai_ai.domain.execution import (
    FailureClass,
    NetworkAccess,
    ToolDefinition,
    ToolExecutionError,
    ToolKind,
    ToolScopeError,
    ToolValidationError,
)
from samurai_ai.domain.kernel import ArtifactKind, RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.parsing import ParserId
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.domain.url_scheme import require_http_scheme
from samurai_ai.execution.http import HttpEgressBroker
from samurai_ai.execution.parsers import ParserError, default_parser_registry
from samurai_ai.execution.process import ProcessManager
from samurai_ai.execution.registry import ProducedArtifact, ToolOutput
from samurai_ai.execution.sandbox import DockerSandboxRunner, get_profile

_NO_COMMA_OR_SPACE = re.compile(r"^[^\s,]+$")
_PORTS = re.compile(r"^\d{1,5}(?:-\d{1,5})?(?:,\d{1,5}(?:-\d{1,5})?)*$")
_SUMMARY_LIMIT = 100
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _wordlist_dir() -> Path:
    """`assets/wordlists`, wherever the shipped data lives."""
    from samurai_ai.assets import assets_root

    return assets_root("wordlists")


_FUZZ_MATCH_CODES = "200-299,301,302,307,401,403,405,500"


#: parameter key the executor uses to carry vault-resolved env to the tool
_SECRET_ENV_KEY = "_secret_env"


class _ScopedSandboxTool:
    profile_id: str = ""
    executable: str = ""
    max_targets: int = 1
    parser_id: ParserId | None = None

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        self._runner = runner
        self._notice: str | None = None

    @property
    def runner(self) -> DockerSandboxRunner:
        if self._runner is None:
            from samurai_ai.config import sandbox_allowlist_path, vault_key_path
            from samurai_ai.services.vault import load_master_key

            self._runner = DockerSandboxRunner(
                ProcessManager(allowed_executables=frozenset({"docker"})),
                sandbox_allowlist_path(),
                lambda: load_master_key(vault_key_path()),
            )
        return self._runner

    @property
    def definition(self) -> ToolDefinition:
        raise NotImplementedError

    def build_args(self, params: dict[str, Any]) -> list[str]:
        raise NotImplementedError

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        """Plain env (value in argv) and secret env (name in argv only)."""
        return {}, {}

    def build_stdin(self, params: dict[str, Any]) -> bytes | None:
        """Payload for tools that read their targets from stdin."""
        return None

    def annotate_stdout(self, stdout: str) -> str:
        """Add adapter-owned structured signals before summarizing raw output."""
        return stdout

    def summarize(self, stdout: str) -> list[str]:
        raise NotImplementedError

    def observation_drafts(
        self, stdout: str, params: dict[str, Any]
    ) -> tuple[ObservationDraft, ...]:
        return ()

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        raw_targets = params["targets"]
        targets = [str(target) for target in raw_targets]
        if not 1 <= len(targets) <= self.max_targets:
            raise ToolValidationError(
                f"{self.definition.id}: expected 1..{self.max_targets} targets, got {len(targets)}"
            )
        for target in targets:
            if not _NO_COMMA_OR_SPACE.fullmatch(target):
                raise ToolValidationError(
                    f"{self.definition.id}: target must not contain spaces or commas: {target!r}"
                )
            # a non-http(s) scheme is a misrouted call, not an out-of-scope
            # target: reject it as input validation with a pointer to the right
            # tool, before the scope check turns it into a confusing refusal
            require_http_scheme(self.definition.id, "targets", target)
            decision = scope.evaluate(target)
            if not decision.allowed:
                raise ToolScopeError(
                    f"{self.definition.id}: target {target!r} is out of scope: {decision.detail}"
                )
        return targets

    def preflight(self, params: dict[str, Any]) -> None:
        profile = get_profile(self.profile_id)
        args = self.build_args(params)
        self.runner.validate_invocation(profile, self.executable, args)
        _, secret_env = self.build_env(params)
        if secret_env:
            self.runner.validate_secret_env(profile, secret_env)
        self._notice = asyncio.run(self.runner.preflight(profile))

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        profile = get_profile(self.profile_id)
        targets = self._validated_targets(params, scope)
        args = self.build_args({**params, "targets": targets})
        env, secret_env = self.build_env(params)
        # env the executor already resolved from the vault (declared names only)
        extra = params.get(_SECRET_ENV_KEY) or {}
        if isinstance(extra, dict):
            secret_env = {**secret_env, **{str(k): str(v) for k, v in extra.items()}}
        run_id = uuid4().hex[:12]
        outcome = self.runner.run(
            profile,
            run_id,
            self.executable,
            args,
            scope,
            env=env,
            secret_env=secret_env,
            stdin_data=self.build_stdin({**params, "targets": targets}),
        )
        result = outcome.result
        raw_stdout = self.annotate_stdout(result.stdout)
        summary_lines = self.summarize(raw_stdout)
        parsed = None
        parser_failure = ""
        if self.parser_id is not None:
            try:
                parsed = default_parser_registry().parse(
                    self.parser_id,
                    raw_stdout,
                    truncated=result.truncated or result.timed_out,
                )
                summary_lines.extend(parsed.digest().splitlines())
            except ParserError as exc:
                parser_failure = str(exc)[:300]
                summary_lines.append(
                    f"parser={self.parser_id.value}@1 unsupported-schema: {parser_failure}"
                )
        stdout = ""
        if summary_lines:
            stdout = "# summary\n" + "\n".join(summary_lines) + "\n\n"
        raw_in_prompt = parsed is None or (
            len(raw_stdout) <= 65536 and len(raw_stdout.splitlines()) <= 100
        )
        if raw_in_prompt:
            stdout += "# raw\n" + raw_stdout
        else:
            stdout += "# raw artifact\nFull parser input retained as a source-run artifact.\n"
        stderr = result.stderr
        if self._notice is not None:
            stderr = f"[allowlist] {self._notice}\n{stderr}"
        if result.timed_out:
            stderr += "\n[sandbox timed out]"
        if result.truncated:
            stderr += "\n[output truncated]"
        if outcome.egress_events:
            allowed = sum(1 for event in outcome.egress_events if event["verdict"] == "allowed")
            stderr += (
                f"\n[egress: {len(outcome.egress_events)} proxied request(s), {allowed} allowed]"
            )
        artifacts: tuple[ProducedArtifact, ...] = ()
        if self.parser_id is not None:
            artifacts = (
                ProducedArtifact(
                    id=f"raw_{uuid4().hex[:16]}",
                    kind=ArtifactKind.COMMAND_OUTPUT,
                    data=raw_stdout.encode(),
                    summary=f"Raw {self.parser_id.value} parser input",
                    extension="txt",
                    metadata={
                        "parser": self.parser_id.value,
                        "parser_version": 1,
                        "truncated": result.truncated or result.timed_out,
                    },
                ),
            )
        if self.parser_id is not None:
            observations = parsed.observations if parsed is not None else ()
        else:
            observations = self.observation_drafts(raw_stdout, params)
        return ToolOutput(
            stdout=stdout,
            stderr=stderr,
            exit_code=(
                1 if parser_failure else result.exit_code if result.exit_code is not None else -1
            ),
            timed_out=result.timed_out,
            failure_class=(FailureClass.PARSER if parser_failure else None),
            failure_detail=parser_failure,
            secrets=(
                *((outcome.proxy_token,) if outcome.proxy_token else ()),
                *secret_env.values(),
            ),
            egress_events=outcome.egress_events,
            observations=observations,
            artifacts=artifacts,
        )


def _targets_schema(max_items: int) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "minItems": 1,
        "maxItems": max_items,
    }


def _explicit_port(target: str) -> bool:
    """Does this target name a port of its own? Then httpx must not add one."""
    try:
        return urlsplit(target).port is not None
    except ValueError:
        return False


class HttpxProbeTool(_ScopedSandboxTool):
    parser_id = ParserId.HTTPX
    profile_id = "sandbox.httpx@v1"
    executable = "httpx"
    max_targets = 50

    _PROFILE_FLAGS = {
        "headers": ["-status-code", "-title"],
        "tech": ["-status-code", "-tech-detect"],
        "full": ["-status-code", "-title", "-tech-detect", "-web-server"],
    }

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="recon.httpx-probe",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Probe in-scope web targets with httpx in the scoped "
            "sandbox (status, title, tech fingerprint)",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            timeout_seconds=300,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "targets": _targets_schema(self.max_targets),
                    "profile": {
                        "type": "string",
                        "enum": list(self._PROFILE_FLAGS),
                        "default": "headers",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "default": 30,
                    },
                },
                "required": ["targets"],
                "additionalProperties": False,
            },
            capabilities=("recon", "http-probe"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def build_args(self, params: dict[str, Any]) -> list[str]:
        targets = [str(target) for target in params["targets"]]
        timeout = int(params.get("timeout_seconds", 30))
        if not 1 <= timeout <= 60:
            raise ToolValidationError(
                f"{self.definition.id}: timeout_seconds must be 1..60, got {timeout}"
            )
        profile = str(params.get("profile", "headers"))
        flags = self._PROFILE_FLAGS.get(profile)
        if flags is None:
            raise ToolValidationError(f"{self.definition.id}: unknown profile {profile!r}")
        argv = [
            "-json",
            "-silent",
            "-no-color",
            "-timeout",
            str(timeout),
            "-rate-limit",
            "50",
        ]
        # a URL that names its own port is authoritative; otherwise only the
        # web ports are worth probing, which is what -ports covers
        if not any(_explicit_port(target) for target in targets):
            argv += ["-ports", "80,443"]
        return [*argv, *flags, "-u", ",".join(targets)]

    def summarize(self, stdout: str) -> list[str]:
        lines: list[str] = []
        for raw_line in stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            url = record.get("url") or record.get("input") or "?"
            status = record.get("status_code", record.get("status-code", "?"))
            title = str(record.get("title", ""))[:80]
            tech = record.get("tech") or record.get("technologies") or []
            tech_text = ",".join(str(item) for item in tech[:5])
            lines.append(f"{url}\tstatus={status}\ttitle={title}\ttech={tech_text}")
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines

    def observation_drafts(
        self, stdout: str, params: dict[str, Any]
    ) -> tuple[ObservationDraft, ...]:
        drafts: list[ObservationDraft] = []
        for raw_line in stdout.splitlines():
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            url = str(record.get("url") or record.get("input") or "").strip()
            if not url:
                continue
            assets = (url,)
            status = record.get("status_code", record.get("status-code", "?"))
            title = str(record.get("title", ""))[:120]
            drafts.append(
                ObservationDraft(
                    kind=ObservationKind.ENDPOINT,
                    value=f"url={url} status={status} title={title}",
                    asset_refs=assets,
                )
            )
            host = str(record.get("host") or urlsplit(url).hostname or "")
            if host:
                drafts.append(
                    ObservationDraft(
                        kind=ObservationKind.HOST,
                        value=f"host={host}",
                        asset_refs=(host,),
                    )
                )
            try:
                port = record.get("port") or urlsplit(url).port
            except ValueError:
                port = None
            scheme = str(record.get("scheme") or urlsplit(url).scheme or "")
            if scheme or port:
                drafts.append(
                    ObservationDraft(
                        kind=ObservationKind.SERVICE,
                        value=(
                            f"service={scheme or 'unknown'} "
                            f"port={port or 'default'} status={status}"
                        ),
                        asset_refs=assets,
                    )
                )
            technologies = record.get("tech") or record.get("technologies") or []
            if isinstance(technologies, str):
                technologies = [technologies]
            server = record.get("webserver") or record.get("web-server")
            if server:
                technologies = [*technologies, server]
            for technology in technologies[:10]:
                drafts.append(
                    ObservationDraft(
                        kind=ObservationKind.VERSION,
                        value=f"technology={technology}",
                        asset_refs=assets,
                    )
                )
        return tuple(drafts)


class NucleiScanTool(_ScopedSandboxTool):
    parser_id = ParserId.NUCLEI
    profile_id = "sandbox.nuclei@v1"
    executable = "nuclei"
    max_targets = 10

    _SEVERITIES = ("info", "low", "medium", "high", "critical")
    _TEMPLATE_TAGS = {
        "cves": "cve",
        "exposures": "exposure",
        "misconfig": "misconfig",
    }

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="scan.nuclei",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Run nuclei template scan against in-scope targets in "
            "the scoped sandbox (bundled templates, updates disabled)",
            risk_class=RiskClass.R3,
            network=NetworkAccess.PROXIED,
            timeout_seconds=600,
            output_limit_bytes=524288,
            parameters={
                "type": "object",
                "properties": {
                    "targets": _targets_schema(self.max_targets),
                    "severity": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(self._SEVERITIES)},
                        "default": list(self._SEVERITIES),
                    },
                    "template_set": {
                        "type": "string",
                        "enum": list(self._TEMPLATE_TAGS),
                        "default": "cves",
                    },
                },
                "required": ["targets"],
                "additionalProperties": False,
            },
            capabilities=("scan", "vulnerability-scan"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def build_args(self, params: dict[str, Any]) -> list[str]:
        targets = [str(target) for target in params["targets"]]
        severities = params.get("severity") or list(self._SEVERITIES)
        template_set = str(params.get("template_set", "cves"))
        tag = self._TEMPLATE_TAGS.get(template_set)
        if tag is None:
            raise ToolValidationError(
                f"{self.definition.id}: unknown template_set {template_set!r}"
            )
        return [
            "-jsonl",
            "-disable-update-check",
            "-stats-json",
            "-rate-limit",
            "50",
            "-c",
            "10",
            "-bulk-size",
            "5",
            "-timeout",
            "10",
            "-u",
            ",".join(targets),
            "-severity",
            ",".join(str(severity) for severity in severities),
            "-tags",
            tag,
        ]

    def summarize(self, stdout: str) -> list[str]:
        lines: list[str] = []
        for raw_line in stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or "template" not in record:
                continue
            info = record.get("info") or {}
            severity = info.get("severity", "?")
            name = str(info.get("name", record.get("template", "?")))[:80]
            matched = str(record.get("matched-at", record.get("host", "?")))[:120]
            lines.append(f"[{severity}] {name}\t{matched}")
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines


class SubfinderPassiveTool(_ScopedSandboxTool):
    parser_id = ParserId.SUBFINDER
    """Passive subdomain enumeration; provider keys travel as env names only.

    The API-key channel is decided in md/threat-review-security-tools.md 2.7:
    a key never enters argv, only the declared variable name does, and the
    value comes from the vault through a ``{{secret:name}}`` parameter.
    """

    profile_id = "sandbox.subfinder@v1"
    executable = "subfinder"
    max_targets = 1

    # Sources that answer without a provider key (subfinder NoKey/OptionalKey).
    _KEYLESS = (
        "crtsh",
        "anubis",
        "waybackarchive",
        "commoncrawl",
        "sitedossier",
        "threatcrowd",
        "rapiddns",
        "hackertarget",
        "subdomaincenter",
    )
    # Sources that only answer with a key; subfinder reads "{SOURCE}_API_KEY".
    _KEYED = (
        "shodan",
        "virustotal",
        "securitytrails",
        "github",
        "censys",
        "urlscan",
        "chaos",
        "c99",
        "certspotter",
        "dnsdumpster",
        "quake",
        "intelx",
        "digitalyama",
        "fofa",
        "zoomeyeapi",
        "windvane",
    )
    _ALL_SOURCES = (*_KEYLESS, *_KEYED)

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="recon.subfinder-passive",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Passive subdomain enumeration for an in-scope domain "
            "through free sources; provider keys are vault secrets passed by "
            "env name only",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            timeout_seconds=300,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "minLength": 1},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": list(self._ALL_SOURCES),
                        },
                        "maxItems": len(self._ALL_SOURCES),
                    },
                    "keys": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "timeout_seconds": {"type": "integer", "default": 30},
                },
                "required": ["domain"],
                "additionalProperties": False,
            },
            capabilities=("recon", "subdomain-enumeration"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        domain = str(params["domain"])
        if not _NO_COMMA_OR_SPACE.fullmatch(domain) or domain.startswith("-"):
            raise ToolValidationError(
                f"{self.definition.id}: domain must be a bare name without "
                f"spaces, commas or a leading dash: {domain!r}"
            )
        decision = scope.evaluate(domain)
        if not decision.allowed:
            raise ToolScopeError(
                f"{self.definition.id}: domain {domain!r} is out of scope: {decision.detail}"
            )
        return [domain]

    def _validated_keys(self, params: dict[str, Any]) -> dict[str, str]:
        raw_keys = params.get("keys") or {}
        if not isinstance(raw_keys, dict):
            raise ToolValidationError(f"{self.definition.id}: keys must be an object")
        keys: dict[str, str] = {}
        for source, reference in raw_keys.items():
            source = str(source)
            if source in self._KEYLESS:
                raise ToolValidationError(f"{self.definition.id}: source {source!r} needs no key")
            if source not in self._KEYED:
                raise ToolValidationError(f"{self.definition.id}: unknown keyed source {source!r}")
            value = str(reference)
            if not value:
                raise ToolValidationError(f"{self.definition.id}: key for {source!r} is empty")
            if "\n" in value or "\r" in value:
                raise ToolValidationError(
                    f"{self.definition.id}: key for {source!r} must be a single line"
                )
            keys[source] = value
        return keys

    def _validated_sources(self, params: dict[str, Any]) -> list[str]:
        keys = self._validated_keys(params)
        requested = [str(source) for source in params.get("sources") or ()]
        unknown = [source for source in requested if source not in self._ALL_SOURCES]
        if unknown:
            raise ToolValidationError(f"{self.definition.id}: unknown sources {', '.join(unknown)}")
        sources = list(dict.fromkeys([*(requested or self._KEYLESS), *keys]))
        missing = [source for source in sources if source in self._KEYED and source not in keys]
        if missing:
            raise ToolValidationError(
                f"{self.definition.id}: sources need a key in 'keys': {', '.join(missing)}"
            )
        return sources

    def build_args(self, params: dict[str, Any]) -> list[str]:
        targets = params.get("targets") or [params["domain"]]
        timeout = int(params.get("timeout_seconds", 30))
        if not 1 <= timeout <= 60:
            raise ToolValidationError(
                f"{self.definition.id}: timeout_seconds must be 1..60, got {timeout}"
            )
        sources = self._validated_sources(params)
        return [
            "-silent",
            "-json",
            "-nc",
            "-disable-update-check",
            "-t",
            "10",
            "-timeout",
            str(timeout),
            "-d",
            str(targets[0]),
            "-s",
            ",".join(sources),
        ]

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        keys = self._validated_keys(params)
        # HOME on the tmpfs: subfinder creates its provider config file and the
        # rootfs is read-only. Values here carry no secrets.
        env = {"HOME": "/tmp", "TMPDIR": "/tmp"}
        secret_env = {f"{source.upper()}_API_KEY": value for source, value in keys.items()}
        return env, secret_env

    def summarize(self, stdout: str) -> list[str]:
        lines: list[str] = []
        for raw_line in stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            host = record.get("host") or record.get("input")
            if not host:
                continue
            source = str(record.get("source", "?"))[:24]
            lines.append(f"{host}\t[{source}]")
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines


class DnsxResolveTool(_ScopedSandboxTool):
    parser_id = ParserId.DNSX
    """Resolve in-scope names through the pinned DoH resolver over SOCKS5.

    The resolver lives in the signed profile, so the model cannot redirect
    lookups. A resolver that answers nothing while the run succeeded is
    reported as a failure: otherwise "no names" and "dead resolver" would read
    the same. `-rcode noerror,nxdomain` makes a live resolver answer once per
    name, which is what tells the two apart.
    """

    profile_id = "sandbox.dnsx@v1"
    executable = "dnsx"
    max_targets = 50

    _TYPE_FLAGS = {"A": "-a", "AAAA": "-aaaa", "CNAME": "-cname"}

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="recon.dnsx-resolve",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Resolve in-scope hosts through the pinned DoH resolver "
            "(records per name, candidate assets for the ledger)",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            timeout_seconds=180,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "hosts": _targets_schema(self.max_targets),
                    "types": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": list(self._TYPE_FLAGS),
                        },
                        "minItems": 1,
                        "maxItems": len(self._TYPE_FLAGS),
                        "default": ["A"],
                    },
                },
                "required": ["hosts"],
                "additionalProperties": False,
            },
            capabilities=("recon", "dns-resolution"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        hosts = [str(host) for host in params["hosts"]]
        if not 1 <= len(hosts) <= self.max_targets:
            raise ToolValidationError(
                f"{self.definition.id}: expected 1..{self.max_targets} hosts, got {len(hosts)}"
            )
        for host in hosts:
            if not _NO_COMMA_OR_SPACE.fullmatch(host) or host.startswith("-"):
                raise ToolValidationError(
                    f"{self.definition.id}: host must be a bare name without "
                    f"spaces, commas or a leading dash: {host!r}"
                )
            decision = scope.evaluate(host)
            if not decision.allowed:
                raise ToolScopeError(
                    f"{self.definition.id}: host {host!r} is out of scope: {decision.detail}"
                )
        return hosts

    def _validated_types(self, params: dict[str, Any]) -> list[str]:
        types = [str(item) for item in params.get("types") or ["A"]]
        if not types:
            raise ToolValidationError(f"{self.definition.id}: types must not be empty")
        for item in types:
            if item not in self._TYPE_FLAGS:
                raise ToolValidationError(f"{self.definition.id}: unknown record type {item!r}")
        return list(dict.fromkeys(types))

    def _resolver(self) -> str:
        resolver = get_profile(self.profile_id).resolver_url
        if resolver is None:
            raise ToolValidationError(
                f"{self.definition.id}: sandbox profile {self.profile_id} pins no resolver"
            )
        return resolver

    def build_args(self, params: dict[str, Any]) -> list[str]:
        # dnsx 1.2.2 has no -timeout flag: the profile timeout governs the run.
        type_flags = [self._TYPE_FLAGS[item] for item in self._validated_types(params)]
        return [
            "-silent",
            "-json",
            "-omit-raw",
            "-nc",
            "-disable-update-check",
            "-rcode",
            "noerror,nxdomain",
            "-r",
            self._resolver(),
            *type_flags,
        ]

    def build_stdin(self, params: dict[str, Any]) -> bytes:
        # dnsx 1.2.2 ignores -l, so the host list goes through stdin.
        return "".join(f"{str(host)}\n" for host in params["targets"]).encode("utf-8")

    def summarize(self, stdout: str) -> list[str]:
        lines: list[str] = []
        with_records = False
        for raw_line in stdout.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            host = record.get("host") or record.get("input")
            if not host:
                continue
            status = str(record.get("status_code", "?"))
            found: list[str] = []
            for record_type in ("a", "aaaa", "cname"):
                values = record.get(record_type) or ()
                if isinstance(values, str):
                    values = [values]
                if values:
                    found.append(
                        f"{record_type.upper()}={','.join(str(value) for value in values[:5])}"
                    )
            if found:
                with_records = True
            lines.append(f"{host}\t{status}\t{' '.join(found)}".rstrip())
            if len(lines) >= _SUMMARY_LIMIT:
                break
        if lines and not with_records:
            lines.append("no answers")
        return lines

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        output = super().invoke(params, scope)
        # Zero parsed lines on a successful exit means the resolver never
        # answered — not that the names are dead.
        raw = output.artifacts[0].data.decode() if output.artifacts else output.stdout
        if output.exit_code == 0 and not self.summarize(raw):
            raise ToolExecutionError(
                f"{self.definition.id}: resolver {self._resolver()} answered nothing "
                f"(exit 0, no records, no NXDOMAIN)"
            )
        return output


class NmapScanTool(_ScopedSandboxTool):
    parser_id = ParserId.NMAP
    """Port scan on a direct-class profile: the adapter is the only gate.

    `-sT` keeps the sandbox at `--cap-drop ALL` (no raw sockets) and `-Pn`
    always, because ping discovery needs raw ICMP too. nmap's own `--proxies`
    covers only version detection and takes no credentials, so the proxy is not
    in the path at all — the egress journal has no entry for this class.
    """

    profile_id = "sandbox.nmap@v1"
    executable = "nmap"
    max_targets = 10

    _PROFILE_FLAGS = {"fast": ["-F"], "standard": ["--top-ports", "1000"]}

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="scan.nmap",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Scan in-scope hosts for open TCP ports (connect scan, "
            "no ping, rate capped)",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.DIRECT,
            timeout_seconds=600,
            output_limit_bytes=524288,
            parameters={
                "type": "object",
                "properties": {
                    "targets": _targets_schema(self.max_targets),
                    "profile": {
                        "type": "string",
                        "enum": list(self._PROFILE_FLAGS),
                    },
                    "ports": {"type": "string", "minLength": 1},
                    "service_detection": {"type": "boolean", "default": True},
                },
                "required": ["targets"],
                "additionalProperties": False,
            },
            capabilities=("scan", "port-scan"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def _validated_ports(self, params: dict[str, Any]) -> list[str] | None:
        ports = params.get("ports")
        profile = params.get("profile")
        if ports is not None and profile is not None:
            # a model names both when it means "these ports, quickly": the
            # explicit list is the more specific answer, so it wins
            profile = None
        if ports is None and profile is None:
            return None
        if ports is not None:
            value = str(ports)
            if not _PORTS.fullmatch(value):
                raise ToolValidationError(
                    f"{self.definition.id}: ports must look like 80,443,8000-8100: {value!r}"
                )
            for part in value.split(","):
                high = int(part.split("-")[-1])
                if high > 65535:
                    raise ToolValidationError(f"{self.definition.id}: port {high} is above 65535")
            return ["-p", value]
        flags = self._PROFILE_FLAGS.get(str(profile))
        if flags is None:
            raise ToolValidationError(f"{self.definition.id}: unknown profile {profile!r}")
        return list(flags)

    def build_args(self, params: dict[str, Any]) -> list[str]:
        port_flags = self._validated_ports(params)
        if port_flags is None:
            port_flags = list(self._PROFILE_FLAGS["fast"])
        args = [
            "-Pn",
            "-sT",
            "-n",
            "--max-rate",
            "300",
            # a full scan is silent for minutes; the harness kills quiet
            # processes, so nmap reports progress on a schedule (stderr)
            "--stats-every",
            "20s",
            *port_flags,
            "-oX",
            "-",
        ]
        if params.get("service_detection", True):
            args += ["-sV", "--version-light"]
        args += [str(target) for target in params["targets"]]
        return args

    def summarize(self, stdout: str) -> list[str]:
        try:
            root = ElementTree.fromstring(stdout)
        except ElementTree.ParseError:
            return []
        lines: list[str] = []
        for host in root.iter("host"):
            address = host.find("address")
            if address is None:
                continue
            name = address.get("addr", "?")
            for port in host.iter("port"):
                state = port.find("state")
                if state is None or state.get("state") != "open":
                    continue
                service = port.find("service")
                service_text = ""
                if service is not None:
                    label = service.get("name", "")
                    version = " ".join(
                        part
                        for part in (
                            service.get("product", ""),
                            service.get("version", ""),
                        )
                        if part
                    )
                    service_text = f" {label}{(' ' + version) if version else ''}"
                lines.append(
                    f"{name}:{port.get('portid', '?')}/{port.get('protocol', 'tcp')}"
                    f" open{service_text}"
                )
                if len(lines) >= _SUMMARY_LIMIT:
                    return lines
        return lines or ["no open ports"]


class FfufFuzzTool(_ScopedSandboxTool):
    parser_id = ParserId.FFUF
    """Content discovery by fuzzing a URL path with a bundled wordlist.

    The wordlist rides on stdin (`-w /dev/stdin:FUZZ`) because the sandbox does
    not mount host paths; `assets/wordlists` pins the file by sha256 in a test.
    Noise is handled by the stock status matcher plus `-ac`, otherwise soft-404
    and SPA routers answer everything.
    """

    profile_id = "sandbox.ffuf@v1"
    executable = "ffuf"
    max_targets = 1

    _EXTENSIONS = (".php", ".bak", ".js", ".txt", ".zip")
    WORDLIST = "common.txt"

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="fuzz.ffuf",
            version=1,
            kind=ToolKind.SANDBOX,
            description="Fuzz an in-scope URL path (FUZZ keyword) with a bundled "
            "wordlist through the scoped proxy",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            # 4751 words over a slow VPN do not fit in five minutes
            timeout_seconds=900,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "minLength": 1},
                    "extensions": {
                        "type": "array",
                        # a closed enum made the model retry with its own
                        # guesses; any `.ext` is fine, ffuf takes them as text
                        "items": {
                            "type": "string",
                            "pattern": r"^\.?[a-z0-9]{1,8}$",
                        },
                        "maxItems": 8,
                    },
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            capabilities=("fuzz", "content-discovery"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        url = str(params["url"])
        if "FUZZ" not in url:
            raise ToolValidationError(
                f"{self.definition.id}: url must contain the FUZZ keyword: {url!r}"
            )
        require_http_scheme(self.definition.id, "url", url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ToolValidationError(
                f"{self.definition.id}: url must be http(s) with a host: {url!r}"
            )
        decision = scope.evaluate(parts.hostname)
        if not decision.allowed:
            raise ToolScopeError(
                f"{self.definition.id}: host {parts.hostname!r} is out of scope: {decision.detail}"
            )
        return [url]

    _EXTENSION = re.compile(r"\.[a-z0-9]{1,8}\Z")

    def _validated_extensions(self, params: dict[str, Any]) -> list[str]:
        # a model writes `html` as often as `.html`; the dot is not worth a retry
        extensions = [
            item if item.startswith(".") else f".{item}"
            for item in (str(value) for value in params.get("extensions") or ())
        ]
        for item in extensions:
            if not self._EXTENSION.match(item):
                raise ToolValidationError(
                    f"{self.definition.id}: extension must look like .php: {item!r}"
                )
        return list(dict.fromkeys(extensions))

    def build_args(self, params: dict[str, Any]) -> list[str]:
        targets = params.get("targets") or [params["url"]]
        args = [
            "-s",
            "-noninteractive",
            "-of",
            "json",
            "-o",
            "/dev/stdout",
            "-ac",
            "-mc",
            _FUZZ_MATCH_CODES,
            "-rate",
            "50",
            "-t",
            "20",
            "-w",
            "/dev/stdin:FUZZ",
            "-u",
            str(targets[0]),
        ]
        extensions = self._validated_extensions(params)
        if extensions:
            args += ["-e", ",".join(extensions)]
        return args

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        # ffuf writes a scraper config under $HOME and the rootfs is read-only.
        return {"HOME": "/tmp", "TMPDIR": "/tmp", "XDG_CACHE_HOME": "/root/.cache"}, {}

    def build_stdin(self, params: dict[str, Any]) -> bytes:
        return (_wordlist_dir() / self.WORDLIST).read_bytes()

    def summarize(self, stdout: str) -> list[str]:
        try:
            document = json.loads(stdout[stdout.index("{") :])
        except (ValueError, json.JSONDecodeError):
            return []
        if not isinstance(document, dict):
            return []
        lines: list[str] = []
        for result in document.get("results") or ():
            if not isinstance(result, dict):
                continue
            url = str(result.get("url", "?"))[:200]
            status = result.get("status", "?")
            size = result.get("length", "?")
            words = result.get("words", "?")
            lines.append(f"{url}\tstatus={status}\tsize={size}\twords={words}")
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines or ["no matches"]


__all__ = [
    "DnsxResolveTool",
    "FfufFuzzTool",
    "HttpxProbeTool",
    "NmapScanTool",
    "NucleiScanTool",
    "SubfinderPassiveTool",
]


def _research_payload(stdout: str) -> dict[str, Any] | None:
    """The adapter's JSON answer; an optional screenshot block is not parsed."""
    start = stdout.find("{")
    if start < 0:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(stdout[start:])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


_RESEARCH_USER_AGENTS = {
    "browser": "",
    "googlebot": ("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"),
    "yandexbot": ("Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)"),
    "bingbot": ("Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"),
    "duckduckbot": "DuckDuckBot/1.1; (+http://duckduckgo.com/duckduckbot.html)",
}
_RESEARCH_IP_MARKERS = (
    "your ip has been blocked",
    "your ip address has been blocked",
    "ip address is blocked",
    "access denied from your ip",
    "error 1020",
    "ваш ip заблокирован",
    "ip-адрес заблокирован",
)
_RESEARCH_WAF_MARKERS = (
    "cf-chl",
    "checking your browser",
    "just a moment...",
    "ddos-guard",
    "incapsula",
    "imperva",
    "web application firewall",
)


def _research_user_agent(params: dict[str, Any], tool_id: str) -> tuple[str, str]:
    profile = str(params.get("user_agent_profile", "browser"))
    if profile not in _RESEARCH_USER_AGENTS:
        choices = ",".join(_RESEARCH_USER_AGENTS)
        raise ToolValidationError(
            f"{tool_id}: user_agent_profile must be one of {choices}, got {profile!r}"
        )
    return profile, _RESEARCH_USER_AGENTS[profile]


def _research_access_block(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Classify a response without claiming that a WAF signal proves an IP ban."""
    try:
        status = int(payload.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    evidence = "\n".join(str(payload.get(key) or "") for key in ("title", "text", "html")).lower()
    if status == 429:
        reason = "http_429"
    elif any(marker in evidence for marker in _RESEARCH_IP_MARKERS):
        reason = "ip_block_marker"
    else:
        reason = ""
    if reason:
        return {
            "kind": "suspected_ip",
            "status": status,
            "reason": reason,
            "operator_action_required": True,
        }
    if status == 403:
        reason = "http_403"
    elif status in (406, 503) and any(marker in evidence for marker in _RESEARCH_WAF_MARKERS):
        reason = "waf_challenge_marker"
    elif status == 200 and any(
        marker in evidence for marker in ("cf-chl", "checking your browser", "just a moment...")
    ):
        reason = "interstitial_challenge"
    else:
        return None
    return {
        "kind": "waf",
        "status": status,
        "reason": reason,
        "operator_action_required": False,
    }


def _annotate_research_stdout(stdout: str) -> str:
    payload = _research_payload(stdout)
    if payload is None:
        return stdout
    block = _research_access_block(payload)
    if block is None:
        return stdout
    payload["access_block"] = block
    start = stdout.find("{")
    try:
        _, end = json.JSONDecoder().raw_decode(stdout[start:])
    except json.JSONDecodeError:
        return stdout
    rendered = json.dumps(payload, ensure_ascii=False)
    return stdout[:start] + rendered + stdout[start + end :]


def _research_block_summary(payload: dict[str, Any]) -> list[str]:
    block = payload.get("access_block")
    if not isinstance(block, dict):
        return []
    kind = str(block.get("kind") or "unknown")
    reason = str(block.get("reason") or "unknown")
    status = block.get("status", payload.get("status", "?"))
    lines = [f"access_block: {kind} (status={status}, reason={reason})"]
    if block.get("operator_action_required"):
        lines.append("operator_action_required: continue | change-vpn | activate-proxy | stop")
    return lines


_PROXY_BOOTSTRAP = """
import json, os, sys
from urllib.parse import urlsplit
from camoufox.sync_api import Camoufox

raw = os.environ.get("HTTP_PROXY", "")
opts = {"headless": True}
if raw:
    parts = urlsplit(raw)
    opts["proxy"] = {
        "server": "http://%s:%s" % (parts.hostname, parts.port),
        "username": parts.username,
        "password": parts.password,
    }
"""

_READ_SCRIPT = (
    _PROXY_BOOTSTRAP
    + """
url, max_chars, want_shot = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "1"
profile, user_agent = sys.argv[4], sys.argv[5]
with Camoufox(**opts) as browser:
    page_args = {"user_agent": user_agent} if user_agent else {}
    page = browser.new_page(**page_args)
    response = page.goto(url, timeout=45000, wait_until="domcontentloaded")
    status = response.status if response else 0
    links = []
    for anchor in page.query_selector_all("a")[:30]:
        href = anchor.get_attribute("href") or ""
        if href:
            links.append(href)
    shot = ""
    if want_shot:
        import base64
        shot = base64.b64encode(page.screenshot(type="png")).decode()
    print(json.dumps({
        "url": url,
        "status": status,
        "title": page.title()[:200],
        "text": page.inner_text("body")[:max_chars],
        "html": page.content()[:100000],
        "links": links,
        "user_agent_profile": profile,
        "user_agent": user_agent,
        "screenshot": shot,
    }))
"""
)

class _SearchHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results: list[dict[str, str]] = []
        self.text_parts: list[str] = []
        self.title_parts: list[str] = []
        self._href: str | None = None
        self._result_parts: list[str] = []
        self._in_title = False
        self._web_depth = 0
        self._web_href = ""
        self._web_title_parts: list[str] = []
        self._web_text_parts: list[str] = []
        self._in_web_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "div":
            if self._web_depth:
                self._web_depth += 1
            elif attributes.get("data-type") == "web":
                self._web_depth = 1
                self._web_href = ""
                self._web_title_parts = []
                self._web_text_parts = []
            if "search-snippet-title" in (attributes.get("class") or "").split():
                self._in_web_title = True
        if self._web_depth and tag == "a" and not self._web_href:
            self._web_href = attributes.get("href") or ""
        if tag == "title":
            self._in_title = True
        if tag != "a":
            return
        if "result__a" in (attributes.get("class") or "").split():
            self._href = attributes.get("href") or ""
            self._result_parts = []

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)
        if self._web_depth:
            self._web_text_parts.append(data)
            if self._in_web_title:
                self._web_title_parts.append(data)
        if self._href is not None:
            self._result_parts.append(data)
        if self._in_title:
            self.title_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag == "div" and self._web_depth:
            self._in_web_title = False
            self._web_depth -= 1
            if self._web_depth == 0:
                href = self._web_href
                if href.startswith("/"):
                    href = "https://search.brave.com" + href
                self.results.append(
                    {
                        "title": " ".join(self._web_title_parts).strip()[:160],
                        "url": href,
                        "text": " ".join(self._web_text_parts).strip()[:1000],
                    }
                )
                self._web_href = ""
        if tag == "a" and self._href is not None:
            self.results.append(
                {"title": " ".join(self._result_parts).strip()[:160], "url": self._href}
            )
            self._href = None
            self._result_parts = []


def _filter_search_results(
    results: list[dict[str, str]], query: str
) -> tuple[list[dict[str, str]], int]:
    phrases = [phrase.casefold() for phrase in re.findall(r'"([^"]+)"', query)]
    if not phrases:
        return results, 0
    relevant = [
        result
        for result in results
        if all(
            phrase
            in " ".join(
                (result.get("title", ""), result.get("url", ""), result.get("text", ""))
            ).casefold()
            for phrase in phrases
        )
    ]
    return relevant, len(results) - len(relevant)


def _research_search_url(query: str) -> str:
    return "https://html.duckduckgo.com/html/?" + urlencode({"q": query})


_SEARCH_SCRIPT = (
    _PROXY_BOOTSTRAP
    + """
query, count = sys.argv[1], int(sys.argv[2])
profile, user_agent = sys.argv[3], sys.argv[4]
search_url = sys.argv[5]
results = []
with Camoufox(**opts) as browser:
    page_args = {"user_agent": user_agent} if user_agent else {}
    page = browser.new_page(**page_args)
    response = page.goto(search_url, timeout=45000, wait_until="domcontentloaded")
    status = response.status if response else 0
    for anchor in page.query_selector_all("a.result__a")[:count]:
        results.append({"title": (anchor.inner_text() or "").strip()[:160],
                        "url": anchor.get_attribute("href") or ""})
    title = page.title()[:200]
    text = page.inner_text("body")[:4000]
    html = page.content()[:100000]
print(json.dumps({"query": query, "search_url": search_url, "status": status,
                  "title": title, "text": text, "html": html,
                  "user_agent_profile": profile, "user_agent": user_agent,
                  "results": results}))
"""
)


class ResearchReadTool(_ScopedSandboxTool):
    """Render one URL in camoufox and bring back text, links and a citation.

    The browser executes foreign JavaScript, so it runs in the sandbox and its
    only way out is the scoped proxy. What it read is recorded as a traffic pair
    — a citation that cannot be re-opened is indistinguishable from a guess.
    """

    profile_id = "sandbox.camoufox@v1"
    executable = "python3"
    max_targets = 1
    scope_exempt = ("user_agent_profile",)

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="research.read",
            version=2,
            kind=ToolKind.SANDBOX,
            description="Render an in-scope URL in an anti-detect browser and "
            "return its title, readable text and links",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            timeout_seconds=600,
            output_limit_bytes=524288,
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "minLength": 1},
                    "max_chars": {"type": "integer", "default": 4000},
                    "screenshot": {"type": "boolean", "default": False},
                    "user_agent_profile": {
                        "type": "string",
                        "enum": list(_RESEARCH_USER_AGENTS),
                        "default": "browser",
                    },
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            capabilities=("research", "browse"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        url = str(params["url"])
        require_http_scheme(self.definition.id, "url", url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ToolValidationError(
                f"{self.definition.id}: url must be http(s) with a host: {url!r}"
            )
        decision = scope.evaluate(parts.hostname)
        if not decision.allowed:
            raise ToolScopeError(
                f"{self.definition.id}: host {parts.hostname!r} is out of scope: {decision.detail}"
            )
        return [url]

    def build_args(self, params: dict[str, Any]) -> list[str]:
        targets = params.get("targets") or [params["url"]]
        max_chars = int(params.get("max_chars", 4000))
        if not 500 <= max_chars <= 20000:
            raise ToolValidationError(
                f"{self.definition.id}: max_chars must be 500..20000, got {max_chars}"
            )
        wants_shot = "1" if params.get("screenshot") else "0"
        profile, user_agent = _research_user_agent(params, self.definition.id)
        return [
            "-c",
            _READ_SCRIPT,
            str(targets[0]),
            str(max_chars),
            wants_shot,
            profile,
            user_agent,
        ]

    def annotate_stdout(self, stdout: str) -> str:
        return _annotate_research_stdout(stdout)

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        # The container runs as nobody (HOME=/nonexistent, read-only), so HOME
        # moves to the tmpfs; the browser build stays in the image cache via
        # XDG_CACHE_HOME, otherwise camoufox downloads 100+ MB per run.
        return {"HOME": "/tmp", "TMPDIR": "/tmp", "XDG_CACHE_HOME": "/root/.cache"}, {}

    def summarize(self, stdout: str) -> list[str]:
        payload = _research_payload(stdout)
        if payload is None:
            return []
        lines = [
            f"url: {payload.get('url', '?')}",
            f"status: {payload.get('status', '?')}",
            f"title: {str(payload.get('title', ''))[:160]}",
            f"user_agent_profile: {payload.get('user_agent_profile', 'browser')}",
        ]
        lines += _research_block_summary(payload)
        links = [str(link) for link in payload.get("links") or ()][:20]
        lines.append(f"links: {len(links)}")
        lines += [f"link: {link}" for link in links]
        for raw_line in str(payload.get("text", "")).splitlines():
            if raw_line.strip():
                lines.append(raw_line.strip()[:200])
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines

    def observation_drafts(
        self, stdout: str, params: dict[str, Any]
    ) -> tuple[ObservationDraft, ...]:
        parsed = default_parser_registry().parse(ParserId.RESEARCH, stdout)
        return parsed.observations

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        output = super().invoke(params, scope)
        payload = _research_payload(output.stdout)
        if payload is None:
            return output
        screenshot = str(payload.get("screenshot") or "")
        if screenshot:
            return replace(
                output,
                stdout=f"{output.stdout}\n\n# screenshot (base64 png)\n{screenshot}\n",
                traffic=(
                    {
                        "method": "GET",
                        "url": str(payload.get("url", "")),
                        "status": int(payload.get("status") or 0),
                        "response_body": str(payload.get("text", "")),
                    },
                ),
            )
        return replace(
            output,
            traffic=(
                {
                    "method": "GET",
                    "url": str(payload.get("url", "")),
                    "status": int(payload.get("status") or 0),
                    "response_body": str(payload.get("text", "")),
                },
            ),
        )


class ResearchSearchTool(_ScopedSandboxTool):
    """Ask DuckDuckGo through the same browser; no keys, no subscription."""

    profile_id = "sandbox.camoufox@v1"
    executable = "python3"
    max_targets = 1
    scope_exempt = ("user_agent_profile", "query")

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._direct_fallback = False
        self._definition = ToolDefinition(
            id="research.search",
            version=2,
            kind=ToolKind.SANDBOX,
            description="Web search through DuckDuckGo in the sandbox browser "
            "(result titles and links)",
            risk_class=RiskClass.R2,
            read_only=True,
            network=NetworkAccess.PROXIED,
            timeout_seconds=300,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 2,
                        "maxLength": 200,
                    },
                    "count": {"type": "integer", "default": 10},
                    "user_agent_profile": {
                        "type": "string",
                        "enum": list(_RESEARCH_USER_AGENTS),
                        "default": "browser",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            capabilities=("research", "search"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def preflight(self, params: dict[str, Any]) -> None:
        try:
            super().preflight(params)
        except ToolExecutionError as exc:
            if exc.failure_class is not FailureClass.TOOL_MISSING:
                raise
            # Search fetches one fixed HTML endpoint and executes no foreign JS.
            self._direct_fallback = True
            self._notice = "direct-http fallback: browser sandbox unavailable"

    def _validated_targets(self, params: dict[str, Any], scope: ScopeContract) -> list[str]:
        query = str(params["query"]).strip()
        if not query:
            raise ToolValidationError(f"{self.definition.id}: query is empty")
        if "\x00" in query:
            raise ToolValidationError(f"{self.definition.id}: query contains NUL")
        return [query]

    def build_args(self, params: dict[str, Any]) -> list[str]:
        query = (params.get("targets") or [params["query"]])[0]
        count = int(params.get("count", 10))
        if not 1 <= count <= 20:
            raise ToolValidationError(f"{self.definition.id}: count must be 1..20, got {count}")
        profile, user_agent = _research_user_agent(params, self.definition.id)
        return [
            "-c",
            _SEARCH_SCRIPT,
            str(query),
            str(count),
            profile,
            user_agent,
            _research_search_url(str(query)),
        ]

    def annotate_stdout(self, stdout: str) -> str:
        return _annotate_research_stdout(stdout)

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        return {"HOME": "/tmp", "TMPDIR": "/tmp", "XDG_CACHE_HOME": "/root/.cache"}, {}

    def summarize(self, stdout: str) -> list[str]:
        payload = _research_payload(stdout)
        if payload is None:
            return []
        lines = [
            f"query: {payload.get('query', '?')}",
            f"user_agent_profile: {payload.get('user_agent_profile', 'browser')}",
        ]
        if payload.get("backend"):
            lines.append(f"backend: {payload['backend']}")
        if payload.get("filtered_out"):
            lines.append(f"filtered_out: {payload['filtered_out']}")
        lines += _research_block_summary(payload)
        for result in (payload.get("results") or ())[:20]:
            if not isinstance(result, dict):
                continue
            title = str(result.get("title", ""))[:120]
            link = str(result.get("url", ""))[:200]
            lines.append(f"{title}\t{link}")
            if len(lines) >= _SUMMARY_LIMIT:
                break
        return lines or ["no results"]

    def observation_drafts(
        self, stdout: str, params: dict[str, Any]
    ) -> tuple[ObservationDraft, ...]:
        parsed = default_parser_registry().parse(ParserId.RESEARCH, stdout)
        return parsed.observations

    def _direct_search(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        query = self._validated_targets(params, scope)[0]
        self.build_args(params)  # validate count and closed UA profile
        count = int(params.get("count", 10))
        url = _research_search_url(query)
        response = HttpEgressBroker(ScopeContract(includes=("html.duckduckgo.com",))).fetch(
            url, max_bytes=self.definition.output_limit_bytes
        )
        if response.status >= 400:
            raise ToolExecutionError(
                f"research search returned HTTP {response.status}",
                failure_class=FailureClass.TARGET_UNREACHABLE,
            )
        if response.truncated:
            raise ToolExecutionError(
                "research search response was truncated",
                failure_class=FailureClass.PARSER,
            )
        traffic = [
            {
                "method": "GET",
                "url": response.url,
                "status": response.status,
                "response_body": response.body.decode("utf-8", errors="replace")[:4000],
            }
        ]
        backend = "direct-http"
        if response.status == 202:
            # DDG uses 202 for a bot challenge. Query independent public sources
            # without changing the network identity; preserve every response.
            response = HttpEgressBroker(ScopeContract(includes=("search.brave.com",))).fetch(
                "https://search.brave.com/search?"
                + urlencode({"q": query, "source": "web"}),
                max_bytes=self.definition.output_limit_bytes,
            )
            backend = "brave-html"
            traffic.append(
                {
                    "method": "GET",
                    "url": response.url,
                    "status": response.status,
                    "response_body": response.body.decode("utf-8", errors="replace")[:4000],
                }
            )
            if response.status >= 400 or response.truncated:
                response = HttpEgressBroker(ScopeContract(includes=("www.bing.com",))).fetch(
                    "https://www.bing.com/search?"
                    + urlencode({"q": query, "format": "rss", "count": count}),
                    max_bytes=self.definition.output_limit_bytes,
                )
                backend = "bing-rss"
                traffic.append(
                    {
                        "method": "GET",
                        "url": response.url,
                        "status": response.status,
                        "response_body": response.body.decode("utf-8", errors="replace")[:4000],
                    }
                )
        if response.status >= 400:
            raise ToolExecutionError(
                f"research search returned HTTP {response.status}",
                failure_class=FailureClass.TARGET_UNREACHABLE,
            )
        if response.truncated:
            raise ToolExecutionError(
                "research search response was truncated",
                failure_class=FailureClass.PARSER,
            )
        text = response.body.decode("utf-8", errors="replace")
        if backend == "bing-rss":
            try:
                items = ElementTree.fromstring(text).findall("./channel/item")[:count]
            except ElementTree.ParseError as exc:
                raise ToolExecutionError(
                    "Bing RSS response is invalid", failure_class=FailureClass.PARSER
                ) from exc
            results = [
                {
                    "title": (item.findtext("title") or "").strip()[:160],
                    "url": (item.findtext("link") or "").strip(),
                    "text": (item.findtext("description") or "").strip()[:500],
                }
                for item in items
            ]
            title = "Bing RSS"
            text = " ".join((item.findtext("description") or "") for item in items)[:4000]
        else:
            parsed = _SearchHTMLParser()
            parsed.feed(text)
            results = parsed.results[:count]
            title = " ".join(parsed.title_parts)[:200]
            text = " ".join(parsed.text_parts)[:4000]
        results, filtered_out = _filter_search_results(results, query)
        payload = {
            "query": query,
            "search_url": response.url,
            "status": response.status,
            "title": title,
            "text": text,
            "results": results,
            "filtered_out": filtered_out,
            "user_agent_profile": "stdlib",
            "user_agent": "",
            "backend": backend,
        }
        stdout = json.dumps(payload)
        prompt_output = "# summary\n" + "\n".join(self.summarize(stdout)) + "\n\n# raw\n" + stdout
        return ToolOutput(
            stdout=prompt_output,
            stderr="",
            exit_code=0,
            traffic=tuple(traffic),
            observations=self.observation_drafts(stdout, params),
        )

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        if self._direct_fallback:
            return self._direct_search(params, scope)
        output = super().invoke(params, scope)
        payload = _research_payload(output.stdout)
        if payload is None:
            return output
        lines = "; ".join(
            str(result.get("url", ""))
            for result in (payload.get("results") or ())[:10]
            if isinstance(result, dict)
        )
        search_url = str(payload.get("search_url", ""))
        return replace(
            output,
            traffic=(
                {
                    "method": "GET",
                    "url": search_url,
                    "status": int(payload.get("status") or 0),
                    "response_body": lines,
                },
            ),
        )


__all__ = [
    "DnsxResolveTool",
    "FfufFuzzTool",
    "HttpxProbeTool",
    "NmapScanTool",
    "NucleiScanTool",
    "ResearchReadTool",
    "ResearchSearchTool",
    "SubfinderPassiveTool",
]
