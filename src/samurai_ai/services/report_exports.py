"""Fresh, signed, redacted evidence-package exports for every report mode."""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import shlex
import shutil
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_plus, urlsplit
from uuid import uuid4

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    is_operator_actor,
)
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.playbooks import AssetKind, scope_target_for_asset
from samurai_ai.domain.reports import (
    ManifestExclusion,
    ManifestFile,
    ReportDocument,
    ReportDocumentStatus,
    ReportError,
    ReportExportRecord,
    ReportFormat,
    ReportManifest,
    ReportScopeViolationError,
    ReportSignoff,
    ReportStateError,
)
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.redaction import (
    _CONSTRAINED_VALUE_KEYS,
    _STRUCTURAL_PROVENANCE_KEYS,
    is_schema_key,
    normalize_plain_escapes,
    normalized_json_text,
    redact_json_value,
)
from samurai_ai.services.report_rendering import ReportRenderer
from samurai_ai.services.reporting import ReportComposer
from samurai_ai.services.vault import (
    VaultService,
    keyed_projection_fingerprint,
    load_master_key,
)
from samurai_ai.storage.reports import ReportRepository
from samurai_ai.storage.telemetry import TelemetryRepository

_IDNA_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
_URL = re.compile(r"(?=((?:https?)://[^\s<>\"',;|]+))", re.IGNORECASE)
_AUTHORITY_URL = re.compile(
    r"(?=(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://[^\s<>\"',;|]+))", re.IGNORECASE
)
_IPV6_CANDIDATE = re.compile(
    r"(?<![a-z0-9])\[?[a-f0-9]*:[a-f0-9:]+\]?", re.IGNORECASE
)
_NETWORK_AUTHORITY = re.compile(
    r"(?:^|[^a-z0-9+.-])(?://|\\)([^/\\\s\"']+)", re.IGNORECASE
)
_IPV4_CANDIDATE = re.compile(
    r"(?<![0-9])(?:\d{1,3}\.){3}\d{1,3}(?![0-9])"
)
_BARE_HOST = re.compile(
    r"(?<![\w-])(?:[^\W_]+(?:-[^\W_]+)*\.)+[^\W_]+(?:-[^\W_]+)*_?(?![\w-])"
)
_CIDR = re.compile(
    r"(?<![\w])(?:(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}|[a-f0-9:]+/\d{1,3})",
    re.IGNORECASE,
)
_ATTACK_ID = re.compile(r"\bT\d{4}(?:\.\d{3})?\b", re.IGNORECASE)
_SCHEMA_EXTRA_KEYS = frozenset(
    {
        "report_id", "operation_id", "files", "finding_ids", "document_id",
        "evidence_fingerprint", "exclusions", "created_at", "path", "sha256",
        "size_bytes", "source_sha256", "source_digest", "derivation",
        "source_id", "reason", "id", "document_sha256", "scope_fingerprint",
        "redaction_fingerprint", "actor", "manifest_sha256",
    }
)
_DRIVE_PATH = re.compile(r"(?i)\b[a-z]:(?:\\\\|\\|/)[^\s\"'<>|]*")
_ISO_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b"
)
_NETWORK_COMMAND = re.compile(
    r"(?:^|^- |\b(?:then|and|do|time|nohup|sudo|env|command|timeout|nice|stdbuf|xargs)\b"
    r"(?:\s+(?:-\S+|\w+=\S+|\w+))*\s+)\s*"
    r"(?:[\w./-]*/)?"
    r"\b(ssh|scp|sftp|rsync|smb|winrm|rdp|nc|ncat|netcat|telnet|curl|wget|nmap|ping)\b"
    r"([^\r\n]{0,512})",
    re.IGNORECASE,
)
_MULTI_TARGET_COMMANDS = frozenset({"nmap", "ping", "nc", "ncat", "netcat", "telnet"})
_PROSE_DESTINATION_WORDS = frozenset(
    {
        "to", "is", "are", "was", "were", "uses", "used", "allows", "allow",
        "authentication", "authorization", "the", "a", "an", "and", "or",
        "for", "with", "from", "on", "in", "of", "not", "can", "cannot",
        "has", "have", "be", "been", "being", "this", "that", "it",
        "provides", "supports", "discovers", "offers", "enables",
    }
)
#: words that only make sense as sentence verbs/nouns, never as destinations
_PROSE_SENTENCE_WORDS = frozenset(
    {
        "is", "are", "was", "were", "uses", "used", "allows", "allow",
        "authentication", "authorization", "provides", "supports",
        "discovers", "offers", "enables", "has", "have", "can", "cannot",
    }
)
#: options that consume the following token as their value, per command family
_COMMON_VALUE_OPTIONS = frozenset(
    {
        "--output", "--proxy", "--interface", "--connect-timeout",
        "--data", "--data-raw", "--data-binary", "--header", "--user",
        "--user-agent", "--request", "--write-out", "--max-time",
        "--script", "--top-ports", "--exclude-ports",
    }
)
_COMMAND_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "ssh": frozenset(
        {"-p", "-i", "-o", "-F", "-b", "-c", "-l", "-J", "-W", "-E", "-e", "-D", "-L", "-R", "-m"}
    ),
    "scp": frozenset({"-P", "-i", "-o", "-F", "-c", "-l", "-J"}),
    "sftp": frozenset({"-P", "-i", "-o", "-F", "-b", "-J"}),
    "rsync": frozenset({"-e", "--exclude", "--include"}),
    "nmap": frozenset(
        {
            "-p", "-iL", "-oN", "-oX", "-oG", "-oA", "-i", "-D", "-o",
            "--script", "--top-ports", "--exclude-ports", "--exclude",
            "--exclude-file", "--script-args", "--data-length", "-e",
        }
    ),
    "curl": _COMMON_VALUE_OPTIONS
    | frozenset(
        {
            "-o", "-H", "-d", "-u", "-A", "-e", "-w", "-X", "-b", "-c",
            "-D", "-F", "--cookie-jar", "--cookie", "--form", "--url",
            "--referer", "--dump-header",
        }
    ),
    "wget": _COMMON_VALUE_OPTIONS
    | frozenset({"-O", "-P", "-U", "--output-document", "--output-file"}),
    "nc": frozenset({"-p", "-s", "-w", "-i", "-X", "-x"}),
    "ncat": frozenset({"-p", "-s", "-w", "-i", "-X", "-x", "--proxy"}),
    "netcat": frozenset({"-p", "-s", "-w", "-i", "-X", "-x"}),
}
_HOST_PORT = re.compile(
    r"(?<![a-z0-9_.-])([a-z0-9][a-z0-9-]{0,62}):(\d{1,5})(?![\d.])",
    re.IGNORECASE,
)
_FREEFORM_FIELDS = frozenset(
    {
        "data", "metadata", "payload", "parameters", "plan",
        "request_body", "response_body",
    }
)
_NON_TARGET_FIELDS = frozenset(
    {
        "tool_id", "connector", "parser_version", "mode", "kind", "status",
        "failure_class", "external_outcome", "proof_status", "role",
        "event_type", "derivation", "technique_id", "source_run_id",
    }
)
_MAX_EVIDENCE_FILES = 256
_AMBIGUOUS_SUFFIXES = frozenset({"sh", "py", "md", "js", "ts", "go", "c", "h"})
def _redacted(value: str) -> bool:
    return SecretRedactor.PLACEHOLDER.casefold() in value.casefold()


def _fully_redacted(value: str) -> bool:
    """Only a wholly-redacted token is exempt; partial hosts fail closed."""
    stripped = value.strip().strip("[]")
    return bool(stripped) and stripped.casefold() == SecretRedactor.PLACEHOLDER.casefold()


def _partially_redacted(value: str) -> bool:
    return _redacted(value) and not _fully_redacted(value)


