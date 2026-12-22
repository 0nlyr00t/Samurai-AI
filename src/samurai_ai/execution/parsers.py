"""Closed deterministic parsers that normalize tool output before model context."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from samurai_ai.domain.observations import ObservationDraft, ObservationKind, semantic_fingerprint
from samurai_ai.domain.parsing import (
    CorrelationGroup,
    ExtractionMetrics,
    ParsedOutput,
    ParseIssue,
    ParserId,
    ParserSchema,
)
from samurai_ai.domain.surface import canonical_endpoint


class ParserError(ValueError):
    pass


Normalizer = Callable[[dict[str, Any]], tuple[ObservationDraft, ...]]

_SCHEMAS = {
    ParserId.NMAP: ParserSchema(id=ParserId.NMAP, format="xml"),
    ParserId.NUCLEI: ParserSchema(
        id=ParserId.NUCLEI, format="jsonl", required_fields=("template",)
    ),
    ParserId.FFUF: ParserSchema(id=ParserId.FFUF, format="json"),
    ParserId.HTTPX: ParserSchema(id=ParserId.HTTPX, format="jsonl"),
    ParserId.DNSX: ParserSchema(id=ParserId.DNSX, format="jsonl"),
    ParserId.SUBFINDER: ParserSchema(id=ParserId.SUBFINDER, format="jsonl"),
    ParserId.WPSCAN: ParserSchema(id=ParserId.WPSCAN, format="json"),
    ParserId.SHODAN: ParserSchema(id=ParserId.SHODAN, format="json"),
    ParserId.CENSYS: ParserSchema(id=ParserId.CENSYS, format="json"),
    ParserId.RESEARCH: ParserSchema(id=ParserId.RESEARCH, format="json"),
}


class ParserRegistry:
    def __init__(self) -> None:
        self._schemas = _SCHEMAS
        self._normalizers: dict[ParserId, Normalizer] = {
            ParserId.NUCLEI: _nuclei,
            ParserId.FFUF: _ffuf,
            ParserId.HTTPX: _httpx,
            ParserId.DNSX: _dnsx,
            ParserId.SUBFINDER: _subfinder,
            ParserId.WPSCAN: _wpscan,
            ParserId.SHODAN: _shodan,
            ParserId.CENSYS: _censys,
            ParserId.RESEARCH: _research,
        }

    def schemas(self) -> tuple[ParserSchema, ...]:
        return tuple(self._schemas[parser] for parser in ParserId)

    def parse(self, parser: ParserId | str, text: str, *, truncated: bool = False) -> ParsedOutput:
        try:
            parser_id = ParserId(parser)
        except ValueError as exc:
            raise ParserError(f"unsupported parser {parser}") from exc
        schema = self._schemas[parser_id]
        input_bytes = len(text.encode())
        if input_bytes > schema.byte_budget:
            truncated = True
            text = text.encode()[: schema.byte_budget].decode("utf-8", errors="ignore")
        normalizer: Normalizer
        if schema.format == "xml":
            records, issues, malformed, suppressed = _xml_records(text, schema)
            normalizer = _nmap
        elif (
            schema.format == "json"
            and parser_id in (ParserId.SHODAN, ParserId.CENSYS)
            and text.lstrip()[:1] not in ("{", "[")
        ):
            records, issues, malformed, suppressed = _intel_text_records(text, schema, parser_id)
            normalizer = self._normalizers[parser_id]
        elif schema.format == "text":
            raw_records = [line.strip() for line in text.splitlines() if line.strip()]
            records, issues, malformed, suppressed = _text_records(raw_records, schema)
            normalizer = _subfinder
        else:
            records, issues, malformed, suppressed = _json_records(text, schema)
            normalizer = self._normalizers[parser_id]
        input_total = len(records) + malformed + suppressed
        drafts: list[ObservationDraft] = []
        parsed = 0
        for index, record in enumerate(records):
            try:
                produced = normalizer(record)
            except (TypeError, ValueError, KeyError) as exc:
                malformed += 1
                issues.append(
                    ParseIssue(record_index=index, code="malformed", detail=str(exc)[:300])
                )
                continue
            parsed += 1
            drafts.extend(produced)
        return _output(
            schema,
            drafts,
            issues=issues,
            total=input_total,
            parsed=parsed,
            malformed=malformed,
            suppressed=suppressed,
            input_bytes=input_bytes,
            truncated=truncated,
        )


def _json_records(
    text: str, schema: ParserSchema
) -> tuple[list[dict[str, Any]], list[ParseIssue], int, int]:
    if schema.format == "jsonl":
        raw: list[object] = [line for line in text.splitlines() if line.strip()]
    else:
        try:
            root = json.loads(text)
        except json.JSONDecodeError as exc:
            return (
                [],
                [ParseIssue(record_index=0, code="malformed", detail=str(exc)[:300])],
                1,
                0,
            )
        if isinstance(root, list):
            raw = root
        elif isinstance(root, dict):
            _check_schema(root)
            raw = _record_list(root)
        else:
            return (
                [],
                [
                    ParseIssue(
                        record_index=0, code="malformed", detail="JSON root is not an object/list"
                    )
                ],
                1,
                0,
            )
    records: list[dict[str, Any]] = []
    issues: list[ParseIssue] = []
    malformed = 0
    suppressed = 0
    for index, item in enumerate(raw):
        if len(records) >= schema.record_budget:
            suppressed += 1
            continue
        try:
            if schema.format == "jsonl":
                if not isinstance(item, str):
                    raise ValueError("JSONL line is not text")
                item = json.loads(item)
            if not isinstance(item, dict):
                raise ValueError("record is not an object")
            _check_schema(item)
            for field in schema.required_fields:
                if not item.get(field) and not (field == "template" and item.get("template-id")):
                    raise ValueError(f"required field {field} is absent")
            records.append(item)
        except ParserError:
            raise
        except (json.JSONDecodeError, ValueError) as exc:
            malformed += 1
            issues.append(ParseIssue(record_index=index, code="malformed", detail=str(exc)[:300]))
    if suppressed:
        issues.append(ParseIssue(code="record-budget", detail=f"{suppressed} records suppressed"))
    return records, issues, malformed, suppressed


def _record_list(root: dict[str, Any]) -> list[object]:
    for key in ("records", "results", "matches", "vulnerabilities", "drafts"):
        value = root.get(key)
        if isinstance(value, list):
            if key == "drafts":
                return [
                    {
                        **item,
                        "request_id": root.get("request_id", ""),
                        "status": root.get("status", "completed"),
                    }
                    for item in value
                    if isinstance(item, dict)
                ]
            if key == "vulnerabilities":
                return [
                    {**item, "target": root.get("target_url") or root.get("target")}
                    for item in value
                    if isinstance(item, dict)
                ]
            return value
    return [root]


def _check_schema(record: dict[str, Any]) -> None:
    version = record.get("schema_version")
    if version is not None and version != 1:
        raise ParserError(f"unsupported schema version {version}")


def _xml_records(
    text: str, schema: ParserSchema
) -> tuple[list[dict[str, Any]], list[ParseIssue], int, int]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        return [], [ParseIssue(record_index=0, code="malformed", detail=str(exc)[:300])], 1, 0
    if root.tag != "nmaprun":
        raise ParserError("unsupported nmap XML root")
    if root.get("schema_version") not in (None, "1"):
        raise ParserError("unsupported nmap schema version")
    hosts = root.findall("host")
    records = [{"host": host} for host in hosts[: schema.record_budget]]
    suppressed = max(0, len(hosts) - len(records))
    issues = (
        [ParseIssue(code="record-budget", detail=f"{suppressed} hosts suppressed")]
        if suppressed
        else []
    )
    return records, issues, 0, suppressed


def _text_records(
    lines: list[str], schema: ParserSchema
) -> tuple[list[dict[str, Any]], list[ParseIssue], int, int]:
    records = [{"host": line} for line in lines[: schema.record_budget]]
    suppressed = max(0, len(lines) - len(records))
    issues = (
        [ParseIssue(code="record-budget", detail=f"{suppressed} records suppressed")]
        if suppressed
        else []
    )
    return records, issues, 0, suppressed


def _intel_text_records(
    text: str, schema: ParserSchema, parser: ParserId
) -> tuple[list[dict[str, Any]], list[ParseIssue], int, int]:
    records: list[dict[str, Any]] = []
    malformed = 0
    issues: list[ParseIssue] = []
    for index, line in enumerate(text.splitlines()):
        if not line.strip():
            continue
        parts = line.rstrip("\n").split("\t")
        try:
            if parser is ParserId.SHODAN:
                if parts[0] == "service" and len(parts) >= 3:
                    port = parts[1].split("/", 1)[0]
                    if not records:
                        raise ValueError("service line has no host baseline")
                    records.append(
                        {
                            "ip_str": records[0]["ip_str"],
                            "port": port,
                            "product": parts[2],
                        }
                    )
                elif parts[0] == "subdomain" and len(parts) == 2:
                    records.append({"host": parts[1]})
                elif parts[0] in ("ports", "record", "hostnames"):
                    continue
                else:
                    records.append({"ip_str": parts[0]})
            else:
                if parts[0] == "service" and len(parts) >= 3:
                    if not records:
                        raise ValueError("service line has no host baseline")
                    records.append(
                        {
                            "ip": records[0]["ip"],
                            "port": parts[1].split("/", 1)[0],
                            "service_name": parts[2],
                        }
                    )
                elif parts[0] == "dns" and len(parts) == 2:
                    records.extend({"host": item} for item in parts[1].split(",")[:25])
                elif parts[0] == "hit" and len(parts) >= 2:
                    records.append({"ip": parts[1]})
                else:
                    records.append({"ip": parts[0]})
        except (ValueError, IndexError) as exc:
            malformed += 1
            issues.append(ParseIssue(record_index=index, code="malformed", detail=str(exc)[:300]))
    suppressed = max(0, len(records) - schema.record_budget)
    records = records[: schema.record_budget]
    if suppressed:
        issues.append(ParseIssue(code="record-budget", detail=f"{suppressed} records suppressed"))
    return records, issues, malformed, suppressed


def _output(
    schema: ParserSchema,
    drafts: list[ObservationDraft],
    *,
    issues: list[ParseIssue],
    total: int,
    parsed: int,
    malformed: int,
    suppressed: int,
    input_bytes: int,
    truncated: bool,
) -> ParsedOutput:
    unique: dict[str, ObservationDraft] = {}
    for draft in drafts:
        fingerprint = semantic_fingerprint(
            tool_id=schema.id.value,
            kind=draft.kind,
            value=draft.value,
            asset_refs=draft.asset_refs,
        )
        unique.setdefault(fingerprint, draft)
    observations = tuple(unique.values())
    duplicates = len(drafts) - len(observations)
    if truncated:
        observations = ()
        issues.append(
            ParseIssue(code="truncated", detail="truncated input emitted no observations")
        )
    groups = _groups(observations)
    return ParsedOutput(
        parser=schema,
        observations=observations,
        issues=tuple(issues[:32]),
        metrics=ExtractionMetrics(
            total=total,
            parsed=parsed,
            duplicates_collapsed=duplicates,
            malformed=malformed,
            suppressed=suppressed,
            observations=len(observations),
            input_bytes=input_bytes,
            truncated=truncated,
        ),
        groups=groups,
    )


def _groups(observations: tuple[ObservationDraft, ...]) -> tuple[CorrelationGroup, ...]:
    grouped: dict[str, list[ObservationDraft]] = {}
    for observation in observations:
        for asset in observation.asset_refs or ("unscoped",):
            grouped.setdefault(asset, []).append(observation)
    groups = []
    for asset in sorted(grouped):
        items = grouped[asset]
        values = tuple(dict.fromkeys(item.value[:400] for item in items))[:8]
        groups.append(
            CorrelationGroup(
                asset=asset[:2048],
                kinds=tuple(sorted({item.kind.value for item in items})),
                values=values,
                records=len(items),
            )
        )
    return tuple(groups[:32])


def _text(value: object, limit: int = 200) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        raise ValueError("nested value is not a scalar source claim")
    return str(value).strip()[:limit]


def _host(value: object) -> str:
    host = _text(value, 253).casefold().rstrip(".")
    if not host or any(character.isspace() for character in host) or "\x00" in host:
        raise ValueError("host is absent or malformed")
    return host


def _target(value: object) -> str:
    target = _text(value, 2048)
    if not target:
        raise ValueError("target is absent")
    if urlsplit(target).scheme in ("http", "https"):
        return canonical_endpoint(target)
    return _host(target)


def _draft(
    kind: ObservationKind,
    value: str,
    assets: tuple[str, ...],
    *,
    confidence: float = 1.0,
    parser: str,
) -> ObservationDraft:
    return ObservationDraft(
        kind=kind,
        value=value[:4000],
        asset_refs=assets,
        confidence=confidence,
        parser_version=f"{parser}@1",
    )


def _httpx(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    url = canonical_endpoint(str(record.get("url") or record.get("input") or ""))
    status = _text(record.get("status_code", record.get("status-code", "?")), 20) or "?"
    title = _text(record.get("title"), 120)
    drafts = [
        _draft(
            ObservationKind.ENDPOINT,
            f"url={url} status={status} title={title}",
            (url,),
            parser="httpx",
        )
    ]
    host = _host(record.get("host") or urlsplit(url).hostname)
    drafts.append(_draft(ObservationKind.HOST, f"host={host}", (host,), parser="httpx"))
    try:
        port = record.get("port") or urlsplit(url).port
    except ValueError as exc:
        raise ValueError("httpx port is invalid") from exc
    scheme = _text(record.get("scheme"), 20) or urlsplit(url).scheme
    drafts.append(
        _draft(
            ObservationKind.SERVICE,
            f"service={scheme or 'unknown'} port={port or 'default'} status={status}",
            (url,),
            parser="httpx",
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
            _draft(
                ObservationKind.VERSION,
                f"technology={_text(technology, 200)}",
                (url,),
                confidence=0.7,
                parser="httpx",
            )
        )
    return tuple(drafts)


def _nuclei(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    template = _text(record.get("template") or record.get("template-id"), 300)
    target = _target(record.get("matched-at") or record.get("host"))
    info = record.get("info") or {}
    if not isinstance(info, dict):
        raise ValueError("nuclei info is not an object")
    matcher = _text(record.get("matcher-name") or record.get("matcher_name"), 200)
    severity = _text(info.get("severity"), 30).casefold() or "unknown"
    name = _text(info.get("name"), 200)
    return (
        _draft(
            ObservationKind.CANDIDATE,
            f"template={template} matcher={matcher} target={target} "
            f"severity={severity} name={name} source_claim=candidate",
            (target,),
            confidence=0.6,
            parser="nuclei",
        ),
    )


def _ffuf(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    raw_results = record.get("results")
    results: list[Any] = raw_results if isinstance(raw_results, list) else [record]
    drafts = []
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("ffuf result is not an object")
        url = canonical_endpoint(str(item.get("url") or ""))
        drafts.append(
            _draft(
                ObservationKind.ENDPOINT,
                f"url={url} status={_text(item.get('status'), 20)} "
                f"length={_text(item.get('length'), 20)} words={_text(item.get('words'), 20)}",
                (url,),
                parser="ffuf",
            )
        )
    return tuple(drafts)


def _dnsx(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    host = _host(record.get("host") or record.get("domain"))
    records = record.get("a") or record.get("aaaa") or record.get("cname") or []
    if isinstance(records, str):
        records = [records]
    values = ",".join(_text(item, 300) for item in records[:20])
    return (
        _draft(
            ObservationKind.HOST,
            f"host={host} records={values}",
            (host,),
            parser="dnsx",
        ),
    )


def _subfinder(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    host = _host(record.get("host"))
    return (_draft(ObservationKind.HOST, f"host={host}", (host,), parser="subfinder"),)


def _nmap(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    host_node = record["host"]
    if not isinstance(host_node, ET.Element):
        raise ValueError("nmap host is invalid")
    address = host_node.find("address")
    host = _host(address.get("addr") if address is not None else "")
    drafts = [_draft(ObservationKind.HOST, f"host={host}", (host,), parser="nmap")]
    for port_node in host_node.findall("./ports/port")[:1000]:
        port = _text(port_node.get("portid"), 20)
        protocol = _text(port_node.get("protocol"), 20) or "tcp"
        state_node = port_node.find("state")
        state = _text(state_node.get("state") if state_node is not None else "unknown", 30)
        if state != "open":
            continue
        service_node = port_node.find("service")
        service = _text(service_node.get("name") if service_node is not None else "unknown", 100)
        product = _text(service_node.get("product") if service_node is not None else "", 200)
        version = _text(service_node.get("version") if service_node is not None else "", 200)
        drafts.append(
            _draft(
                ObservationKind.SERVICE,
                f"service={service} port={port}/{protocol} status={state} "
                f"product={product} version={version}",
                (host,),
                parser="nmap",
            )
        )
        if product:
            drafts.append(
                _draft(
                    ObservationKind.VERSION,
                    f"technology={product}" + (f" version={version}" if version else ""),
                    (host,),
                    confidence=1.0 if version else 0.4,
                    parser="nmap",
                )
            )
    return tuple(drafts)


def _wpscan(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    target = _target(record.get("target") or record.get("target_url") or "")
    title = _text(record.get("title") or record.get("name") or record.get("id"), 300)
    reference = record.get("references") or {}
    cve = reference.get("cve") if isinstance(reference, dict) else None
    if isinstance(cve, list):
        cve = ",".join(_text(item, 30) for item in cve[:8])
    severity = _text(record.get("severity") or cve or "unknown", 100)
    slug = _text(record.get("slug") or record.get("id"), 200)
    return (
        _draft(
            ObservationKind.CANDIDATE,
            f"template=wpscan:{slug} matcher=wordpress target={target} "
            f"severity={severity} name={title} source_claim=candidate",
            (target,),
            confidence=0.6,
            parser="wpscan",
        ),
    )


def _shodan(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    if record.get("host") and not record.get("ip_str"):
        host = _host(record["host"])
        return (_draft(ObservationKind.HOST, f"host={host}", (host,), parser="shodan"),)
    return _service_record(record, ip_key="ip_str", parser="shodan")


def _censys(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    if record.get("host") and not record.get("ip"):
        host = _host(record["host"])
        return (_draft(ObservationKind.HOST, f"host={host}", (host,), parser="censys"),)
    if isinstance(record.get("services"), list):
        drafts: list[ObservationDraft] = []
        host = _host(record.get("ip") or record.get("ip_str"))
        drafts.append(_draft(ObservationKind.HOST, f"host={host}", (host,), parser="censys"))
        for service in record["services"][:100]:
            if isinstance(service, dict):
                drafts.extend(
                    _service_record({**service, "ip": host}, ip_key="ip", parser="censys")
                )
        return tuple(drafts)
    return _service_record(record, ip_key="ip", parser="censys")


def _service_record(
    record: dict[str, Any], *, ip_key: str, parser: str
) -> tuple[ObservationDraft, ...]:
    host = _host(record.get(ip_key) or record.get("ip") or record.get("host"))
    if not record.get("port") and not (record.get("service") or record.get("service_name")):
        return (_draft(ObservationKind.HOST, f"host={host}", (host,), parser=parser),)
    port = _text(record.get("port"), 20) or "unknown"
    service = _text(record.get("service") or record.get("service_name"), 100) or "unknown"
    product = _text(record.get("product"), 200)
    version = _text(record.get("version"), 200)
    drafts = [
        _draft(ObservationKind.HOST, f"host={host}", (host,), parser=parser),
        _draft(
            ObservationKind.SERVICE,
            f"service={service} port={port} status=observed product={product} version={version}",
            (host,),
            parser=parser,
        ),
    ]
    if product:
        drafts.append(
            _draft(
                ObservationKind.VERSION,
                f"technology={product}" + (f" version={version}" if version else ""),
                (host,),
                confidence=1.0 if version else 0.4,
                parser=parser,
            )
        )
    return tuple(drafts)


def _research(record: dict[str, Any]) -> tuple[ObservationDraft, ...]:
    citations = record.get("citations") or []
    citation_ids = ",".join(
        _text(citation.get("id"), 100) for citation in citations[:8] if isinstance(citation, dict)
    )
    if record.get("drafts") is not None or (
        record.get("title") and record.get("request_id")
    ):
        title = _text(record.get("title"), 300)
        detail = _text(record.get("detail"), 1600)
        kind = _text(record.get("kind"), 30) or "context"
        status = _text(record.get("status"), 30) or "completed"
        request = _text(record.get("request_id"), 100)
        confidence = float(record.get("confidence", 0.5))
        return (
            _draft(
                ObservationKind.RESEARCH,
                f"kind={kind} status={status} request={request} title={title}\n"
                f"citations={citation_ids}\n{detail}",
                (),
                confidence=confidence,
                parser="research",
            ),
        )
    url = canonical_endpoint(str(record.get("url") or ""))
    title = _text(record.get("title"), 300)
    text = _text(record.get("text"), 1600)
    return (
        _draft(
            ObservationKind.RESEARCH,
            f"url={url} title={title}\n{text}",
            (url,),
            confidence=0.5,
            parser="research",
        ),
    )


def default_parser_registry() -> ParserRegistry:
    return ParserRegistry()


__all__ = ["ParserError", "ParserRegistry", "default_parser_registry"]
