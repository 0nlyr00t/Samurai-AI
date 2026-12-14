"""Pure, lossless renderers for the canonical report document.

The document has already been composed, redacted, and authorized by the caller.
This module only serializes that snapshot: it does not resolve evidence, execute
replay steps, or access models, secrets, files, browsers, or PDF tooling.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from html import escape as html_escape
from typing import Any

from samurai_ai.domain.evidence import EvidenceRef
from samurai_ai.domain.reports import (
    ReportChain,
    ReportDocument,
    ReportFact,
    ReportReplayStep,
    ReportUnresolved,
)


def _text(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _markdown(value: object) -> str:
    """Keep model text inline without allowing it to create Markdown structure."""
    text = _text(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    # Preserve intra-word underscores and the existing redaction marker's stars.
    return re.sub(r"([\\`\[\]<>|])", r"\\\1", text)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def _markdown_code(value: Any, *, language: str = "json") -> list[str]:
    """Use a fence longer than every backtick run in the supplied content."""
    content = value if isinstance(value, str) and not language else _json_text(value)
    longest = max((len(match.group()) for match in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}{language}", content, fence]


def _ref(ref: EvidenceRef) -> str:
    return f"{ref.kind.value}:{ref.id}:{ref.role.value}"


def _refs(refs: tuple[EvidenceRef, ...]) -> str:
    return ", ".join(_ref(ref) for ref in refs) if refs else "(none)"


def _html_ref(ref: EvidenceRef) -> str:
    return html_escape(_ref(ref), quote=True)


def _html_refs(refs: tuple[EvidenceRef, ...]) -> str:
    return ", ".join(_html_ref(ref) for ref in refs) if refs else "(none)"


def _html_code(value: Any, *, language: str = "json") -> str:
    content = value if isinstance(value, str) and not language else _json_text(value)
    class_attribute = f' class="language-{language}"' if language else ""
    return f"<pre><code{class_attribute}>{html_escape(content, quote=True)}</code></pre>"


def _html_definition(term: str, value: object) -> str:
    return (
        f"<dt>{html_escape(term, quote=True)}</dt><dd>{html_escape(_text(value), quote=True)}</dd>"
    )


def _markdown_replay(step: ReportReplayStep) -> list[str]:
    lines = [
        (
            f"- **Run {_markdown(step.run_id)}** — tool `{_markdown(step.tool_id)}` "
            f"version {_markdown(step.tool_version)}; status {_markdown(step.status)}; "
            f"external outcome {_markdown(step.external_outcome)}; "
            f"replayable {_markdown(step.replayable)}"
        ),
        f"  - Started: {_markdown(step.started_at)}; finished: {_markdown(step.finished_at)}",
        (
            f"  - Template: {_markdown(step.template_id)}; version "
            f"{_markdown(step.template_version)}; SHA-256 {_markdown(step.template_sha256)}"
        ),
        f"  - Artifacts: {_markdown(', '.join(step.artifact_ids) or '(none)')}",
        f"  - Traffic: {_markdown(', '.join(step.traffic_ids) or '(none)')}",
        "  - Artifact SHA-256:",
    ]
    lines.extend(_markdown_code(step.artifact_sha256))
    lines.append("  - Traffic SHA-256:")
    lines.extend(_markdown_code(step.traffic_sha256))
    return lines


def _html_replay(step: ReportReplayStep) -> list[str]:
    return [
        "<article>",
        f"<h5>Run {html_escape(step.run_id, quote=True)}</h5>",
        "<dl>",
        _html_definition("Tool", step.tool_id),
        _html_definition("Tool version", step.tool_version),
        _html_definition("Status", step.status),
        _html_definition("External outcome", step.external_outcome),
        _html_definition("Replayable", step.replayable),
        _html_definition("Started", step.started_at),
        _html_definition("Finished", step.finished_at),
        _html_definition("Template", step.template_id),
        _html_definition("Template version", step.template_version),
        _html_definition("Template SHA-256", step.template_sha256),
        _html_definition("Artifacts", ", ".join(step.artifact_ids) or "(none)"),
        _html_definition("Traffic", ", ".join(step.traffic_ids) or "(none)"),
        "</dl>",
        "<h6>Artifact SHA-256</h6>",
        _html_code(step.artifact_sha256),
        "<h6>Traffic SHA-256</h6>",
        _html_code(step.traffic_sha256),
        "</article>",
    ]


def _markdown_facts(facts: tuple[ReportFact, ...]) -> list[str]:
    if not facts:
        return ["(none)", ""]
    lines: list[str] = []
    for fact in facts:
        lines.extend(
            [
                f"- **{_markdown(fact.id)}** — kind {_markdown(fact.kind)}; "
                f"status {_markdown(fact.status)}",
                f"  - Evidence/control roles: {_markdown(_refs(fact.evidence_refs))}",
            ]
        )
        if fact.kind == "impact" and "level" in fact.data:
            reportable = "reportable" if fact.data.get("reportable") else "not reportable"
            lines.append(
                f"  - impact: {_markdown(fact.data['level'])} "
                f"({_markdown(fact.data.get('points', 0))} points, {reportable})"
            )
        lines.extend(
            [
                "  - Data:",
                *_markdown_code(fact.data),
            ]
        )
    lines.append("")
    return lines


def _html_facts(facts: tuple[ReportFact, ...]) -> list[str]:
    if not facts:
        return ["<p>(none)</p>"]
    lines: list[str] = []
    for fact in facts:
        lines.extend(
            [
                "<article>",
                f"<h5>{html_escape(fact.id, quote=True)}</h5>",
                "<dl>",
                _html_definition("Kind", fact.kind),
                _html_definition("Status", fact.status),
                "</dl>",
                f"<p><strong>Evidence/control roles:</strong> {_html_refs(fact.evidence_refs)}</p>",
                _html_code(fact.data),
                "</article>",
            ]
        )
    return lines


def _markdown_chain(chain: ReportChain) -> list[str]:
    cleanup = chain.cleanup
    lines = [
        f"### {_markdown(chain.title)}",
        "",
        f"- **Finding ID:** {_markdown(chain.finding_id)}",
        f"- **Status:** {_markdown(chain.status)}",
        f"- **Finding version:** {_markdown(chain.finding_version)}",
        f"- **Evidence version:** {_markdown(chain.evidence_version)}",
        f"- **Summary:** {_markdown(chain.summary)}",
        "",
        "#### Assets",
        "",
    ]
    if not chain.assets:
        lines.extend(["(none)", ""])
    for asset in chain.assets:
        lines.extend(
            [
                f"- **{_markdown(asset.id)}** — {_markdown(asset.kind)}: {_markdown(asset.value)}",
                f"  - Revision {_markdown(asset.revision)}; status {_markdown(asset.status)}",
                f"  - Evidence refs: {_markdown(_refs(asset.evidence_refs))}",
            ]
        )
    lines.extend(["", "#### Observations", ""])
    if not chain.observations:
        lines.extend(["(none)", ""])
    for observation in chain.observations:
        lines.extend(
            [
                f"- **{_markdown(observation.id)}** — kind {_markdown(observation.kind)}; "
                f"run {_markdown(observation.run_id)}",
                f"  - Parser version {_markdown(observation.parser_version)}; "
                f"created {_markdown(observation.created_at)}",
                f"  - Artifacts: {_markdown(', '.join(observation.artifact_ids) or '(none)')}",
            ]
        )
    lines.extend(
        [
            "",
            "#### Reproduction",
            "",
            f"Evidence and control roles: {_markdown(_refs(chain.evidence_refs))}",
            "",
        ]
    )
    if not chain.replay:
        lines.extend(["(no replay steps)", ""])
    for step in chain.replay:
        lines.extend(_markdown_replay(step))
    lines.extend(["", "#### Verification and Controls", ""])
    lines.extend(_markdown_facts(chain.verifications))
    lines.extend(["#### Impact", ""])
    lines.extend(_markdown_facts(chain.impacts))
    lines.extend(["#### Retests", ""])
    lines.extend(_markdown_facts(chain.retests))
    lines.extend(
        [
            "#### Cleanup",
            "",
            f"- **State:** {_markdown(cleanup.state.value)}",
            f"- **Local staging:** {_markdown(cleanup.local_staging.value)}",
            f"- **Target rollback:** {_markdown(cleanup.target_rollback.value)}",
            f"- **Execution refs:** {_markdown(_refs(cleanup.execution_refs))}",
            f"- **Verification refs:** {_markdown(_refs(cleanup.verification_refs))}",
            "- **Plan:**",
        ]
    )
    lines.extend(_markdown_code(cleanup.plan, language="") if cleanup.plan else ["  (none)"])
    lines.append("")
    return lines


def _html_chain(chain: ReportChain) -> list[str]:
    cleanup = chain.cleanup
    lines = [
        "<article>",
        f"<h3>{html_escape(chain.title, quote=True)}</h3>",
        "<dl>",
        _html_definition("Finding ID", chain.finding_id),
        _html_definition("Status", chain.status),
        _html_definition("Finding version", chain.finding_version),
        _html_definition("Evidence version", chain.evidence_version),
        _html_definition("Summary", chain.summary),
        "</dl>",
        "<h4>Assets</h4>",
    ]
    if not chain.assets:
        lines.append("<p>(none)</p>")
    for asset in chain.assets:
        lines.extend(
            [
                "<article>",
                f"<h5>{html_escape(asset.id, quote=True)}</h5>",
                "<dl>",
                _html_definition("Kind", asset.kind),
                _html_definition("Value", asset.value),
                _html_definition("Revision", asset.revision),
                _html_definition("Status", asset.status),
                "</dl>",
                f"<p><strong>Evidence refs:</strong> {_html_refs(asset.evidence_refs)}</p>",
                "</article>",
            ]
        )
    lines.append("<h4>Observations</h4>")
    if not chain.observations:
        lines.append("<p>(none)</p>")
    for observation in chain.observations:
        lines.extend(
            [
                "<article>",
                f"<h5>{html_escape(observation.id, quote=True)}</h5>",
                "<dl>",
                _html_definition("Run", observation.run_id),
                _html_definition("Kind", observation.kind),
                _html_definition("Parser version", observation.parser_version),
                _html_definition("Artifacts", ", ".join(observation.artifact_ids) or "(none)"),
                _html_definition("Created", observation.created_at),
                "</dl>",
                "</article>",
            ]
        )
    lines.extend(
        [
            "<h4>Reproduction</h4>",
            "<p><strong>Evidence and control roles:</strong> "
            f"{_html_refs(chain.evidence_refs)}</p>",
        ]
    )
    if not chain.replay:
        lines.append("<p>(no replay steps)</p>")
    for step in chain.replay:
        lines.extend(_html_replay(step))
    lines.append("<h4>Verification and Controls</h4>")
    lines.extend(_html_facts(chain.verifications))
    lines.append("<h4>Impact</h4>")
    lines.extend(_html_facts(chain.impacts))
    lines.append("<h4>Retests</h4>")
    lines.extend(_html_facts(chain.retests))
    lines.extend(
        [
            "<h4>Cleanup</h4>",
            "<dl>",
            _html_definition("State", cleanup.state.value),
            _html_definition("Local staging", cleanup.local_staging.value),
            _html_definition("Target rollback", cleanup.target_rollback.value),
            "</dl>",
            f"<p><strong>Execution refs:</strong> {_html_refs(cleanup.execution_refs)}</p>",
            f"<p><strong>Verification refs:</strong> {_html_refs(cleanup.verification_refs)}</p>",
            "<h5>Plan</h5>",
            _html_code(cleanup.plan or "(none)", language=""),
            "</article>",
        ]
    )
    return lines


def _unresolved_entries(
    document: ReportDocument,
) -> tuple[tuple[str, ReportUnresolved], ...]:
    return (
        *(("Document", item) for item in document.unresolved),
        *(
            (f"Finding {chain.finding_id}", item)
            for chain in document.chains
            for item in chain.unresolved
        ),
    )


def _markdown_mode_sections(document: ReportDocument) -> list[str]:
    sections = document.sections
    handled: set[str] = set()
    lines: list[str] = []
    if isinstance(sections.get("challenge"), dict):
        challenge = sections["challenge"]
        lines.extend(
            [
                "## Challenge",
                "",
                f"**{_markdown(challenge.get('name'))}**",
                "",
                _markdown(challenge.get("description") or "(no description)"),
                "",
                "## Hypothesis Log",
                "",
            ]
        )
        hypotheses = sections.get("hypotheses") or []
        if not hypotheses:
            lines.extend(["(no hypotheses recorded)", ""])
        for item in hypotheses:
            lines.append(
                f"- [{item.get('status')}] {_markdown(item.get('title'))} "
                f"({_markdown(item.get('id'))})"
            )
            if item.get("notes"):
                lines.append(f"  - notes: {_markdown(item['notes'])}")
        lines.extend(["", "## Flag Ledger", ""])
        for item in sections.get("flags") or []:
            proof = (
                f" proof={_markdown(item.get('proof_artifact_id'))}"
                if item.get("proof_artifact_id")
                else ""
            )
            lines.append(
                f"- {_markdown(item.get('name'))}: `{_markdown(item.get('value'))}` "
                f"({_markdown(item.get('id'))}){proof}"
            )
        lines.extend(["", "## Solution Replay", ""])
        replay = sections.get("replay") or []
        if not replay:
            lines.extend(["(no governed replay steps)", ""])
        for raw in replay:
            lines.extend(_markdown_replay(ReportReplayStep.model_validate(raw)))
        if sections.get("event_log"):
            lines.extend(["", "## Event Log", ""])
            lines.extend(_markdown_code(sections["event_log"], language="markdown"))
        handled = {"challenge", "hypotheses", "flags", "replay", "event_log"}
    elif isinstance(sections.get("roe"), dict):
        lines.extend(["## Rules of Engagement", ""])
        lines.extend(_markdown_code(sections["roe"]))
        lines.extend(["", "## Attack Path", ""])
        for index, step in enumerate(sections.get("attack_path") or [], start=1):
            lines.append(
                f"{index}. [{step.get('status')}] **{_markdown(step.get('name'))}** "
                f"({_markdown(step.get('technique_id'))}) — detection: "
                f"{_markdown(step.get('detection'))}; "
                f"proof={_markdown(step.get('detection_proof_status'))}; "
                f"outcome={_markdown(step.get('detection_outcome_id'))}"
            )
            if step.get("notes"):
                lines.append(f"   notes: {_markdown(step['notes'])}")
            for artifact in step.get("evidence") or []:
                lines.append(
                    f"   evidence: {_markdown(artifact.get('id'))} "
                    f"sha256={_markdown(artifact.get('sha256'))}"
                )
            if not step.get("evidence") and step.get("evidence_ids"):
                lines.append(
                    "   evidence IDs: "
                    + _markdown(", ".join(str(item) for item in step["evidence_ids"]))
                )
        lines.extend(["", "## Detection Outcomes", ""])
        outcomes = sections.get("detection_outcomes") or []
        for outcome in outcomes:
            lines.append(
                f"- {_markdown(outcome.get('id'))}: {_markdown(outcome.get('verdict'))}; "
                f"action_proven={outcome.get('action_proven')}; "
                f"reason={_markdown(outcome.get('reason'))}"
            )
        lines.extend(_markdown_code(outcomes))
        lines.extend(["", "## Detection Efficacy", ""])
        efficacy = sections.get("detection_efficacy") or {}
        lines.append(
            "Projected strict efficacy: "
            + " ".join(
                f"{name}={efficacy.get(name, 0)}"
                for name in ("detected", "missed", "not-observed", "inconclusive")
            )
        )
        lines.append("")
        lines.extend(_markdown_code(efficacy))
        if sections.get("open_gaps"):
            lines.extend(["", "## Open Improvements", ""])
            lines.extend(f"- {_markdown(gap)}" for gap in sections["open_gaps"])
        lines.extend(["", "## Checkpoints", ""])
        checkpoints = sections.get("checkpoints") or []
        if not checkpoints:
            lines.extend(["(none)", ""])
        for checkpoint in checkpoints:
            lines.append(
                f"- [{checkpoint.get('status')}] {_markdown(checkpoint.get('name'))} "
                f"({_markdown(checkpoint.get('id'))})"
            )
        lines.extend(["", "## Solution Replay", ""])
        replay = sections.get("replay") or []
        if not replay:
            lines.extend(["(no governed replay steps)", ""])
        for raw in replay:
            lines.extend(_markdown_replay(ReportReplayStep.model_validate(raw)))
        handled = {
            "roe",
            "attack_path",
            "detection_outcomes",
            "detection_efficacy",
            "open_gaps",
            "replay",
            "checkpoints",
            "findings",
        }
    lines.extend(["", "## Mode-Specific Sections", ""])
    remaining = {name: value for name, value in sections.items() if name not in handled}
    if not remaining:
        lines.extend(["(none)", ""])
    for name, section in remaining.items():
        lines.extend([f"### {_markdown(name)}", ""])
        lines.extend(_markdown_code(section))
        lines.append("")
    return lines


class ReportRenderer:
    """Serialize one :class:`ReportDocument` without changing its meaning."""

    @staticmethod
    def render_json(document: ReportDocument) -> str:
        """Return the canonical model plus non-authoritative legacy section aliases."""
        payload = document.model_dump(mode="json")
        for name, section in document.sections.items():
            if name not in payload:
                payload[name] = section
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    @staticmethod
    def render_markdown(document: ReportDocument) -> str:
        lines = [
            f"# {_markdown(document.title)}",
            "",
            f"- **Report ID:** {_markdown(document.id)}",
            f"- **Operation:** {_markdown(document.operation_id)}",
            f"- **Mode:** {_markdown(document.mode)}",
            f"- **Schema version:** {_markdown(document.schema_version)}",
            f"- **Created by:** {_markdown(document.created_by)}",
            f"- **Created at:** {_markdown(document.created_at)}",
            f"- **Document SHA-256:** `{document.sha256}`",
            f"- **Evidence fingerprint:** `{_markdown(document.evidence_fingerprint)}`",
            f"- **Scope fingerprint:** `{_markdown(document.scope_fingerprint)}`",
            f"- **Redaction fingerprint:** `{_markdown(document.redaction_fingerprint)}`",
            "",
            "## Validated Findings",
            "",
        ]
        if not document.chains:
            lines.extend(["(none)", ""])
        for chain in document.chains:
            lines.extend(_markdown_chain(chain))
        lines.extend(["## Capability Chain", ""])
        if not document.capability_chain:
            lines.extend(["(none)", ""])
        else:
            lines.extend(_markdown_code(document.capability_chain))
            lines.append("")
        lines.extend(_markdown_mode_sections(document))
        lines.extend(["## Unresolved / Inconclusive", ""])
        entries = _unresolved_entries(document)
        if not entries:
            lines.extend(["(none)", ""])
        for context, item in entries:
            lines.extend(
                [
                    f"### {_markdown(item.reason)} — {_markdown(context)}",
                    "",
                    _markdown(item.detail),
                    "",
                    f"Related IDs: {_markdown(', '.join(item.related_ids) or '(none)')}",
                    "",
                ]
            )
            if item.data:
                lines.extend(_markdown_code(item.data))
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def render_html(document: ReportDocument) -> str:
        title = html_escape(document.title, quote=True)
        lines = [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{title}</title>",
            "</head>",
            "<body>",
            f"<h1>{title}</h1>",
            "<dl>",
            _html_definition("Report ID", document.id),
            _html_definition("Operation", document.operation_id),
            _html_definition("Mode", document.mode),
            _html_definition("Schema version", document.schema_version),
            _html_definition("Created by", document.created_by),
            _html_definition("Created at", document.created_at),
            _html_definition("Document SHA-256", document.sha256),
            _html_definition("Evidence fingerprint", document.evidence_fingerprint),
            _html_definition("Scope fingerprint", document.scope_fingerprint),
            _html_definition("Redaction fingerprint", document.redaction_fingerprint),
            "</dl>",
            "<h2>Validated Findings</h2>",
        ]
        if not document.chains:
            lines.append("<p>(none)</p>")
        for chain in document.chains:
            lines.extend(_html_chain(chain))
        lines.append("<h2>Capability Chain</h2>")
        if not document.capability_chain:
            lines.append("<p>(none)</p>")
        else:
            lines.append(_html_code(document.capability_chain))
        lines.append("<h2>Mode-Specific Sections</h2>")
        if not document.sections:
            lines.append("<p>(none)</p>")
        for name, section in document.sections.items():
            lines.append(f"<h3>{html_escape(name, quote=True)}</h3>")
            lines.append(_html_code(section))
        lines.append("<h2>Unresolved / Inconclusive</h2>")
        entries = _unresolved_entries(document)
        if not entries:
            lines.append("<p>(none)</p>")
        for context, item in entries:
            lines.extend(
                [
                    "<article>",
                    f"<h3>{html_escape(item.reason, quote=True)} — "
                    f"{html_escape(context, quote=True)}</h3>",
                    f"<p>{html_escape(item.detail, quote=True)}</p>",
                    "<p><strong>Related IDs:</strong> "
                    f"{html_escape(', '.join(item.related_ids) or '(none)', quote=True)}</p>",
                    "</article>",
                ]
            )
            if item.data:
                lines.append(_html_code(item.data))
        lines.extend(["</body>", "</html>"])
        return "\n".join(lines) + "\n"


def render_json(document: ReportDocument) -> str:
    return ReportRenderer.render_json(document)


def render_markdown(document: ReportDocument) -> str:
    return ReportRenderer.render_markdown(document)


def render_html(document: ReportDocument) -> str:
    return ReportRenderer.render_html(document)


__all__ = ["ReportRenderer", "render_html", "render_json", "render_markdown"]