_FILE_COMMAND = re.compile(
    r"(?:^|[\s;&|(`])(?:node|deno|bun|python[0-9.]*|ruby|perl|php|sh|bash|zsh|"
    r"dash|gcc|g\+\+|clang\+*|make|cmake|mvn|gradle|npm|yarn|pnpm|cargo|rustc|"
    r"go|java|javac|dotnet|tee|sed|awk)\b",
    re.IGNORECASE,
)
_FILE_OPERAND = re.compile(
    r"(?:^|\s)(?:-{1,2}(?:[oOpPfFTmSDiL]|o[NXGA]|output|output-document|data-binary"
    r"|exclude-file|cookie-jar|dump-header|form)[A-Za-z]?|>|>>|tee)\s*(?:[^\s]*[=@])?\s*$",
    re.IGNORECASE,
)
_FILE_READ_PREFIX = re.compile(
    r"(?:^|\s)(?:cat|less|more|head|tail|open|type|show|read)\s+$",
    re.IGNORECASE,
)
_FILE_SUFFIXES = frozenset(
    {
        "json", "txt", "md", "html", "htm", "xml", "csv", "log", "pdf",
        "py", "js", "ts", "sh", "yaml", "yml", "toml", "ini", "conf",
        "php", "rb", "pl", "java", "c", "h", "cpp", "hpp", "rs", "go",
        "zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "pem",
        "crt", "key", "pub", "sql", "db", "sqlite", "exe", "dll", "so",
        "bin", "img", "iso", "png", "jpg", "jpeg", "gif", "webp", "svg",
        "doc", "docx", "xls", "xlsx", "ppt", "pptx", "env", "lock", "bak",
    }
)
_KNOWN_FILENAMES = frozenset(
    {
        "user.txt", "root.txt", "proof.txt", "notes.txt", "output.txt",
        "input.txt", "report.md", "document.json", "manifest.json",
        "readme.md", "changelog.md", "license.md", "poc.py", "main.go",
        "index.html",
    }
)
#: fixed renderer vocabulary: labels, never content
_RENDERER_LABELS = frozenset(
    {
        "Report ID", "Operation", "Mode", "Schema version", "Document SHA-256",
        "Evidence fingerprint", "Scope fingerprint", "Redaction fingerprint",
        "Created at", "Created by", "Tool", "Tool version", "Status",
        "External outcome", "Replayable", "Started", "Finished", "Template",
        "Template version", "Template SHA-256", "Artifacts", "Traffic",
        "Capability Chain", "Cleanup", "Local staging", "Target rollback",
        "none", "version", "Related IDs", "Related", "IDs",
        "SHA-256", "Artifact SHA-256", "Traffic SHA-256",
        "Evidence and control roles", "Evidence/control roles",
        "json", "Verification Plan", "Mode-Specific Sections",
        "Unresolved", "Evidence", "Observation", "Assets", "Findings",
    }
)
_RENDERER_LABEL_SYNTAX = re.compile(
    r"\*\*[^*\n]{1,80}?:\*\*|<dt>[^<]{1,80}</dt>|<strong>[^<]{1,80}:</strong>"
    r"|<h[1-6]>[^<]{0,120}</h[1-6]>"
    r"|^#{1,6} .*$|^```[a-z]*$|</?(?:!DOCTYPE|html|head|meta|body|dl|dt|dd|h[1-6]"
    r"|title|p|strong|article|code|pre|ul|li|table|tr|td|th|span|div)[^>]*>",
    re.MULTILINE,
)
def _STRUCTURAL_ONLY(value: str) -> bool:  # noqa: N802 - used as a predicate
    if all(character in '{}[]\\",/:;.-_' for character in value):
        return True
    return bool(re.fullmatch(r"(?:%[0-9a-fA-F]{2})+", value))


_JSON_LITERAL = re.compile(r"\b(?:true|false|null)\b")
_JSON_KEY_TOKEN = re.compile(r'"[^"\n]{1,128}"\s*:')
#: the same tokens once the HTML renderer escaped the quotes
_HTML_KEY_TOKEN = re.compile(r"&quot;[^&\n]{1,128}&quot;\s*:")
_STRUCTURAL_TOKEN = re.compile(
    r"^(?:(?:art|trf|op|run|find|doc|rep|fzx|fzr|obs|req|inv|ret|sgn|apply"
    r"|cap|surf|node|edge|draft|ev|evt|jrn|exp|res|tl|atl|web|sess|auth)"
    r"_[0-9a-f]{6,}|[0-9a-f]{64})$",
    re.IGNORECASE,
)
#: harness-generated evidence derivative filenames (art_/trf_ hex ids)
_DERIVATIVE_FILENAME = re.compile(r"^(?:art|trf)_[0-9a-f]{12,64}\.txt$")


def _is_report_operator(actor: str) -> bool:
    return is_operator_actor(actor)


