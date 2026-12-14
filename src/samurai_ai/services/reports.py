from __future__ import annotations

import hashlib
import html
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.kernel import ArtifactKind, Finding, FindingStatus
from samurai_ai.domain.operations import Operation, OperationEvent, OperationMode, OperationStatus
from samurai_ai.domain.playbooks import AssetLedgerEntry, scope_target_for_asset
from samurai_ai.domain.reports import (
    BountyReport,
    ManifestFile,
    ReportDocument,
    ReportFormat,
    ReportManifest,
    ReportNotFoundError,
    ReportScopeViolationError,
    ReportSignoff,
    ReportStateError,
)
from samurai_ai.execution.pdf import PdfPrinter
from samurai_ai.services.impact import ImpactService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.report_exports import ReportExportService
from samurai_ai.services.reporting import ReportComposer
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.reports import ReportRepository

_ALLOWED_STATUSES = (OperationStatus.VERIFICATION, OperationStatus.REPORTING)


def _report_operation(operation: object) -> dict[str, Any]:
    """Stable operation metadata: lifecycle status/version/timestamps are noise."""
    data: dict[str, Any] = dict(operation.model_dump(mode="json"))  # type: ignore[attr-defined]
    for key in ("status", "version", "updated_at", "created_at"):
        data.pop(key, None)
    return data


