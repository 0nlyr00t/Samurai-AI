"""Artifact-only, networkless C/C++ Clang AST analysis and candidate handoff."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from importlib import resources
from typing import Any

from samurai_ai.analysis.clang_taint import _SINKS, _parse_patch
from samurai_ai.analysis.patchdiff import analyze_patch, report
from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    NetworkAccess,
    ToolDefinition,
    ToolKind,
    ToolValidationError,
)
from samurai_ai.domain.kernel import Artifact, ArtifactKind, RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.domain.source_analysis import (
    DynamicHypothesisKind,
    PatchHunk,
    SourceAnalysisResult,
    SourceCandidateStatus,
    SourceFunction,
    SourceInput,
    SourceLanguage,
    SourceRange,
    source_analysis_fingerprint,
    source_candidate_id,
)
from samurai_ai.execution.registry import ProducedArtifact, ToolOutput
from samurai_ai.execution.sandbox import SandboxMount, get_profile
from samurai_ai.execution.security import _ScopedSandboxTool
from samurai_ai.services.source_analysis import SourceAnalysisService
from samurai_ai.services.source_artifacts import SourceAnalysisArtifactStore

_PROFILE = "sandbox.source-analysis@v1"
_ANALYZER = resources.files("samurai_ai.analysis").joinpath("clang_taint.py").read_text()
_RULES = {name: rule for name, (rule, _) in _SINKS.items()}


@dataclass(frozen=True)
class _AnalysisPlan:
    language: SourceLanguage
    source_artifacts: tuple[Artifact, ...]
    source_data: tuple[bytes, ...]
    sources: tuple[SourceInput, ...]
    patch_artifact: Artifact | None
    patch_data: bytes
    entrypoints: tuple[str, ...]
    fingerprint: str


def _service(params: dict[str, Any]) -> SourceAnalysisService:
    value = params.get("_source_analysis_service")
    if not isinstance(value, SourceAnalysisService):
        raise ToolValidationError("source.analyze requires the governed source service")
    return value


def _run_id(params: dict[str, Any]) -> str:
    value = str(params.get("_run_id") or "")
    if not value:
        raise ToolValidationError("source.analyze requires a governed tool run")
    return value


def _json(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")


def _artifact_id(run_id: str, suffix: str) -> str:
    return "art_" + hashlib.sha256(f"{run_id}:{suffix}".encode()).hexdigest()[:24]


def _position(data: bytes, offset: int) -> tuple[int, int]:
    line = data.count(b"\n", 0, offset) + 1
    previous = data.rfind(b"\n", 0, offset)
    return line, offset - previous


class SourceAnalysisTool(_ScopedSandboxTool):
    profile_id = _PROFILE
    executable = "python3"
    source_analysis_native = True

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            id="source.analyze",
            version=1,
            kind=ToolKind.SANDBOX,
            description=(
                "Analyze operation-owned C/C++ source and optional patch artifacts with "
                "networkless Clang AST taint and changed-function reachability"
            ),
            risk_class=RiskClass.R1,
            network=NetworkAccess.NONE,
            timeout_seconds=180,
            output_limit_bytes=65536,
            read_only=True,
            execution_mode="sequential",
            parameters={
                "type": "object",
                "properties": {
                    "language": {"type": "string", "enum": ["c", "cpp"]},
                    "sources": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "properties": {
                                "artifact_id": {"type": "string", "minLength": 1},
                                "path": {"type": "string", "minLength": 1, "maxLength": 200},
                            },
                            "required": ["artifact_id", "path"],
                            "additionalProperties": False,
                        },
                    },
                    "patch_artifact_id": {"type": "string", "minLength": 1},
                    "entrypoints": {
                        "type": "array",
                        "maxItems": 16,
                        "uniqueItems": True,
                        "items": {
                            "type": "string",
                            "pattern": "^[A-Za-z_][A-Za-z0-9_]{0,127}$",
                        },
                        "default": [],
                    },
                },
                "required": ["language", "sources"],
                "additionalProperties": False,
            },
            capabilities=("source-analysis", "taint", "patch-reachability"),
        )

    def build_args(self, params: dict[str, Any]) -> list[str]:
        return ["-c", _ANALYZER]

    def summarize(self, stdout: str) -> list[str]:
        return [stdout[:65536]] if stdout else []

    def preflight(self, params: dict[str, Any]) -> None:
        profile = get_profile(self.profile_id)
        self.runner.validate_invocation(profile, self.executable, [])
        self._notice = asyncio.run(self.runner.preflight(profile))

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        service = _service(params)
        plan = self._plan(params)
        run_id = _run_id(params)
        workspace = service.artifacts.create_workspace(str(params["_operation_id"]))
        service.schedule_cleanup(run_id, workspace)
        for source, data in zip(plan.sources, plan.source_data, strict=True):
            service.artifacts.stage(workspace, f"src/{source.path}", data)
        if plan.patch_artifact is not None:
            service.artifacts.stage(workspace, "patch.diff", plan.patch_data)
        config = {
            "language": plan.language.value,
            "sources": [source.model_dump(mode="json") for source in plan.sources],
            "patch_artifact_id": (
                plan.patch_artifact.id if plan.patch_artifact is not None else None
            ),
            "patch_sha256": (
                plan.patch_artifact.sha256 if plan.patch_artifact is not None else None
            ),
            "entrypoints": list(plan.entrypoints),
            "fingerprint": plan.fingerprint,
        }
        service.artifacts.stage(workspace, "config.json", _json(config))
        outcome = self.runner.run(
            get_profile(self.profile_id),
            workspace.id,
            self.executable,
            self.build_args(params),
            scope,
            env={"HOME": "/tmp", "TMPDIR": "/tmp"},
            network="none",
            mounts=(
                SandboxMount(workspace.input_dir, "/work/input", True),
                SandboxMount(workspace.output_dir, "/work/output", False),
            ),
            user=f"{os.getuid() or 65534}:{os.getgid() or 65534}",
        )
        output = self._process_output(outcome.result)
        if output.timed_out or output.unknown:
            return output
        if outcome.result.truncated:
            return replace(
                output,
                exit_code=1,
                failure_class=FailureClass.PARSER,
                external_outcome=ExternalOutcome.UNOBSERVED,
                artifacts=(),
                observations=(),
            )
        try:
            raw = service.artifacts.read(workspace.output_dir / "result.json")
            result = SourceAnalysisResult.model_validate_json(raw)
            self._validate_result(plan, result)
        except (OSError, ValueError, ToolValidationError) as exc:
            return replace(
                output,
                stdout=json.dumps({"status": "invalid_analysis", "error": type(exc).__name__}),
                exit_code=1,
                failure_class=FailureClass.PARSER,
                artifacts=(),
                observations=(),
            )
        result_id = _artifact_id(run_id, "result")
        artifacts = [
            ProducedArtifact(
                id=result_id,
                kind=ArtifactKind.COMMAND_OUTPUT,
                data=result.model_dump_json(indent=2).encode(),
                summary="Clang AST source analysis and candidate-only reachability",
                extension="json",
                metadata={
                    "source_analysis_schema": 1,
                    "run_id": run_id,
                    "language": plan.language.value,
                    "fingerprint": plan.fingerprint,
                    "parser": result.parser,
                    "semantic_rules": result.semantic_rules,
                    "source_artifact_ids": [source.artifact_id for source in plan.sources],
                    "source_sha256": [source.sha256 for source in plan.sources],
                    "patch_artifact_id": (
                        plan.patch_artifact.id if plan.patch_artifact is not None else None
                    ),
                },
            )
        ]
        if plan.patch_artifact is not None:
            patch_analysis = analyze_patch(plan.patch_data.decode("utf-8"))
            artifacts.append(
                ProducedArtifact(
                    id=_artifact_id(run_id, "patch-report"),
                    kind=ArtifactKind.COMMAND_OUTPUT,
                    data=report(patch_analysis).encode(),
                    summary="Text-only patch guard report; not reachability evidence",
                    extension="txt",
                    metadata={
                        "source_analysis_schema": 1,
                        "run_id": run_id,
                        "stage": "patch-text-report",
                        "patch_sha256": plan.patch_artifact.sha256,
                    },
                )
            )
        failed = output.exit_code != 0 or result.truncated
        observations = () if failed else self._observations(result)
        summary = {
            "status": "inconclusive" if failed else "analyzed",
            "result_artifact_id": result_id,
            "functions": len(result.functions),
            "candidates": len(observations),
            "reachable_candidates": sum(
                candidate.status is SourceCandidateStatus.REACHABLE_CANDIDATE
                for candidate in result.candidates
            )
            if not failed
            else 0,
            "network": "none",
        }
        return replace(
            output,
            stdout=json.dumps(summary, sort_keys=True),
            exit_code=1 if failed and output.exit_code == 0 else output.exit_code,
            failure_class=output.failure_class or (FailureClass.PARSER if failed else None),
            artifacts=tuple(artifacts),
            observations=observations,
        )

    def _plan(self, params: dict[str, Any]) -> _AnalysisPlan:
        service = _service(params)
        operation_id = str(params.get("_operation_id") or "")
        if not operation_id:
            raise ToolValidationError("source.analyze requires operation attribution")
        try:
            language = SourceLanguage(str(params.get("language") or ""))
        except ValueError as exc:
            raise ToolValidationError("source.analyze supports only c or cpp") from exc
        raw_sources = params.get("sources")
        if not isinstance(raw_sources, list) or not 1 <= len(raw_sources) <= 8:
            raise ToolValidationError("source.analyze requires 1..8 source artifacts")
        artifacts: list[Artifact] = []
        contents: list[bytes] = []
        sources: list[SourceInput] = []
        seen_paths: set[str] = set()
        seen_artifacts: set[str] = set()
        total = 0
        for item in raw_sources:
            if not isinstance(item, dict):
                raise ToolValidationError("source descriptor must be an object")
            artifact_id = str(item.get("artifact_id") or "")
            path = SourceAnalysisArtifactStore.logical_path(str(item.get("path") or ""), language)
            if path in seen_paths or artifact_id in seen_artifacts:
                raise ToolValidationError("source paths and artifacts must be unique")
            seen_paths.add(path)
            seen_artifacts.add(artifact_id)
            artifact, data = service.artifacts.load(operation_id, artifact_id, language, path)
            total += len(data)
            if total > 8 * 1024 * 1024:
                raise ToolValidationError("source analysis exceeds its aggregate input limit")
            artifacts.append(artifact)
            contents.append(data)
            sources.append(
                SourceInput(
                    artifact_id=artifact.id,
                    sha256=artifact.sha256,
                    path=path,
                    size_bytes=len(data),
                )
            )
        patch_artifact = None
        patch_data = b""
        patch_id = str(params.get("patch_artifact_id") or "")
        if patch_id:
            patch_artifact, patch_data = service.artifacts.load_patch(operation_id, patch_id)
        raw_entrypoints = params.get("entrypoints") or []
        if not isinstance(raw_entrypoints, list) or len(raw_entrypoints) > 16:
            raise ToolValidationError("source analysis entrypoints exceed their limit")
        entrypoints = tuple(str(value) for value in raw_entrypoints)
        if len(set(entrypoints)) != len(entrypoints) or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value) for value in entrypoints
        ):
            raise ToolValidationError("source entrypoint must be a unique C identifier")
        source_tuple = tuple(sources)
        patch_sha = patch_artifact.sha256 if patch_artifact is not None else None
        return _AnalysisPlan(
            language=language,
            source_artifacts=tuple(artifacts),
            source_data=tuple(contents),
            sources=source_tuple,
            patch_artifact=patch_artifact,
            patch_data=patch_data,
            entrypoints=entrypoints,
            fingerprint=source_analysis_fingerprint(language, source_tuple, patch_sha, entrypoints),
        )

    @staticmethod
    def _observations(result: SourceAnalysisResult) -> tuple[ObservationDraft, ...]:
        return tuple(
            ObservationDraft(
                kind=ObservationKind.CANDIDATE,
                value=(
                    f"{candidate.id} {candidate.status.value} {candidate.rule_id} "
                    f"sink={candidate.sink} at {candidate.range.path}:"
                    f"{candidate.range.start_line} source={candidate.range.artifact_id} "
                    f"call_path={'->'.join(candidate.call_path) or 'unresolved'}"
                ),
                confidence=candidate.confidence,
                parser_version=f"{result.parser}/{result.semantic_rules}",
            )
            for candidate in result.candidates
        )

    @staticmethod
    def _validate_result(plan: _AnalysisPlan, result: SourceAnalysisResult) -> None:
        if (
            result.language is not plan.language
            or result.sources != plan.sources
            or result.fingerprint != plan.fingerprint
            or result.entrypoints != tuple(sorted(set(plan.entrypoints)))
            or result.patch_artifact_id
            != (plan.patch_artifact.id if plan.patch_artifact is not None else None)
            or result.patch_sha256
            != (plan.patch_artifact.sha256 if plan.patch_artifact is not None else None)
        ):
            raise ToolValidationError("source analysis identity does not match its inputs")
        expected_hunks, patch_errors = _parse_patch(plan.patch_data.decode("utf-8"))
        if patch_errors:
            raise ToolValidationError("source analysis patch is invalid")
        if result.patch_hunks != tuple(
            PatchHunk.model_validate(hunk) for hunk in expected_hunks[:256]
        ):
            raise ToolValidationError("source analysis patch ranges do not match the artifact")
        data_by_range = {
            (source.artifact_id, source.path): data
            for source, data in zip(plan.sources, plan.source_data, strict=True)
        }
        functions = {function.id: function for function in result.functions}
        if len(functions) != len(result.functions):
            raise ToolValidationError("source analysis function IDs are not unique")
        for function in result.functions:
            SourceAnalysisTool._validate_range(function.range, data_by_range)
            expected_changed = any(
                hunk.new_count > 0
                and hunk.path == function.range.path
                and hunk.new_start <= function.range.end_line
                and hunk.new_end >= function.range.start_line
                for hunk in result.patch_hunks
            )
            expected_entry = function.name in {
                "main",
                "LLVMFuzzerTestOneInput",
                *plan.entrypoints,
            }
            if function.changed != expected_changed or function.entrypoint != expected_entry:
                raise ToolValidationError("source analysis function metadata is inconsistent")
            if any(call not in functions for call in function.calls):
                raise ToolValidationError("source analysis call graph has an unknown target")
        candidate_ids = {candidate.id for candidate in result.candidates}
        if len(candidate_ids) != len(result.candidates):
            raise ToolValidationError("source analysis candidate IDs are not unique")
        for candidate in result.candidates:
            candidate_function = functions.get(candidate.function_id)
            if (
                candidate_function is None
                or _RULES.get(candidate.sink) != candidate.rule_id
                or candidate.range.artifact_id != candidate_function.range.artifact_id
                or candidate.range.path != candidate_function.range.path
            ):
                raise ToolValidationError("source candidate has an unknown function or rule")
            SourceAnalysisTool._validate_range(candidate.range, data_by_range)
            if candidate.range.end_offset <= candidate.range.start_offset:
                raise ToolValidationError("source candidate range is empty")
            if candidate.id != source_candidate_id(
                result.fingerprint,
                candidate.rule_id,
                candidate.function_id,
                candidate.range.start_offset,
                candidate.sink,
            ):
                raise ToolValidationError("source candidate identity is invalid")
            if candidate.rule_version != 1 or not candidate.taint_path:
                raise ToolValidationError("source candidate has no typed taint evidence")
            if candidate.status is SourceCandidateStatus.REACHABLE_CANDIDATE:
                SourceAnalysisTool._validate_call_path(candidate, functions)
                if candidate.confidence != 0.65 or not candidate.patch_hunks:
                    raise ToolValidationError("reachable candidate lacks changed-path evidence")
            elif candidate.confidence != 0.35:
                raise ToolValidationError("static candidate confidence is invalid")
        if {item.candidate_id for item in result.hypotheses} != candidate_ids or len(
            result.hypotheses
        ) != len(candidate_ids):
            raise ToolValidationError("each source candidate needs exactly one dynamic draft")
        for draft in result.hypotheses:
            if (
                draft.kind is not DynamicHypothesisKind.LOCAL_REPRODUCTION
                or not draft.next_test
                or not draft.stop_condition
                or not draft.required_tools
            ):
                raise ToolValidationError("source dynamic draft is not falsifiable")

    @staticmethod
    def _validate_range(source_range: SourceRange, contents: dict[tuple[str, str], bytes]) -> None:
        data = contents.get((source_range.artifact_id, source_range.path))
        if data is None or source_range.end_offset > len(data):
            raise ToolValidationError("source range does not belong to the supplied artifact")
        if _position(data, source_range.start_offset) != (
            source_range.start_line,
            source_range.start_column,
        ) or _position(data, source_range.end_offset) != (
            source_range.end_line,
            source_range.end_column,
        ):
            raise ToolValidationError("source range line/column does not match its bytes")

    @staticmethod
    def _validate_call_path(candidate: Any, functions: dict[str, SourceFunction]) -> None:
        if not candidate.call_path:
            raise ToolValidationError("reachable candidate has no entrypoint call path")
        current = [
            function
            for function in functions.values()
            if function.name == candidate.call_path[0] and function.entrypoint
        ]
        if len(current) != 1:
            raise ToolValidationError("reachable candidate entrypoint is ambiguous")
        current_function = current[0]
        changed = current_function.changed
        for name in candidate.call_path[1:]:
            following = [
                functions[target]
                for target in current_function.calls
                if functions[target].name == name
            ]
            if len(following) != 1:
                raise ToolValidationError("reachable candidate call edge is ambiguous")
            current_function = following[0]
            changed = changed or current_function.changed
        if current_function.id != candidate.function_id or not changed:
            raise ToolValidationError("reachable candidate does not end at a changed sink path")

    @staticmethod
    def _process_output(result: Any) -> ToolOutput:
        timed_out = result.timed_out or result.stalled
        return ToolOutput(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code if result.exit_code is not None else -1,
            timed_out=timed_out,
            unknown=result.cancelled,
            failure_class=(
                FailureClass.TRANSPORT_UNKNOWN
                if result.cancelled
                else (FailureClass.TIMEOUT if timed_out else None)
            ),
            external_outcome=(
                ExternalOutcome.UNOBSERVED
                if timed_out or result.cancelled
                else ExternalOutcome.OBSERVED
            ),
        )


__all__ = ["SourceAnalysisTool"]