class ReportExportService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        playbooks: PlaybookService,
        reports: ReportRepository,
        vault: VaultService | None = None,
        telemetry: TelemetryRepository | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.playbooks = playbooks
        self.reports = reports
        self.vault = vault
        self.database = operations.repository.database
        self.telemetry = telemetry or TelemetryRepository(self.database)

    def composer(self) -> ReportComposer:
        return ReportComposer(
            self.operations, self.kernel, self.playbooks, vault=self.vault
        )

    def status(
        self, document: ReportDocument, sections: dict[str, Any]
    ) -> dict[str, Any]:
        current = self.composer().compose(
            document.operation_id,
            title=document.title,
            created_by=document.created_by,
            sections=sections,
        )
        same = (
            current.evidence_fingerprint == document.evidence_fingerprint
            and current.scope_fingerprint == document.scope_fingerprint
            and current.redaction_fingerprint == document.redaction_fingerprint
        )
        signatures = [
            item
            for item in self.reports.signoffs(document.operation_id, document.id)
            if _is_report_operator(item.actor)
            and item.document_sha256 == document.sha256
            and item.evidence_fingerprint == document.evidence_fingerprint
            and item.scope_fingerprint == document.scope_fingerprint
            and item.redaction_fingerprint == document.redaction_fingerprint
        ]
        return {
            "document_id": document.id,
            "document_sha256": document.sha256,
            "status": (
                ReportDocumentStatus.CURRENT.value
                if same
                else ReportDocumentStatus.STALE.value
            ),
            "signed": bool(signatures),
            "evidence_fingerprint": document.evidence_fingerprint,
            "current_evidence_fingerprint": current.evidence_fingerprint,
            "scope_fingerprint": document.scope_fingerprint,
            "current_scope_fingerprint": current.scope_fingerprint,
            "redaction_fingerprint": document.redaction_fingerprint,
            "current_redaction_fingerprint": current.redaction_fingerprint,
            "signoff_ids": [item.id for item in signatures],
            #: actor of the matched signature, not of whoever runs the export
            "signoff_actor": signatures[0].actor if signatures else None,
        }

    def signoff(
        self,
        document: ReportDocument,
        sections: dict[str, Any],
        *,
        actor: str,
    ) -> ReportSignoff:
        if not _is_report_operator(actor):
            raise ReportStateError("report sign-off requires an independent operator actor")
        self._check_scope(document)
        status = self.status(document, sections)
        if status["status"] != ReportDocumentStatus.CURRENT.value:
            raise ReportStateError("stale report evidence requires regeneration before sign-off")
        signoff = ReportSignoff(
            operation_id=document.operation_id,
            document_id=document.id,
            document_sha256=document.sha256,
            evidence_fingerprint=document.evidence_fingerprint,
            scope_fingerprint=document.scope_fingerprint,
            redaction_fingerprint=document.redaction_fingerprint,
            actor=actor,
        )
        for existing in self.reports.signoffs(document.operation_id, document.id):
            if (
                existing.actor == actor
                and existing.document_sha256 == signoff.document_sha256
                and existing.evidence_fingerprint == signoff.evidence_fingerprint
                and existing.scope_fingerprint == signoff.scope_fingerprint
                and existing.redaction_fingerprint == signoff.redaction_fingerprint
            ):
                return existing
        self.reports.add_signoff(
            signoff,
            OperationEvent(
                operation_id=document.operation_id,
                event_type="report.signed_off",
                payload={
                    "document_id": document.id,
                    "signoff_id": signoff.id,
                    "document_sha256": document.sha256,
                    "evidence_fingerprint": document.evidence_fingerprint,
                    "scope_fingerprint": document.scope_fingerprint,
                    "redaction_fingerprint": document.redaction_fingerprint,
                    "actor": actor,
                },
            ),
        )
        return signoff

    def assert_exportable(
        self, document: ReportDocument, sections: dict[str, Any]
    ) -> dict[str, Any]:
        self._check_scope(document)
        self._check_document_urls(document)
        status = self.status(document, sections)
        if status["status"] != ReportDocumentStatus.CURRENT.value:
            raise ReportStateError("stale report evidence requires regeneration before export")
        if not status["signed"]:
            raise ReportStateError("report export requires exact-document operator sign-off")
        return status

    def export(
        self,
        *,
        document: ReportDocument,
        report_id: str,
        format: ReportFormat,
        rendition_path: Path,
        rendition_sha256: str,
        finding_ids: tuple[str, ...],
        sections: dict[str, Any] | Callable[[], dict[str, Any]],
        dest_dir: Path,
        actor: str,
        event_type: str,
        rendition_name: str = "report",
    ) -> ReportManifest:
        if not _is_report_operator(actor):
            raise ReportStateError("report export requires an independent operator actor")
        dest = Path(dest_dir)
        if dest.is_symlink() and dest.exists() and not dest.is_dir():
            raise ReportStateError("export destination symlink must point at a directory")
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            raise ReportStateError("export destination must be absent or an empty directory")
        # A symlinked destination keeps its link: the package is published
        # into the resolved directory. An existing empty directory is removed
        # only immediately before the atomic swap, so a late failure restores
        # it.
        if dest.is_symlink():
            # A dangling link still names where the package belongs.
            dest = Path(os.path.realpath(dest))
        placeholder = dest.exists()
        staging = dest.with_name(f".{dest.name}.tmp-{uuid4().hex[:12]}")
        published = False
        try:
            with self.database.transaction():
                fresh_sections = sections() if callable(sections) else sections
                status = self.assert_exportable(document, fresh_sections)
                rendition = rendition_path.read_bytes()
                if hashlib.sha256(rendition).hexdigest() != rendition_sha256:
                    raise ReportStateError("report rendition hash does not match its record")
                redactor = self.composer()._build_redactor(document.operation_id)
                staging.mkdir(parents=True, exist_ok=False)
                files: list[ManifestFile] = []
                canonical = document.model_dump_json(indent=2).encode("utf-8")
                self._write(staging, "document.json", canonical)
                files.append(self._entry(staging / "document.json", "document.json"))
                suffix = {
                    ReportFormat.MARKDOWN: "md",
                    ReportFormat.JSON: "json",
                    ReportFormat.HTML: "html",
                    ReportFormat.PDF: "pdf",
                }[format]
                rendition_base = f"{rendition_name}.{suffix}"
                self._write(staging, rendition_base, rendition)
                files.append(self._entry(staging / rendition_base, rendition_base))
                if format is ReportFormat.PDF:
                    expected_source = ReportRenderer.render_html(document).encode("utf-8")
                    source = rendition_path.with_suffix(".source.html").read_bytes()
                    if source != expected_source:
                        raise ReportStateError(
                            "PDF HTML source does not match the signed document"
                        )
                    source_name = f"{rendition_name}.source.html"
                    self._write(staging, source_name, expected_source)
                    files.append(self._entry(staging / source_name, source_name))
                exclusions: list[ManifestExclusion] = []
                self._export_artifacts(
                    staging, document, redactor, files, exclusions
                )
                self._export_traffic(staging, document, redactor, files)
                manifest = ReportManifest(
                    report_id=report_id,
                    operation_id=document.operation_id,
                    files=tuple(files),
                    finding_ids=finding_ids,
                    document_id=document.id,
                    document_sha256=document.sha256,
                    signoff_id=status["signoff_ids"][0] if status["signoff_ids"] else None,
                    signoff_actor=status["signoff_actor"],
                    evidence_fingerprint=document.evidence_fingerprint,
                    exclusions=tuple(exclusions),
                    created_at=document.created_at,
                )
                manifest_bytes = manifest.model_dump_json(indent=2).encode("utf-8")
                self._write(staging, "manifest.json", manifest_bytes)
                record = ReportExportRecord(
                    operation_id=document.operation_id,
                    document_id=document.id,
                    manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                    actor=actor,
                )
                self.reports.add_export(
                    record,
                    OperationEvent(
                        operation_id=document.operation_id,
                        event_type=event_type,
                        payload={
                            "report_id": report_id,
                            "document_id": document.id,
                            "export_id": record.id,
                            "manifest_sha256": record.manifest_sha256,
                            "files": len(files),
                        },
                    ),
                )
                self._assert_no_raw_aliases(staging, document)
                if dest.exists():
                    dest.rmdir()
                os.replace(staging, dest)
                published = True
                return manifest
        except BaseException as exc:
            if published:
                if dest.is_symlink() or dest.is_file():
                    dest.unlink()
                elif dest.exists():
                    shutil.rmtree(dest)
            elif placeholder and not dest.exists():
                # Restore the empty placeholder the operator had before.
                dest.mkdir()
            if isinstance(exc, ValueError) and not isinstance(exc, ReportError):
                raise ReportStateError(str(exc)) from None
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def _evidence_ids(self, document: ReportDocument) -> set[str]:
        ids: set[str] = set()
        pending = [document.model_dump(mode="json")]
        visited = 0
        while pending:
            value = pending.pop()
            visited += 1
            if visited > 20_000:
                raise ReportStateError("evidence selection exceeds the structural limit")
            if isinstance(value, list):
                pending.extend(value)
                continue
            if not isinstance(value, dict):
                continue
            if value.get("kind") == EvidenceKind.ARTIFACT.value and value.get("id"):
                EvidenceRef.model_validate(value)
                ids.add(str(value["id"]))
            for key, item in value.items():
                if key == "artifact_ids" and isinstance(item, list):
                    ids.update(str(artifact_id) for artifact_id in item)
                elif key == "evidence_ids" and isinstance(item, list):
                    ids.update(str(artifact_id) for artifact_id in item)
                elif key.endswith("_artifact_id") and isinstance(item, str):
                    ids.add(item)
                elif key == "evidence" and isinstance(item, list):
                    for artifact in item:
                        if isinstance(artifact, dict) and artifact.get("id"):
                            ids.add(str(artifact["id"]))
                pending.append(item)
        if len(ids) > _MAX_EVIDENCE_FILES:
            raise ReportStateError("evidence export exceeds the artifact limit")
        return ids

    def _export_artifacts(
        self,
        staging: Path,
        document: ReportDocument,
        redactor: Any,
        files: list[ManifestFile],
        exclusions: list[ManifestExclusion],
    ) -> None:
        aliases = self.telemetry.aliases(document.operation_id)
        source_ids = {item.source_artifact_id for item in aliases}
        source_hashes = {item.source_sha256 for item in aliases}
        for artifact_id in sorted(self._evidence_ids(document)):
            if artifact_id in source_ids:
                continue
            artifact_record = self.kernel.kernel.get_artifact(artifact_id)
            if (
                artifact_record is None
                or artifact_record.operation_id != document.operation_id
            ):
                raise ReportStateError("evidence artifact is missing or foreign")
            if artifact_id in source_ids:
                continue
            if (
                artifact_record.size_bytes > 1_048_576
                or artifact_record.kind.value in {"screenshot", "other"}
            ):
                exclusions.append(
                    ManifestExclusion(
                        source_id=artifact_record.id,
                        source_digest=self._external_digest(
                            document.operation_id, artifact_record.sha256
                        ),
                        reason="binary-or-oversized-not-safely-redactable",
                    )
                )
                continue
            artifact, data = self.kernel.read_artifact(
                document.operation_id, artifact_id, max_bytes=1_048_576
            )
            # Re-read aliases in the same transaction immediately before copying.
            aliases = self.telemetry.aliases(document.operation_id)
            source_ids = {item.source_artifact_id for item in aliases}
            source_hashes = {item.source_sha256 for item in aliases}
            if artifact_id in source_ids or artifact.sha256 in source_hashes:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = ""
            if not text or not self._safe_text(artifact.kind.value, data, text):
                exclusions.append(
                    ManifestExclusion(
                        source_id=artifact.id,
                        source_digest=self._external_digest(
                            document.operation_id, artifact.sha256
                        ),
                        reason="binary-not-safely-redactable",
                    )
                )
                continue
            derivative = self._redact_text(text, redactor)
            derivative = self._project_alias_digests(document, derivative, source_hashes)
            self._check_urls(document, derivative)
            relative = f"artifacts/{artifact.id}.txt"
            self._write(staging, relative, derivative.encode("utf-8"))
            files.append(
                self._entry(
                    staging / relative,
                    relative,
                    source_digest=self._external_digest(
                        document.operation_id, artifact.sha256
                    ),
                    derivation="redacted-text-v1",
                )
            )

    def _traffic_ids(self, document: ReportDocument) -> set[str]:
        ids: set[str] = set()
        pending = [document.model_dump(mode="json")]
        visited = 0
        while pending:
            value = pending.pop()
            visited += 1
            if visited > 20_000:
                raise ReportStateError("traffic selection exceeds the structural limit")
            if isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, dict):
                if (
                    value.get("kind") in {
                        EvidenceKind.TRAFFIC.value,
                        EvidenceKind.CONTROL.value,
                    }
                    and value.get("id")
                ):
                    EvidenceRef.model_validate(value)
                    ids.add(str(value["id"]))
                for key, item in value.items():
                    if key == "traffic_ids" and isinstance(item, list):
                        ids.update(str(traffic_id) for traffic_id in item)
                    elif key == "traffic_id" and isinstance(item, str):
                        ids.add(item)
                    pending.append(item)
        return ids

    @staticmethod
    def _secret_texts(
        value: Any, *, typed_schema: bool = False, path_is_typed: bool = False
    ) -> list[tuple[str, bool]]:
        """(text, exempt) pairs for the final gate.

        Every dict *key* is exempt: key positions are redacted by
        ``SecretRedactor.redact_key``, which deliberately keeps short
        incidental substrings, so the gate must honor the same rule. Value
        positions are exempt only where redaction is exact-match only.
        """
        if isinstance(value, dict):
            found: list[tuple[str, bool]] = []
            for key, item in value.items():
                name = str(key)
                found.append((name, True))
                if (
                    path_is_typed
                    and isinstance(item, str)
                    and (
                        name in _CONSTRAINED_VALUE_KEYS | _STRUCTURAL_PROVENANCE_KEYS
                        or _STRUCTURAL_TOKEN.match(item)
                    )
                ):
                    # Exact-match redaction: a substring hit is not a leak.
                    found.append((item, True))
                    continue
                found.extend(
                    ReportExportService._secret_texts(
                        item,
                        typed_schema=typed_schema and name not in _FREEFORM_FIELDS,
                        path_is_typed=path_is_typed and name not in _FREEFORM_FIELDS,
                    )
                )
            return found
        if isinstance(value, list):
            return [
                text
                for item in value
                for text in ReportExportService._secret_texts(
                    item, typed_schema=typed_schema, path_is_typed=path_is_typed
                )
            ]
        if isinstance(value, str):
            # Generated ids/digests stay structural wherever they sit, even
            # inside freeform values.
            return [(value, bool(path_is_typed and _STRUCTURAL_TOKEN.match(value)))]
        return []

    def _assert_no_raw_aliases(self, staging: Path, document: ReportDocument) -> None:
        aliases = self.telemetry.aliases(document.operation_id)
        redactor = self.composer()._build_redactor(document.operation_id)
        raw_hashes = {item.source_sha256 for item in aliases}
        # A rendition is document content plus a fixed label vocabulary. Every
        # document value is therefore exempt: it was already gated in
        # document.json, and a secret lurking in a value was replaced there. A
        # hit that survives here is renderer-created escaping of a value
        # (`a<b` → `a&lt;b`) or an unredacted leak.
        exempt_values = self._document_values(document) | _RENDERER_LABELS
        for path in staging.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            lowered = data.lower()
            try:
                normalized = self._normalize_json_escapes(
                    data.decode("utf-8"), spans=32_768
                ).lower()
            except UnicodeDecodeError:
                normalized = lowered.decode("utf-8", errors="ignore")
            for raw in raw_hashes:
                if raw.encode() in lowered or raw.encode() in normalized.encode():
                    raise ReportStateError(
                        "raw telemetry source digest survived the export projection"
                    )
            try:
                decoded = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            # Keep every decoding representation, including the original: an
            # encoded secret must not disappear between transforms. Percent
            # and HTML decoding share one bounded worklist: either layer can
            # reveal escapes belonging to the other.
            representations = [decoded]
            worklist = [decoded]
            rounds = 0
            while worklist:
                current = worklist.pop()
                for transform in (unquote_plus, html.unescape):
                    produced = transform(current)
                    if produced == current:
                        continue
                    rounds += 1
                    if rounds > 16:
                        raise ReportStateError(
                            "encoded evidence exceeds the decoding limit"
                        )
                    representations.append(produced)
                    worklist.append(produced)
            typed_schema = (
                path.name in {"document.json", "manifest.json"}
                or path.parent.name == "traffic"
                or path.suffix == ".json"
            )
            candidates: list[tuple[str, bool]] = []
            for representation in representations:
                try:
                    structured = json.loads(representation)
                except json.JSONDecodeError:
                    # Not structured JSON: the raw representation itself is
                    # the only scannable form.
                    candidates.append((representation, False))
                    continue
                candidates.extend(
                    self._secret_texts(
                        structured, typed_schema=typed_schema, path_is_typed=typed_schema
                    )
                )
                if not typed_schema:
                    # Freeform JSON evidence: also scan the serialized form so
                    # a secret spanning a key/value boundary is caught. Key
                    # tokens are blanked first — keys are structural everywhere
                    # (they are redacted conservatively by redact_key), so a
                    # short secret occurring only inside a key is not a leak.
                    candidates.append(
                        (
                            re.sub(
                                r'"[^"\\\\]{1,128}"\s*:', "\x01 ", representation
                            ),
                            False,
                        )
                    )
                else:
                    # Typed document: scan the raw JSON with position-aware
                    # exemptions. Only a match lying WHOLLY inside a real
                    # schema key token is ignored; matches crossing the key's
                    # closing quote or colon are always checked.
                    self._assert_typed_json_clean(
                        representation, redactor, schema_keys=self._schema_key_spans(
                            representation
                        ),
                    )
            for candidate, exempt in candidates:
                if exempt:
                    continue
                if (
                    path.name in {"document.json", "manifest.json"}
                    and is_schema_key(candidate)
                ):
                    continue
                normalized_candidate = normalize_plain_escapes(candidate)
                # The marker text itself is not content: a vault value that is a
                # substring of it ('a', 'red', 'redacted') would otherwise match
                # inside every placeholder redaction just inserted. Blank each
                # marker with a same-length neutral run so a real leak elsewhere
                # still trips, and keep the fully-stripped form as a fallback.
                neutralized = re.sub(
                    re.escape(SecretRedactor.PLACEHOLDER),
                    lambda match: "\x01" * len(match.group(0)),
                    normalized_candidate,
                )
                forms = [neutralized]
                stripped = re.sub(
                    r"\*{2,}REDACTED\*{2,}",
                    "",
                    normalized_candidate.replace(SecretRedactor.PLACEHOLDER, ""),
                ).replace("[redacted]", "")
                if stripped != neutralized:
                    forms.append(stripped)
                for form in forms:
                    if typed_schema:
                        if redactor.contains_registered_secret(
                            form, ignore_case=True
                        ):
                            raise ReportStateError(
                                "registered secret survived the export redaction gate"
                            )
                    else:
                        # Freeform evidence: every registered value counts,
                        # including length-one and punctuation-only secrets.
                        # Exemptions are spans (values, renderer labels and
                        # serialization syntax), never sequential
                        # substitutions: a value that is a prefix of a longer
                        # one must not leave residue behind.
                        rendition = path.suffix in {".md", ".html", ".pdf"}
                        self._assert_prose_clean(
                            form,
                            redactor,
                            exempt_values | _RENDERER_LABELS,
                            rendition=rendition,
                        )
                    # Built-in credential patterns (AWS/GitHub/Bearer/...) apply
                    # to every candidate, typed or freeform: the placeholder
                    # cannot match them, so no extra guard is needed.
                    if any(
                        pattern.search(form)
                        for pattern in SecretRedactor._HIGH_CONFIDENCE_PATTERNS
                    ):
                        raise ReportStateError(
                            "credential pattern survived the export redaction gate"
                        )
    @staticmethod
    def _contains_any_secret(
        text: str, redactor: Any, *, min_length: int = 1
    ) -> bool:
        """Strict freeform scan: registered values, NFC + casefold."""
        import unicodedata

        haystacks = {text.casefold(), unicodedata.normalize("NFC", text).casefold()}
        for value in redactor._values:
            if len(value) < min_length:
                continue
            # Serialization-syntax-only forms are matched structurally, never
            # as raw substrings of JSON or Markdown.
            if all(char in '{}[]\\",/:;.-_' for char in value):
                continue
            if re.fullmatch(r"(?:%[0-9a-fA-F]{2})+", value):
                continue
            needles = {
                value.casefold(),
                unicodedata.normalize("NFC", value).casefold(),
            }
            if any(needle in haystack for needle in needles for haystack in haystacks):
                return True
        lowered = text.casefold()
        return any(digest in lowered for digest in redactor._sha256_digests)

    @staticmethod
    def _schema_key_spans(text: str) -> list[tuple[int, int]]:
        """Character spans exempt from the typed-JSON substring scan.

        Two positions are covered: real typed schema key tokens, and values of
        constrained harness-generated fields (enums, IDs, digests, typed
        flags) which redaction replaces only on an exact full match. A secret
        lying wholly inside one of these spans is already handled by exact
        redaction, so a substring hit there is not a leak.
        """
        spans: list[tuple[int, int]] = []
        for match in re.finditer(
            r'"([^"\\\\]{1,128})"\s*:\s*"([^"\\\\]{0,256})"', text
        ):
            name = match.group(1)
            if name in _CONSTRAINED_VALUE_KEYS or name in _STRUCTURAL_PROVENANCE_KEYS:
                # Exact-match-only positions: key and value both exempt.
                spans.append((match.start(1), match.end(1)))
                spans.append((match.start(2), match.end(2)))
            elif is_schema_key(name) or name in _SCHEMA_EXTRA_KEYS:
                # Structured key names are serialization, values are prose.
                spans.append((match.start(1), match.end(1)))
        # Unquoted constrained literals (booleans, null, numbers) are typed
        # values too: they pass through redaction untouched.
        for match in re.finditer(
            r'"[^"\\]{1,128}"\s*:\s*(?:true|false|null)'
            r'|"(?:'
            + "|".join(
                sorted(
                    re.escape(key)
                    for key in _CONSTRAINED_VALUE_KEYS | _STRUCTURAL_PROVENANCE_KEYS
                )
            )
            + r')"\s*:\s*-?\d+(?:\.\d+)?',
            text,
        ):
            literal = match.group(0).rsplit(":", 1)[-1].strip()
            start = match.end() - len(literal)
            spans.append((start, match.end()))
        # Any JSON key token is structural, not content.
        for match in re.finditer(r'"([^"\\\\]{1,128})"\s*:', text):
            spans.append((match.start(1), match.end(1)))
        for match in re.finditer(r'"([^"\\\\]{0,256})"', text):
            if _STRUCTURAL_TOKEN.match(match.group(1)):
                spans.append((match.start(), match.end()))
        return spans

    @staticmethod
    def _assert_typed_json_clean(
        text: str, redactor: Any, *, schema_keys: list[tuple[int, int]]
    ) -> None:
        """Position-aware secret scan of raw typed JSON.

        A registered-secret match is exempt only when it lies wholly inside a
        real schema key token. Everything else — including secrets spanning a
        key/value boundary — blocks the export.
        """
        import unicodedata

        # The marker text is not content: blank it (same length) so a vault
        # value that is a substring of it does not match inside placeholders.
        text = re.sub(
            re.escape(SecretRedactor.PLACEHOLDER),
            lambda match: "\x01" * len(match.group(0)),
            text,
        )

        haystacks = {text, unicodedata.normalize("NFC", text)}
        for haystack in haystacks:
            folded = haystack.casefold()
            for value in redactor._values:
                # Single-character values are matched structurally (parsed
                # keys/values), not as substrings of raw JSON punctuation.
                if len(value) < 2:
                    continue
                needles = {value, unicodedata.normalize("NFC", value)}
                for needle in needles:
                    needle_folded = needle.casefold()
                    start = 0
                    while True:
                        index = folded.find(needle_folded, start)
                        if index < 0:
                            break
                        end = index + len(needle_folded)
                        start = index + 1
                        if any(
                            key_start <= index and end <= key_end
                            for key_start, key_end in schema_keys
                        ):
                            continue
                        raise ReportStateError(
                            "registered secret survived the export redaction gate"
                        )

    @staticmethod
    def _assert_prose_clean(
        text: str,
        redactor: Any,
        exempt_values: set[str],
        *,
        rendition: bool,
    ) -> None:
        """Fail-closed prose/rendition scan with span-based exemptions.

        Exempt regions: every occurrence of an exempt value, renderer label
        syntax, JSON literals and embedded JSON key tokens (renditions only).
        Markers are blanked first, so the marker text itself is not content.
        """
        import unicodedata

        text = re.sub(
            re.escape(SecretRedactor.PLACEHOLDER),
            lambda match: "\x01" * len(match.group(0)),
            text,
        )
        spans: list[tuple[int, int]] = []
        for value in exempt_values:
            if not value:
                continue
            for match in re.finditer(re.escape(value), text, flags=re.IGNORECASE):
                spans.append((match.start(), match.end()))
        syntax = [_JSON_LITERAL, _JSON_KEY_TOKEN, _HTML_KEY_TOKEN]
        if rendition:
            syntax.insert(0, _RENDERER_LABEL_SYNTAX)
        for pattern in syntax:
            for match in pattern.finditer(text):
                spans.append((match.start(), match.end()))
        # A one-letter secret is indistinguishable from renderer labels.
        minimum = 2 if rendition else 1
        for haystack in {text, unicodedata.normalize("NFC", text)}:
            folded = haystack.casefold()
            for value in redactor._values:
                if len(value) < minimum:
                    continue
                if _STRUCTURAL_ONLY(value):
                    # Serialization punctuation ('"', ':', '.') is matched
                    # structurally by redaction, never as raw text.
                    continue
                for needle in {value, unicodedata.normalize("NFC", value)}:
                    folded_needle = needle.casefold()
                    start = 0
                    while True:
                        index = folded.find(folded_needle, start)
                        if index < 0:
                            break
                        end = index + len(folded_needle)
                        start = index + 1
                        if any(
                            span_start <= index and end <= span_end
                            for span_start, span_end in spans
                        ):
                            continue
                        raise ReportStateError(
                            "registered secret survived the export redaction gate"
                        )

    @staticmethod
    def _document_values(document: ReportDocument) -> set[str]:
        """Every string value in the document (plus its canonical digest)."""
        found: set[str] = {document.sha256}
        pending: list[Any] = [document.model_dump(mode="json")]
        while pending:
            value = pending.pop()
            if isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, str) and value:
                found.add(value)
        return found

    def _project_alias_digests(
        self, document: ReportDocument, text: str, source_hashes: set[str]
    ) -> str:
        for raw in sorted(source_hashes):
            text = re.sub(
                re.escape(raw),
                self._external_digest(document.operation_id, raw),
                text,
                flags=re.IGNORECASE,
            )
        return text

    @staticmethod
    def _redact_text(text: str, redactor: Any) -> str:
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            decoded = text
            is_json = False
        else:
            is_json = isinstance(decoded, dict | list | str)
        try:
            value = redact_json_value(decoded, redactor, exact_keys=True)
        except ValueError as exc:
            raise ReportStateError(str(exc)) from None
        if is_json and not isinstance(value, str):
            return json.dumps(value, ensure_ascii=False, indent=2)
        if not is_json and not isinstance(decoded, str):
            # Top-level scalar: keep JSON spelling (`null`, not `None`).
            return json.dumps(value)
        return str(value)

    def _export_traffic(
        self,
        staging: Path,
        document: ReportDocument,
        redactor: Any,
        files: list[ManifestFile],
    ) -> None:
        traffic_ids = self._traffic_ids(document)
        if len(traffic_ids) > _MAX_EVIDENCE_FILES:
            raise ReportStateError("evidence export exceeds the traffic limit")
        repository = self.composer().traffic
        for traffic_id in sorted(traffic_ids):
            pair = repository.get(traffic_id)
            if pair is None or pair.operation_id != document.operation_id:
                raise ReportStateError("report traffic evidence is missing or foreign")
            decision = self.operations.check_scope(document.operation_id, pair.url)
            if not decision.allowed:
                raise ReportScopeViolationError("report traffic is out of current scope")
            raw_payload = pair.model_dump(mode="json")
            raw_payload.pop("sha256", None)
            payload = redact_json_value(raw_payload, redactor, schema_keys=True)
            payload["sha256"] = self._external_digest(
                document.operation_id, pair.sha256
            )
            rendered = json.dumps(payload, ensure_ascii=False, indent=2)
            aliases = self.telemetry.aliases(document.operation_id)
            rendered = self._project_alias_digests(
                document,
                rendered,
                {item.source_sha256 for item in aliases},
            )
            self._check_urls(
                document,
                json.dumps(
                    self._mask_non_target_fields(payload, document.operation_id),
                    ensure_ascii=False,
                    default=str,
                ),
            )
            relative = f"traffic/{pair.id}.json"
            self._write(
                staging,
                relative,
                rendered.encode("utf-8"),
            )
            files.append(
                self._entry(
                    staging / relative,
                    relative,
                    source_digest=self._external_digest(
                        document.operation_id, pair.sha256
                    ),
                    derivation="redacted-traffic-v1",
                )
            )

    @staticmethod
    def _safe_text(kind: str, data: bytes, text: str) -> bool:
        if kind in {"screenshot", "other"} or data.startswith(
            (b"%PDF-", b"\x89PNG", b"GIF8", b"PK\x03\x04")
        ):
            return False
        return all(
            character in "\t\n\r" or unicodedata.category(character) != "Cc"
            for character in text
        )

    def _external_digest(self, operation_id: str, value: str) -> str:
        if self.vault is not None:
            return self.vault.projection_fingerprint(
                operation_id, "external-evidence-digest-v1", value
            )
        key = load_master_key(self.database.path.parent / "vault.key")
        return keyed_projection_fingerprint(
            key, operation_id, "external-evidence-digest-v1", value
        )

    def _check_scope(self, document: ReportDocument) -> None:
        targets: set[str] = set()
        for chain in document.chains:
            for asset in chain.assets:
                if asset.kind not in {"host", "service", "endpoint", "fingerprint"}:
                    continue
                targets.add(
                    scope_target_for_asset(AssetKind.SERVICE, asset.value)
                    if asset.kind == AssetKind.SERVICE.value
                    else asset.value
                )
        for asset in document.sections.get("assets") or []:
            if not asset.get("value"):
                continue
            try:
                kind = AssetKind(str(asset.get("kind")))
            except ValueError:
                raise ReportScopeViolationError("report asset kind is unsupported") from None
            targets.add(scope_target_for_asset(kind, str(asset["value"])))
        for achievement in document.capability_chain.get("achievements") or []:
            context = achievement.get("context") or {}
            if context.get("asset"):
                targets.add(str(context["asset"]))
        for target in sorted(targets):
            if _fully_redacted(target):
                continue
            if _partially_redacted(target):
                raise ReportStateError(
                    "partially redacted asset cannot be scope-verified"
                )
            if not self.operations.check_scope(document.operation_id, target).allowed:
                raise ReportScopeViolationError(
                    f"report references out-of-scope target: {target}"
                )

    def _check_document_urls(self, document: ReportDocument) -> None:
        payload = document.model_dump(mode="json")
        payload = self._mask_non_target_fields(payload, document.operation_id)
        payload = self._mask_evidence_paths(payload)
        sections = payload.get("sections") or {}
        operation = sections.get("operation") or {}
        scope = operation.get("scope") or {}
        for key in ("includes", "excludes"):
            scope.pop(key, None)
        roe = sections.get("roe") or {}
        roe.pop("constraints", None)
        self._check_urls(
            document,
            json.dumps(payload, ensure_ascii=False, default=str),
        )

    @staticmethod
    def _mask_evidence_paths(value: Any) -> Any:
        """Controlled evidence store paths are local, never remote targets."""
        if isinstance(value, list):
            return [ReportExportService._mask_evidence_paths(item) for item in value]
        if isinstance(value, dict):
            return {
                key: (
                    ""
                    if key == "path" and isinstance(item, str)
                    else ReportExportService._mask_evidence_paths(item)
                )
                for key, item in value.items()
            }
        return value

    def _known_actor(self, value: str, operation_id: str | None) -> bool:
        if value in {"telemetry.offline", "web-session-adapter"}:
            return True
        if operation_id is None or not value.startswith("tool"):
            return False
        runs = self.composer().runs.list_runs(operation_id)
        # A redacted secret can consume the namespace separator too
        # (`tool***REDACTED***loc***REDACTED***l.echo`), so compare the id part
        # after the optional separator, prefix/suffix around any marker.
        tool_ref = value[4:].lstrip(":./- ")
        if SecretRedactor.PLACEHOLDER in tool_ref:
            prefix, _, suffix = tool_ref.partition(SecretRedactor.PLACEHOLDER)
            return any(
                run.tool_id.startswith(prefix)
                and run.tool_id.endswith(suffix)
                and len(run.tool_id) >= len(prefix) + len(suffix)
                for run in runs
            )
        return any(run.tool_id == tool_ref for run in runs)

    def _mask_non_target_fields(
        self, value: Any, operation_id: str | None = None, freeform: bool = False
    ) -> Any:
        if isinstance(value, list):
            return [
                self._mask_non_target_fields(item, operation_id, freeform) for item in value
            ]
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                nested_freeform = freeform or key in _FREEFORM_FIELDS
                if key == "created_by" and isinstance(item, str) and self._known_actor(
                    item, operation_id
                ):
                    continue
                if key in _NON_TARGET_FIELDS and not freeform:
                    continue
                result[key] = self._mask_non_target_fields(
                    item, operation_id, nested_freeform
                )
            return result
        return value

    @staticmethod
    def _network_command_hosts(text: str) -> list[str]:
        hosts: list[str] = []

        def host_of(destination: str) -> str:
            if re.fullmatch(r"%(?:[hp]|\([^)]{1,32}\)|[A-Za-z]+)", destination):
                # ssh ProxyCommand placeholders (%h, %p) are not hosts.
                return ""
            # Windows drive paths are local, not remote operands. shlex drops
            # the backslash, so match 'C:evidence.txt' as well as 'C:\\x'.
            if re.match(r"^[a-zA-Z]:[\\\\/]", destination):
                return ""
            if re.match(r"^[a-zA-Z]:$", destination):
                return ""
            if re.match(r"^[a-zA-Z]:[^@]*$", destination) and "://" not in destination:
                return ""
            # UNC and POSIX paths are local operands, not host:path pairs.
            if destination.startswith(("/", "\\\\")):
                return ""
            host = destination.rsplit("@", 1)[-1]
            raw = "scheme" + host if host.startswith("://") else host
            if "://" in raw:
                host = urlsplit(raw).hostname or ""
            elif "/" in host:
                host = host.split("/", 1)[0]
            if host.startswith("[") and "]" in host:
                host = host[1:].split("]", 1)[0]
            elif host.count(":") == 1:
                host = host.rsplit(":", 1)[0]
            if not host or not any(character.isalpha() for character in host):
                return ""
            return host

        def is_host_shaped(value: str) -> bool:
            return "." in value or ":" in value

        # Split into shell command segments first: one command's argument tail
        # must never swallow a following command after ; | && || & or newline.
        # Redirects (`>`, `>>`) end a command's operand list just like a
        # separator: the operand after them is a local file.
        segments = re.split(r"[\r\n]|&&|\|\||[;|`<>]", text)
        segments = [part for segment in segments for part in segment.split("&")]
        expanded: list[str] = []
        for segment in segments:
            # Command substitution: the inner command is a segment of its own.
            parts = re.split(r"\$\(|\)", segment)
            expanded.extend(part for part in parts if part)
        for segment in expanded:
            # Nested shell invocation: sh -c '...' carries its own command
            # string, inspected recursively with the same segmentation.
            nested_shell = re.search(
                r"\b(?:sh|bash|zsh|ksh|dash|ash)\s+(?:-[a-zA-Z]+\s+)*"
                r"(?:-[a-zA-Z]*c[a-zA-Z]*\s+)(['\"])(.*?)\1",
                segment,
                re.DOTALL,
            )
            if nested_shell:
                hosts.extend(
                    ReportExportService._network_command_hosts(nested_shell.group(2))
                )
            for match in _NETWORK_COMMAND.finditer(segment):
                command = match.group(1).casefold()
                value_options = _COMMAND_VALUE_OPTIONS.get(command, frozenset())
                tail = match.group(2)
                try:
                    tokens = shlex.split(tail)
                except ValueError:
                    # Unbalanced quote after quote-insensitive segmentation:
                    # fall back to a tokenizer that keeps quoted runs whole.
                    tokens = [
                        token.strip("'\"")
                        for token in re.findall(r"'[^']*'|\"[^\"]*\"|\S+", tail)
                    ]
                if not tokens:
                    continue
                values: list[str] = []
                consumed: str | None = None
                for token in tokens:
                    if consumed is not None:
                        if consumed in ("-J", "--proxy"):
                            host = host_of(token)
                            if host:
                                hosts.append(host)
                        elif consumed == "-o" and token.casefold().startswith("proxyjump="):
                            host = host_of(token.split("=", 1)[1])
                            if host:
                                hosts.append(host)
                        elif consumed == "-o" and token.casefold().startswith("proxycommand="):
                            nested = token.split("=", 1)[1].strip("\"'")
                            hosts.extend(ReportExportService._network_command_hosts(nested))
                        consumed = None
                        continue
                    lowered = token.casefold()
                    if token in value_options:
                        consumed = token
                        continue
                    if lowered.startswith("-oproxyjump="):
                        host = host_of(token.split("=", 1)[1])
                        if host:
                            hosts.append(host)
                        continue
                    if lowered.startswith("-oproxycommand="):
                        nested = token.split("=", 1)[1].strip("\"'")
                        hosts.extend(ReportExportService._network_command_hosts(nested))
                        continue
                    if lowered.startswith("--proxy="):
                        host = host_of(token.split("=", 1)[1])
                        if host:
                            hosts.append(host)
                        continue
                    if token.startswith("-J") and len(token) > 2:
                        host = host_of(token[2:])
                        if host:
                            hosts.append(host)
                        continue
                    if token.startswith("-"):
                        continue
                    values.append(token)
                if not values:
                    continue
                destination_word = values[0].casefold()
                # Prose exemption: only an unambiguous sentence with a
                # host-shaped token after the prose word ("SSH to
                # api.example.com") or a clear verb/noun sentence ("Nmap is a
                # network scanner", "SSH provides secure remote access").
                # A two-token invocation ("ssh to id") is never exempt.
                if destination_word in _PROSE_DESTINATION_WORDS:
                    if command in _MULTI_TARGET_COMMANDS | {"scp", "sftp", "rsync"}:
                        # Multi-operand commands: a sentence is prose only
                        # when NO operand looks like a destination. "nmap
                        # provides dc02 id" has a real single-label target.
                        if (
                            len(values) >= 3
                            and destination_word in _PROSE_SENTENCE_WORDS
                            and not any(
                                any(char.isdigit() for char in value)
                                or "." in value
                                or ":" in value
                                or value.startswith(("/", "~"))
                                for value in values[1:]
                            )
                        ):
                            continue
                    elif any(is_host_shaped(value) for value in values[1:]):
                        continue
                    elif len(values) >= 3 and destination_word in _PROSE_SENTENCE_WORDS:
                        continue
                if command in _MULTI_TARGET_COMMANDS:
                    # nmap/ping/nc accept several destinations: every positional
                    # host-shaped target must pass scope. A sentence with no
                    # host-shaped operand (`nmap scan found 3 hosts`) is prose.
                    targets = [
                        value
                        for value in values
                        if is_host_shaped(value)
                        or any(character.isdigit() for character in value)
                    ]
                    if not targets:
                        continue
                    for value in targets:
                        host = host_of(value)
                        if host:
                            hosts.append(host)
                    continue
                if command == "ssh":
                    # First positional is the destination; later positionals
                    # are remote command words, never a reason to skip the
                    # destination check. English guesses ("SSH user's guide")
                    # carry an apostrophe and no host-shaped operand.
                    host = host_of(values[0]) if is_host_shaped(values[0]) else ""
                    if (
                        not host
                        and not any(character.isdigit() for character in values[0])
                        and any("'" in value for value in values)
                        and not any(is_host_shaped(value) for value in values)
                    ):
                        continue
                    host = host or host_of(values[0])
                    if host:
                        hosts.append(host)
                    continue
                if command in {"scp", "sftp", "rsync"}:
                    # Any operand may be remote: user@host:path, host:path or
                    # a URL. Windows drive paths are local.
                    for value in values:
                        if re.match(r"^[a-zA-Z]:[\\\\/]", value):
                            continue
                        if "@" in value or "://" in value or (
                            ":" in value and not value.startswith("/")
                        ):
                            host = host_of(value)
                            if host:
                                hosts.append(host)
                    continue
                if command in {"smb", "winrm", "rdp"}:
                    host = host_of(values[0])
                    if host:
                        hosts.append(host)
                    continue
                # curl/wget accept multiple destination URLs: every positional
                # operand is a candidate destination.
                if command in {"curl", "wget"}:
                    for value in values:
                        host = host_of(value)
                        if host:
                            hosts.append(host)
                    continue
                shaped = [value for value in values if is_host_shaped(value)]
                alpha = [value for value in values if any(c.isalpha() for c in value)]
                if shaped:
                    destination = shaped[-1]
                elif len(values) <= 2 and alpha:
                    destination = alpha[-1]
                else:
                    continue
                host = host_of(destination)
                if host:
                    hosts.append(host)
        return hosts

    @staticmethod
    def _is_filename(text: str, match: re.Match[str]) -> bool:
        value = match.group(0).casefold()
        prefix = text[: match.start()]
        if prefix in {"\\", "/"} or prefix.endswith(("//", "/\\", "\\/")):
            return False
        if value in _KNOWN_FILENAMES or _DERIVATIVE_FILENAME.match(value):
            return True
        if match.start() > 0 and text[match.start() - 1] in "/\\":
            return True
        if _FILE_READ_PREFIX.search(prefix) is not None:
            return True
        # Command output operands, redirects and module/flag operands are file
        # targets: `-o out.json`, `> page.html`, `tee dump.json`, `-m x.server`.
        if _FILE_OPERAND.search(prefix) is not None:
            return True
        suffix = value.rsplit(".", 1)[-1]
        if suffix in _AMBIGUOUS_SUFFIXES and _FILE_COMMAND.search(prefix) is not None:
            return True
        return False

    def _check_urls(self, document: ReportDocument, text: str) -> None:
        pending: list[tuple[str, int]] = [(text, 0)]
        inspected = 0
        while pending:
            value, depth = pending.pop()
            inspected += 1
            if inspected > 2_000_000:
                raise ReportStateError("URL scope inspection exceeds the structural limit")
            normalized = self._normalize_json_escapes(value)
            normalized = _ISO_TIMESTAMP.sub("", normalized)
            try:
                structured = json.loads(normalized)
            except json.JSONDecodeError:
                pass
            else:
                normalized = json.dumps(structured, ensure_ascii=False)
            command_text = _ATTACK_ID.sub("", normalized)
            for match in _URL.finditer(normalized):
                target = match.group(1).rstrip("),.;")
                try:
                    origin = urlsplit(target)
                except ValueError:
                    raise ReportStateError(
                        "URL authority cannot be parsed in evidence"
                    ) from None
                hostname = origin.hostname
                candidate = hostname or target
                if _fully_redacted(candidate):
                    continue
                if _partially_redacted(candidate):
                    raise ReportStateError(
                        "partially redacted URL authority cannot be scope-verified"
                    )
                candidates = [target]
                if hostname and ":" in hostname:
                    host = f"[{hostname}]"
                    candidates += [f"{origin.scheme}://{host}"]
                    if origin.port:
                        candidates.append(f"{origin.scheme}://{host}:{origin.port}")
                elif hostname:
                    candidates += [f"{origin.scheme}://{hostname}"]
                    if origin.port:
                        candidates.append(f"{origin.scheme}://{hostname}:{origin.port}")
                # An explicit non-default port must pass on its own; the
                # default-port origin may only authorize a URL that omitted
                # the port entirely.
                if origin.port and origin.port != (
                    443 if origin.scheme.casefold() == "https" else 80
                ):
                    candidates = [target]
                if not any(
                    self.operations.check_scope(document.operation_id, item).allowed
                    for item in candidates
                ):
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope URL: {target}"
                    )
            masked = list(normalized)
            http_spans = list(_URL.finditer(normalized))
            for match in _AUTHORITY_URL.finditer(normalized):
                if (
                    urlsplit(match.group(1)).scheme in {"http", "https"}
                    and any(
                        match.start(1) >= http.start(1) and match.end(1) <= http.end(1)
                        for http in http_spans
                    )
                ):
                    continue
                target = match.group(1).rstrip("),.;")
                try:
                    authority_host = urlsplit(target).hostname
                except ValueError:
                    authority_host = None
                if authority_host and _fully_redacted(authority_host):
                    continue
                if authority_host and _partially_redacted(authority_host):
                    raise ReportStateError(
                        "partially redacted authority cannot be scope-verified"
                    )
                if authority_host and not self.operations.check_scope(
                    document.operation_id, authority_host
                ).allowed:
                    raise ReportScopeViolationError(
                        "evidence derivative references out-of-scope authority: "
                        f"{authority_host}"
                    )
            for match in _AUTHORITY_URL.finditer(normalized):
                authority = self._url_prefix_span(normalized, match.start(1))
                if authority is not None:
                    start, end = authority
                    masked[start:end] = " " * (end - start)
            remaining = _DRIVE_PATH.sub(" ", _ATTACK_ID.sub("", "".join(masked)))
            for match in _NETWORK_AUTHORITY.finditer(remaining):
                raw_host = match.group(1)
                if re.search(r"[a-z]:\\?$", remaining[:match.start(1)], re.IGNORECASE):
                    continue
                if any(character in raw_host for character in "{}()"):
                    continue
                if "@" in raw_host:
                    # userinfo (`//user@dc01/share`); a trailing escape-only
                    # userinfo (`\w+@`) leaves no host to verify.
                    raw_host = raw_host.rsplit("@", 1)[-1]
                    if not raw_host:
                        continue
                # Regex-class escapes ('\\d+', '\\w') and JSON control
                # escapes ('\\r', '\\n', '\\t', '\\u00e9') are not hosts.
                # A run of bare escape letters (CRLF: '\\r' then '\\n') is
                # an escape, while a following path separator makes it a UNC
                # host ('\\n\share' names the host "n").
                if re.fullmatch(
                    r"(?:[dwsbSDWBAZzGnrtfbu]|u[0-9a-fA-F]{4})\+?", raw_host
                ):
                    # One backslash before the letter is an escape (`\d+`,
                    # `\n`); two or more form a UNC path (`\\n\share`).
                    run = 0
                    probe = match.start(1) - 1
                    while probe >= 0 and remaining[probe] == "\\":
                        run += 1
                        probe -= 1
                    tail = remaining[match.end(1) :]
                    # `\\n\share` (also after escape collapsing) is a UNC
                    # host: the share segment after the separator is a word,
                    # not another escape letter.
                    is_unc = (
                        tail.startswith("\\")
                        and tail[1:2] not in {"", "n", "r", "t"}
                        and re.match(r"[A-Za-z0-9._$-]{3,}", tail[1:]) is not None
                    )
                    if run < 2 and not is_unc:
                        continue
                # A backslash pair after a word character is an escaped regex
                # or UNC continuation, not a fresh network authority.
                if (
                    match.start(1) >= 2
                    and remaining[match.start(1) - 2 : match.start(1)] in {"//", "\\\\"}
                    and remaining[match.start(1) - 3 : match.start(1) - 2].isalnum()
                ):
                    continue
                raw_host = raw_host.translate(_IDNA_DOTS)
                if _fully_redacted(raw_host):
                    continue
                if _partially_redacted(raw_host):
                    raise ReportStateError(
                        "partially redacted network host cannot be scope-verified"
                    )
                try:
                    parsed_host: str | None = urlsplit("//" + raw_host).hostname
                except ValueError:
                    raise ReportStateError("network authority cannot be parsed") from None
                if not parsed_host:
                    raise ReportStateError("network authority hostname is missing")
                if not self.operations.check_scope(
                    document.operation_id, parsed_host
                ).allowed:
                    raise ReportScopeViolationError(
                        "evidence derivative references out-of-scope network host: "
                        f"{parsed_host}"
                    )
            for match in _BARE_HOST.finditer(remaining.translate(_IDNA_DOTS)):
                host = match.group(0).translate(_IDNA_DOTS)
                if not any(character.isalpha() for character in host):
                    continue
                if host.rsplit(".", 1)[-1][:1].isdigit():
                    continue
                if _fully_redacted(host):
                    continue
                if _partially_redacted(host):
                    raise ReportStateError(
                        "partially redacted host cannot be scope-verified"
                    )
                if self._is_filename(remaining, match):
                    continue
                if self._known_actor(f"tool:{host}", document.operation_id):
                    # The harness's own tool ids (`local.echo`) are not hosts.
                    continue
                if (
                    self.operations.check_scope(document.operation_id, host).allowed
                    or self._is_filename(remaining, match)
                ):
                    continue
                raise ReportScopeViolationError(
                    f"evidence derivative references out-of-scope host: {host}"
                )
            for host in self._network_command_hosts(command_text):
                if _fully_redacted(host):
                    continue
                if _partially_redacted(host):
                    raise ReportStateError(
                        "partially redacted command host cannot be scope-verified"
                    )
                if not self.operations.check_scope(document.operation_id, host).allowed:
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope command host: {host}"
                    )
            for match in _HOST_PORT.finditer(remaining.translate(_IDNA_DOTS)):
                host, port = match.group(1), match.group(2)
                if not any(character.isalpha() for character in host):
                    continue
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}", host):
                    continue
                if _fully_redacted(host):
                    continue
                if _partially_redacted(host):
                    raise ReportStateError(
                        "partially redacted host:port cannot be scope-verified"
                    )
                if not self.operations.check_scope(document.operation_id, host).allowed:
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope host:port: {host}:{port}"
                    )
            for match in _CIDR.finditer(remaining):
                try:
                    network = ipaddress.ip_network(match.group(0), strict=False)
                except ValueError:
                    continue
                if not self.operations.get(document.operation_id).scope.evaluate_network(
                    str(network)
                ).allowed:
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope network: {network}"
                    )
            for match in _IPV4_CANDIDATE.finditer(remaining):
                try:
                    address = ipaddress.ip_address(match.group(0))
                except ValueError:
                    # Leading-zero spellings (`010.1.1.1`) are not accepted by
                    # ipaddress but are common in tool output.
                    try:
                        address = ipaddress.ip_address(
                            ".".join(
                                str(int(part)) for part in match.group(0).split(".")
                            )
                        )
                    except ValueError:
                        continue
                if not self.operations.check_scope(
                    document.operation_id, str(address)
                ).allowed:
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope IPv4: {address}"
                    )
            for match in _IPV6_CANDIDATE.finditer(remaining):
                candidate = match.group(0).strip("[]")
                try:
                    address = ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                if address.version == 6 and not self.operations.check_scope(
                    document.operation_id, str(address)
                ).allowed:
                    raise ReportScopeViolationError(
                        f"evidence derivative references out-of-scope IPv6: {address}"
                    )
            if depth >= 6:
                if value.strip().startswith(("{", "[", '"')) or "\\u" in value or "\\/" in value:
                    raise ReportStateError(
                        "URL scope inspection exceeds the decoding-depth limit"
                    )
                continue
            try:
                decoded = json.loads(normalized)
            except (json.JSONDecodeError, TypeError):
                continue
            self._queue_decoded(decoded, depth, pending)

    @staticmethod
    def _normalize_json_escapes(value: str, spans: int = 32_768) -> str:
        try:
            normalized = normalized_json_text(value, spans=spans)
        except ValueError as exc:
            raise ReportStateError(str(exc)) from None
        # Percent and HTML decoding alternate in one bounded fixpoint: either
        # decoding round can reveal escapes belonging to the other layer.
        for _ in range(8):
            decoded = html.unescape(unquote(normalized))
            if decoded == normalized:
                break
            normalized = decoded
        if html.unescape(unquote(normalized)) != normalized:
            raise ReportStateError("URL scope inspection exceeds the decoding depth")
        # Normalize `https:\host` / `https:\\host` first, then only a
        # backslash LEFT IN THE AUTHORITY is ambiguous (`https:\\host\x`),
        # not one that merely follows a URL through a JSON string escape.
        # `\/` is a JSON-escaped slash; fold it, then `https:\\host` and
        # `https:/\host` both normalize to a plain scheme.
        normalized = normalized.replace("\\/", "/")
        normalized = re.sub(
            r"\b(https?)\s*:/?\\{1,2}",
            r"\1://",
            normalized,
            flags=re.IGNORECASE,
        )
        for match in re.finditer(
            r"https?://[^\s<>\"']+", normalized, re.IGNORECASE
        ):
            authority = re.split(r"[/?#\s]", match.group(0)[8:], maxsplit=1)[0]
            # A trailing control escape (`https://host\n`) is harmless; a
            # trailing `\@host` or `\x` may hide a second host.
            authority = re.sub(r"(?:\\[nrtfbx]|\\)+$", "", authority)
            if "\\" in authority:
                raise ReportStateError("ambiguous backslash HTTP URL in evidence")
        if ("\\u" in normalized or "\\/" in normalized) and re.search(
            r"https?\s*(?::|\\[u/])", normalized, re.IGNORECASE
        ):
            raise ReportStateError("URL scope inspection found undecodable JSON escapes")
        return normalized

    @staticmethod
    def _url_prefix_span(value: str, start: int) -> tuple[int, int] | None:
        scheme_end = value.find(":", start)
        if scheme_end < 0:
            return None
        authority_start = scheme_end + 1
        if value.startswith("//", authority_start):
            authority_start += 2
        # The authority ends at the first path/query/fragment marker OR at the
        # first byte outside the URL class — a path-less URL must not swallow
        # the next sentence and hide a bare host/IP from the later scans.
        ends = [
            index
            for index in (
                value.find("/", authority_start),
                value.find("?", authority_start),
                value.find("#", authority_start),
            )
            if index >= 0
        ]
        outside = re.search(r"[\s<>\"',;|`]", value[authority_start:])
        if outside is not None:
            ends.append(authority_start + outside.start())
        return start, min(ends) if ends else len(value)

    def _queue_decoded(
        self, value: Any, depth: int, pending: list[tuple[str, int]]
    ) -> None:
        if isinstance(value, str):
            if value.strip().startswith(("{", "[", '"')):
                pending.append((value, depth + 1))
            else:
                pending.append((value, depth))
        elif isinstance(value, list):
            for item in value:
                self._queue_decoded(item, depth, pending)
        elif isinstance(value, dict):
            for key, item in value.items():
                self._queue_decoded(key, depth, pending)
                self._queue_decoded(item, depth, pending)

    @staticmethod
    def _write(staging: Path, relative: str, data: bytes) -> None:
        path = staging / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @staticmethod
    def _entry(
        path: Path,
        relative: str,
        *,
        source_sha256: str | None = None,
        source_digest: str | None = None,
        derivation: str = "canonical",
    ) -> ManifestFile:
        data = path.read_bytes()
        return ManifestFile(
            path=relative,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            source_sha256=source_sha256,
            source_digest=source_digest,
            derivation=derivation,
        )


__all__ = ["ReportExportService"]