class ReportService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        playbooks: PlaybookService,
        reports: ReportRepository,
        vault: VaultService | None = None,
        impact: ImpactService | None = None,
        capabilities: KillchainService | None = None,
        pdf: PdfPrinter | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.playbooks = playbooks
        self.reports = reports
        self.vault = vault
        self.impact = impact
        self.capabilities = capabilities or KillchainService(operations, kernel)
        self._pdf = pdf

    @property
    def pdf(self) -> PdfPrinter:
        """Built lazily: only a PDF report needs the browser and Docker."""
        if self._pdf is None:
            self._pdf = PdfPrinter()
        return self._pdf

    def generate(
        self,
        operation_id: str,
        format: ReportFormat = ReportFormat.MARKDOWN,
        created_by: str = "operator",
        evidence_version: int | None = None,
        min_impact_points: int | None = None,
    ) -> BountyReport:
        """Render a report; ``evidence_version`` guards against stale evidence.

        A caller that read the finding's evidence at version N and reports later
        gets a refusal when the evidence moved since, instead of a report that
        silently describes something else.
        """
        operation = self.operations.get(operation_id)
        if operation.status not in _ALLOWED_STATUSES:
            raise ReportStateError(
                f"operation {operation_id} is in {operation.status.value}; "
                "reports can be generated in verification or reporting"
            )
        findings = [
            finding
            for finding in self.kernel.kernel.list_findings(operation_id)
            if finding.status in (
                FindingStatus.VALIDATED,
                FindingStatus.REPORTED,
                FindingStatus.FIXED,
            )
        ]
        if not findings:
            raise ReportStateError(
                f"operation {operation_id} has no validated findings to report"
            )
        if evidence_version is not None:
            current = max(finding.evidence_version for finding in findings)
            if current != evidence_version:
                raise ReportStateError(
                    f"evidence moved: report was written against version "
                    f"{evidence_version}, current is {current} — re-read and regenerate"
                )
        assets = self.playbooks.list_assets(operation_id)
        capability_chain = self._capability_chain(operation_id)
        self._check_report_scope(operation, findings, assets, capability_chain)

        document = ReportComposer(
            self.operations,
            self.kernel,
            self.playbooks,
            impact=self.impact,
            capabilities=self.capabilities,
            vault=self.vault,
        ).compose(
            operation_id,
            title=f"Bug Bounty Report: {operation.name}",
            created_by=created_by,
            sections=self._sections_for_operation(operation_id),
        )
        from samurai_ai.services.report_rendering import ReportRenderer

        if not document.chains:
            raise ReportStateError(
                f"operation {operation_id} has no validated findings with current strict proof"
            )
        accepted = {chain.finding_id for chain in document.chains}
        findings = [finding for finding in findings if finding.id in accepted]
        if min_impact_points:
            below = [
                finding
                for finding in findings
                if self._impact_points(finding.id) < min_impact_points
            ]
            if below:
                listed = ", ".join(f"{item.id} ({item.title})" for item in below)
                raise ReportStateError(
                    f"impact below {min_impact_points} points: {listed}; "
                    "escalate first or drop the threshold"
                )
        if format is ReportFormat.JSON:
            redacted = ReportRenderer.render_json(document)
        elif format in (ReportFormat.HTML, ReportFormat.PDF):
            redacted = ReportRenderer.render_html(document)
        else:
            redacted = ReportRenderer.render_markdown(document)
        self.reports.add_document(
            document,
            OperationEvent(
                operation_id=operation_id,
                event_type="report.documented",
                payload={"document_id": document.id, "sha256": document.sha256},
            ),
        )
        report_id = f"rep_{uuid4().hex[:12]}"
        suffix = {
            ReportFormat.JSON: "json",
            ReportFormat.HTML: "html",
        }.get(format, "md")
        html_source: bytes | None = None
        if format is ReportFormat.PDF:
            html_source = redacted.encode("utf-8")
            data = self.pdf.print(redacted, f"pdf{report_id[-6:]}")
            suffix = "pdf"
        else:
            data = redacted.encode("utf-8")
        report = BountyReport(
            id=report_id,
            operation_id=operation_id,
            format=format,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            path=f"reports/{operation_id}/{report_id}.{suffix}",
            finding_ids=tuple(finding.id for finding in findings),
            asset_count=len(assets),
            created_by=created_by,
            document_id=document.id,
            document_sha256=document.sha256,
            evidence_fingerprint=document.evidence_fingerprint,
        )
        directory = self.reports.report_root / operation_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{report.id}.{suffix}").write_bytes(data)
        if html_source is not None:
            # the printable source stays beside the PDF: the PDF can be redone
            source_path = directory / f"{report.id}.source.html"
            source_path.write_bytes(html_source)
            self.kernel.register_artifact(
                operation_id,
                ArtifactKind.FILE,
                html_source.decode("utf-8"),
                summary=f"PDF report {report.id} as a governed artifact",
                created_by=created_by,
                data=data,
                extension="pdf",
            )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="report.generated",
            payload={
                "report_id": report.id,
                "format": format.value,
                "findings": len(findings),
            },
        )
        self.reports.add_report(report, event)
        plan = self.kernel.kernel.get_current_plan(operation_id)
        gate_id = None
        task_id = None
        if plan is not None:
            gate = next(
                (g for g in plan.gates if "final-report" in g.required_artifacts), None
            )
            task = next(
                (t for t in plan.tasks if "final-report" in t.required_artifacts), None
            )
            gate_id = gate.id if gate is not None else None
            task_id = task.id if task is not None else None
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            document.model_dump_json(indent=2),
            summary=f"Canonical report document {document.id}",
            created_by=created_by,
        )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            redacted,
            summary=f"Bug bounty report {report.id}",
            requirement="final-report",
            task_id=task_id,
            gate_id=gate_id,
            created_by=created_by,
        )
        return report

    def signoff_document(
        self, operation_id: str, document_id: str, *, actor: str = "operator"
    ) -> ReportSignoff:
        document = self.reports.get_document(operation_id, document_id)
        if document is None:
            raise ReportNotFoundError(
                f"document {document_id} not found in operation {operation_id}"
            )
        return self._exporter().signoff(
            document, self._sections_for(document), actor=actor
        )

    def document_status(self, operation_id: str, document_id: str) -> dict[str, Any]:
        document = self.reports.get_document(operation_id, document_id)
        if document is None:
            raise ReportNotFoundError(
                f"document {document_id} not found in operation {operation_id}"
            )
        return self._exporter().status(document, self._sections_for(document))

    def assert_report_exportable(self, report: BountyReport) -> None:
        if report.document_id is None:
            raise ReportStateError("legacy reports require regeneration before export")
        document = self.reports.get_document(report.operation_id, report.document_id)
        if document is None or document.sha256 != report.document_sha256:
            raise ReportStateError("report document is missing or does not match the rendition")
        self._exporter().assert_exportable(document, self._sections_for(document))

    def read_signed_report(self, report_id: str) -> tuple[BountyReport, bytes]:
        report = self.reports.get_report(report_id)
        if report is None:
            raise ReportNotFoundError(f"report not found: {report_id}")
        with self.operations.repository.database.transaction():
            self.assert_report_exportable(report)
            root = (self.reports.report_root / report.operation_id).resolve()
            path = (self.reports.report_root.parent / report.path).resolve()
            if not path.is_relative_to(root):
                raise ReportStateError("report path escapes the controlled report store")
            data = path.read_bytes()
            if (
                len(data) != report.size_bytes
                or hashlib.sha256(data).hexdigest() != report.sha256
            ):
                raise ReportStateError("report rendition hash or size does not match its record")
            return report, data

    def _exporter(self) -> ReportExportService:
        return ReportExportService(
            self.operations, self.kernel, self.playbooks, self.reports, self.vault
        )

    def _sections_for(self, document: ReportDocument) -> dict[str, Any]:
        return self._sections_for_operation(document.operation_id)

    def _sections_for_operation(self, operation_id: str) -> dict[str, Any]:
        operation = self.operations.get(operation_id)
        if operation.mode is OperationMode.CTF_HTB:
            from samurai_ai.services.ctf import CtfService
            from samurai_ai.storage.ctf import CtfRepository

            return CtfService(
                self.operations,
                self.kernel,
                CtfRepository(self.operations.repository.database),
                self.vault,
            ).reporting_sections(operation_id)
        if operation.mode is OperationMode.RED_TEAM:
            from samurai_ai.services.redteam import RedTeamService
            from samurai_ai.storage.redteam import RedTeamRepository

            return RedTeamService(
                self.operations,
                self.kernel,
                RedTeamRepository(self.operations.repository.database),
                self.vault,
            ).reporting_sections(operation_id)
        return self.reporting_sections(operation_id)

    def export(
        self,
        operation_id: str,
        report_id: str,
        dest_dir: Path,
        *,
        actor: str = "operator",
    ) -> ReportManifest:
        self.operations.get(operation_id)
        report = self.reports.get_report(report_id)
        if report is None or report.operation_id != operation_id:
            raise ReportNotFoundError(
                f"report {report_id} not found in operation {operation_id}"
            )
        if report.document_id is None:
            raise ReportStateError("legacy reports require regeneration before export")
        document = self.reports.get_document(operation_id, report.document_id)
        if document is None or document.sha256 != report.document_sha256:
            raise ReportStateError("report document is missing or does not match the rendition")
        return self._exporter().export(
            document=document,
            report_id=report.id,
            format=report.format,
            rendition_path=self.reports.report_root.parent / report.path,
            rendition_sha256=report.sha256,
            finding_ids=report.finding_ids,
            sections=lambda: self._sections_for_operation(operation_id),
            dest_dir=dest_dir,
            actor=actor,
            event_type="report.exported",
        )

    def mark_reported(self, operation_id: str, finding_ids: list[str]) -> list[Finding]:
        self.operations.get(operation_id)
        updated: list[Finding] = []
        for finding_id in finding_ids:
            finding = self.kernel.mark_reported(finding_id)
            updated.append(finding)
        return updated

    def reporting_sections(self, operation_id: str) -> dict[str, Any]:
        operation = self.operations.get(operation_id)
        assets = self.playbooks.list_assets(operation_id)
        findings = [
            finding
            for finding in self.kernel.kernel.list_findings(operation_id)
            if finding.status in (
                FindingStatus.VALIDATED,
                FindingStatus.REPORTED,
                FindingStatus.FIXED,
            )
        ]
        accepted = {
            chain.finding_id
            for chain in ReportComposer(
                self.operations,
                self.kernel,
                self.playbooks,
                impact=self.impact,
                capabilities=self.capabilities,
                vault=self.vault,
            ).compose(operation_id).chains
        }
        findings = [finding for finding in findings if finding.id in accepted]
        return {
            "operation": _report_operation(operation),
            "assets": [asset.model_dump(mode="json") for asset in assets],
            "findings": [
                {
                    **finding.model_dump(mode="json"),
                    "evidence": [
                        artifact.model_dump(mode="json")
                        for artifact_id in finding.evidence_ids
                        if (artifact := self.kernel.kernel.get_artifact(artifact_id))
                        is not None
                    ],
                }
                for finding in findings
            ],
        }

    def _check_report_scope(
        self,
        operation: Operation,
        findings: list[Finding],
        assets: list[AssetLedgerEntry],
        capability_chain: dict[str, Any],
    ) -> None:
        targets = {
            scope_target_for_asset(entry.kind, entry.value) for entry in assets
        }
        for finding in findings:
            record = self.playbooks.playbooks.get_fingerprint_for_finding(finding.id)
            if record is not None:
                targets.add(record.asset)
        for achievement in capability_chain["achievements"]:
            asset = achievement["context"].get("asset")
            if asset:
                targets.add(str(asset))
        violations = [
            target
            for target in sorted(targets)
            if not operation.scope.evaluate(target).allowed
        ]
        if violations:
            event = OperationEvent(
                operation_id=operation.id,
                event_type="report.rejected",
                payload={"reason": "out-of-scope", "targets": violations},
            )
            self.operations.repository.append_event(event)
            raise ReportScopeViolationError(
                f"report references out-of-scope targets: {', '.join(violations)}"
            )

    @classmethod
    def _redact_json_value(cls, value: Any, redactor: SecretRedactor) -> Any:
        return redact_json_value(value, redactor)

    def _capability_chain(self, operation_id: str) -> dict[str, Any]:
        snapshot = self.capabilities.access_snapshot(operation_id)
        chain: dict[str, Any] = snapshot.model_dump(
            mode="json", exclude={"drafts"}
        )
        for health in chain["health"]:
            health.pop("runtime_id", None)
        return chain

    def _build_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = SecretRedactor()
        if self.vault is not None:
            for metadata in self.vault.list_metadata(operation_id):
                redactor.register(self.vault.get(metadata.name, metadata.operation_id))
        return redactor

    def _render_markdown(
        self,
        operation: Operation,
        findings: list[Finding],
        assets: list[AssetLedgerEntry],
        capability_chain: dict[str, Any],
    ) -> str:
        lines = [
            f"# Bug Bounty Report: {operation.name}",
            "",
            f"- operation: {operation.id}",
            f"- mode: {operation.mode.value}",
            f"- scope includes: {', '.join(operation.scope.includes)}",
            f"- scope excludes: {', '.join(operation.scope.excludes) or '(none)'}",
            "",
        ]
        rules = self.playbooks.playbooks.get_rules(operation.id)
        if rules is not None:
            lines.extend(["## Program Rules", "", "```", rules.describe(), "```", ""])
        lines.append("## Assets")
        lines.append("")
        if assets:
            for entry in assets:
                lines.append(f"- `{entry.kind.value}` {entry.value}")
        else:
            lines.append("(no assets recorded)")
        lines.append("")
        lines.extend(self._markdown_capability_chain(capability_chain))
        lines.append("## Validated Findings")
        lines.append("")
        for finding in findings:
            lines.extend(
                [
                    f"### {finding.title}",
                    "",
                    f"- id: {finding.id}",
                    f"- severity: {finding.severity.value}",
                    f"- summary: {finding.summary or '(none)'}",
                    f"- remediation: {finding.remediation or '(none)'}",
                    f"- impact: {self._impact_note(finding.id)}",
                    "- evidence:",
                ]
            )
            for evidence_id in finding.evidence_ids:
                artifact = self.kernel.kernel.get_artifact(evidence_id)
                if artifact is None:
                    continue
                lines.append(
                    f"  - {artifact.id} sha256={artifact.sha256} {artifact.summary}"
                )
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _markdown_capability_chain(chain: dict[str, Any]) -> list[str]:
        lines = ["## Capability Chain", "", "### Current Access", ""]
        if chain["current"]:
            for current in chain["current"]:
                lines.append(
                    f"- `{current['asset']}` level={current['level']} "
                    f"identity={current['identity_id']} session={current['session_id']} "
                    f"capability={current['capability_id']}"
                )
        else:
            lines.append("(no current access authority)")
        lines.extend(["", "### Historical Capabilities", ""])
        if not chain["achievements"]:
            lines.append("(no typed access capabilities)")
        for achievement in chain["achievements"]:
            asset = achievement["context"].get("asset") or "-"
            refs = ",".join(ref["id"] for ref in achievement["evidence_refs"])
            lines.append(
                f"- `{achievement['id']}` {achievement['kind']} phase={achievement['phase']} "
                f"asset={asset} actor={achievement['created_by']} evidence={refs}"
            )
        lines.extend(["", "### Session Health", ""])
        if not chain["health"]:
            lines.append("(no session health events)")
        for health in chain["health"]:
            refs = ",".join(ref["id"] for ref in health["evidence_refs"])
            lines.append(
                f"- `{health['session_id']}` {health['state']} reason={health['reason']} "
                f"evidence={refs}"
            )
        lines.append("")
        return lines

    @staticmethod
    def _html_capability_chain(
        chain: dict[str, Any], esc: Callable[[object], str]
    ) -> list[str]:
        lines = ["<h2>Capability Chain</h2>", "<h3>Current Access</h3>"]
        if chain["current"]:
            lines.append("<ul>")
            for current in chain["current"]:
                lines.append(
                    f"<li><code>{esc(current['asset'])}</code> "
                    f"level={esc(current['level'])} identity={esc(current['identity_id'])} "
                    f"session={esc(current['session_id'])} "
                    f"capability={esc(current['capability_id'])}</li>"
                )
            lines.append("</ul>")
        else:
            lines.append("<p>(no current access authority)</p>")
        lines.append("<h3>Historical Capabilities</h3>")
        if not chain["achievements"]:
            lines.append("<p>(no typed access capabilities)</p>")
        for achievement in chain["achievements"]:
            asset = achievement["context"].get("asset") or "-"
            refs = ",".join(ref["id"] for ref in achievement["evidence_refs"])
            lines.append(
                f"<p><code>{esc(achievement['id'])}</code> "
                f"{esc(achievement['kind'])} phase={esc(achievement['phase'])} "
                f"asset={esc(asset)} actor={esc(achievement['created_by'])} "
                f"evidence={esc(refs)}</p>"
            )
        lines.append("<h3>Session Health</h3>")
        if not chain["health"]:
            lines.append("<p>(no session health events)</p>")
        for health in chain["health"]:
            refs = ",".join(ref["id"] for ref in health["evidence_refs"])
            lines.append(
                f"<p><code>{esc(health['session_id'])}</code> {esc(health['state'])} "
                f"reason={esc(health['reason'])} evidence={esc(refs)}</p>"
            )
        return lines

    def _impact_points(self, finding_id: str) -> int:
        if self.impact is None:
            return 0
        try:
            return self.impact.state(finding_id).points
        except Exception:
            return 0

    def _impact_note(self, finding_id: str) -> str:
        """Graded impact, when the ladder was used; otherwise say so plainly."""
        if self.impact is None:
            return "not graded"
        try:
            state = self.impact.state(finding_id)
        except Exception:
            return "not graded"
        level = state.level
        if level is None:
            return "not graded"
        reportable = "reportable" if state.reportable else "below threshold"
        return f"{level.value} ({state.points} points, {reportable})"

    def _render_html(
        self,
        operation: Operation,
        findings: list[Finding],
        assets: list[AssetLedgerEntry],
        capability_chain: dict[str, Any],
    ) -> str:
        def esc(value: object) -> str:
            return html.escape(str(value))

        lines = [
            "<!DOCTYPE html>",
            '<html lang="en"><head><meta charset="utf-8">',
            f"<title>Bug Bounty Report: {esc(operation.name)}</title>",
            "<style>body{font-family:system-ui,sans-serif;margin:2em;}"
            "table{border-collapse:collapse;}td,th{border:1px solid #999;"
            "padding:4px 8px;text-align:left;}h1,h2,h3{color:#8b0000;}"
            ".severity-critical,.severity-high{color:#b00020;font-weight:bold;}</style>",
            "</head><body>",
            f"<h1>Bug Bounty Report: {esc(operation.name)}</h1>",
            "<table>"
            f"<tr><th>operation</th><td>{esc(operation.id)}</td></tr>"
            f"<tr><th>mode</th><td>{esc(operation.mode.value)}</td></tr>"
            f"<tr><th>scope includes</th><td>"
            f"{esc(', '.join(operation.scope.includes))}</td></tr>"
            f"<tr><th>scope excludes</th><td>"
            f"{esc(', '.join(operation.scope.excludes) or '(none)')}</td></tr>"
            "</table>",
        ]
        rules = self.playbooks.playbooks.get_rules(operation.id)
        if rules is not None:
            lines.extend(
                ["<h2>Program Rules</h2>", f"<pre>{esc(rules.describe())}</pre>"]
            )
        lines.append("<h2>Assets</h2>")
        if assets:
            lines.append("<ul>")
            for entry in assets:
                lines.append(
                    f"<li><code>{esc(entry.kind.value)}</code> {esc(entry.value)}</li>"
                )
            lines.append("</ul>")
        else:
            lines.append("<p>(no assets recorded)</p>")
        lines.extend(self._html_capability_chain(capability_chain, esc))
        lines.append("<h2>Validated Findings</h2>")
        for finding in findings:
            lines.append(
                f"<h3 class=\"severity-{esc(finding.severity.value)}\">"
                f"{esc(finding.title)}</h3>"
            )
            lines.append(
                "<table>"
                f"<tr><th>id</th><td>{esc(finding.id)}</td></tr>"
                f"<tr><th>severity</th><td>{esc(finding.severity.value)}</td></tr>"
                f"<tr><th>summary</th><td>{esc(finding.summary or '(none)')}</td></tr>"
                f"<tr><th>impact</th><td>{esc(self._impact_note(finding.id))}</td></tr>"
                f"<tr><th>remediation</th><td>"
                f"{esc(finding.remediation or '(none)')}</td></tr>"
                "</table>"
            )
            evidence_items = []
            for evidence_id in finding.evidence_ids:
                artifact = self.kernel.kernel.get_artifact(evidence_id)
                if artifact is None:
                    continue
                evidence_items.append(
                    f"<li>{esc(artifact.id)} sha256={esc(artifact.sha256)} "
                    f"{esc(artifact.summary)}</li>"
                )
            if evidence_items:
                lines.append("<ul>" + "".join(evidence_items) + "</ul>")
        lines.append("</body></html>")
        return "\n".join(lines)

    def _render_json(
        self,
        operation: Operation,
        findings: list[Finding],
        assets: list[AssetLedgerEntry],
        capability_chain: dict[str, Any],
    ) -> str:
        payload = {
            "operation": {
                "id": operation.id,
                "name": operation.name,
                "mode": operation.mode.value,
                "scope": operation.scope.model_dump(mode="json"),
            },
            "assets": [
                {"kind": entry.kind.value, "value": entry.value} for entry in assets
            ],
            "capability_chain": capability_chain,
            "findings": [
                {
                    "id": finding.id,
                    "title": finding.title,
                    "severity": finding.severity.value,
                    "summary": finding.summary,
                    "remediation": finding.remediation,
                    "evidence": [
                        artifact.model_dump(mode="json")
                        for evidence_id in finding.evidence_ids
                        if (artifact := self.kernel.kernel.get_artifact(evidence_id))
                        is not None
                    ],
                }
                for finding in findings
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _manifest_entry(path: Path, name: str) -> ManifestFile:
        data = path.read_bytes()
        return ManifestFile(
            path=name,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )
