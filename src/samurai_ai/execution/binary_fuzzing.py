"""Artifact-only AFL++/libFuzzer builds, campaigns, minimization and clean replays."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from samurai_ai.domain.binary_fuzzing import (
    BINARY_FUZZ_VERSION,
    BinaryCoverageSummary,
    BinaryCrash,
    BinaryFuzzBuild,
    BinaryFuzzEngine,
    BinaryFuzzJob,
    BinaryFuzzLanguage,
    BinaryFuzzLimits,
    BinaryFuzzResult,
    analyze_binary_crash,
    binary_crash_group,
    binary_fuzz_fingerprint,
)
from samurai_ai.domain.evidence import EvidenceKind, EvidenceRole
from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    NetworkAccess,
    ToolDefinition,
    ToolKind,
    ToolValidationError,
)
from samurai_ai.domain.kernel import ArtifactKind, RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.registry import ProducedArtifact, ToolOutput
from samurai_ai.execution.sandbox import DockerSandboxRunner, SandboxMount, get_profile
from samurai_ai.execution.security import _ScopedSandboxTool
from samurai_ai.services.binary_artifacts import BinaryFuzzWorkspace
from samurai_ai.services.binary_fuzzing import BinaryFuzzService

_PROFILE = "sandbox.fuzzing@v1"
_BUILD_PROGRAM = r"""
import json, os, subprocess, sys
engine, language = sys.argv[1:3]
compiler = {
    ("libfuzzer", "c"): "clang",
    ("libfuzzer", "cpp"): "clang++",
    ("aflplusplus", "c"): "afl-clang-fast",
    ("aflplusplus", "cpp"): "afl-clang-fast++",
}[(engine, language)]
extension = "cc" if language == "cpp" else "c"
sources = ["/work/input/harness." + extension]
for index in range(4):
    path = "/work/input/source%02d.%s" % (index, extension)
    if os.path.exists(path):
        sources.append(path)
flags = ["-g", "-O1", "-fno-omit-frame-pointer"]
if engine == "libfuzzer":
    flags += ["-fsanitize=fuzzer,address,undefined"]
else:
    flags += ["-fsanitize=address,undefined"]
env = dict(os.environ, AFL_USE_ASAN="1", AFL_USE_UBSAN="1")
versions = {}
version_commands = (
    ("compiler", [compiler, "--version"]),
    ("afl-fuzz", ["afl-fuzz", "-h"]),
)
for name, argv in version_commands:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=30, env=env
        )
        versions[name] = {
            "returncode": done.returncode,
            "version": (done.stdout + done.stderr).splitlines()[:2],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        versions[name] = {"returncode": None, "error": type(exc).__name__}
build = bounded_execute(
    [compiler, *flags, *sources, "-o", "/work/output/target"],
    300,
    64,
    64 * 1024 * 1024,
    env,
)
if os.path.exists("/work/output/target"):
    os.chmod("/work/output/target", 0o700)
report = {
    "engine": engine,
    "language": language,
    "compiler": compiler,
    "returncode": build["returncode"],
    "timed_out": build["timed_out"],
    "quota_exceeded": build["quota_exceeded"],
    "tools": versions,
}
with open("/work/output/build.json", "w") as handle:
    json.dump(report, handle, sort_keys=True)
print(build["stdout"] + build["stderr"])
if build["timed_out"]:
    raise SystemExit(124)
if build["quota_exceeded"]:
    raise SystemExit(125)
raise SystemExit(build["returncode"])
"""

_QUOTA_DRIVER = r"""
import json, os, signal, subprocess, threading

def bounded_execute(argv, timeout, max_files, max_bytes, env, stdin_path=None):
    stdin = open(stdin_path, "rb") if stdin_path is not None else None
    process = subprocess.Popen(
        argv,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    stop = threading.Event()
    quota_exceeded = False

    def watch_output():
        nonlocal quota_exceeded
        while not stop.wait(0.05) and process.poll() is None:
            total_bytes = 0
            total_files = 0
            for directory, _, names in os.walk("/work/output"):
                for name in names:
                    path = os.path.join(directory, name)
                    try:
                        stat = os.stat(path, follow_symlinks=False)
                    except OSError:
                        continue
                    total_files += 1
                    total_bytes += stat.st_size
            if total_files > max_files or total_bytes > max_bytes:
                quota_exceeded = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return

    watcher = threading.Thread(target=watch_output, daemon=True)
    watcher.start()
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = process.communicate()
    finally:
        stop.set()
        watcher.join(timeout=1)
        if stdin is not None:
            stdin.close()
    final_files = 0
    final_bytes = 0
    for directory, _, names in os.walk("/work/output"):
        for name in names:
            path = os.path.join(directory, name)
            try:
                stat = os.stat(path, follow_symlinks=False)
            except OSError:
                continue
            final_files += 1
            final_bytes += stat.st_size
    if final_files > max_files or final_bytes > max_bytes:
        quota_exceeded = True
    return {
        "returncode": process.returncode,
        "stdout": stdout[-500000:],
        "stderr": stderr[-500000:],
        "timed_out": timed_out,
        "quota_exceeded": quota_exceeded,
    }
"""

_BUILD_DRIVER = _QUOTA_DRIVER + _BUILD_PROGRAM

_RUN_DRIVER = (
    _QUOTA_DRIVER
    + r"""
import shutil, sys, time
engine, seconds, input_timeout, max_len, seed, max_files, max_bytes = sys.argv[1:8]
seconds, input_timeout, max_len = int(seconds), int(input_timeout), int(max_len)
max_files, max_bytes = int(max_files), int(max_bytes)
started = time.monotonic()
corpus = "/work/output/corpus"
shutil.copytree("/work/input/corpus", corpus)
os.makedirs("/work/output/crashes", exist_ok=True)
env = dict(
    os.environ,
    ASAN_OPTIONS="abort_on_error=1:detect_leaks=0:symbolize=1",
    UBSAN_OPTIONS="halt_on_error=1:abort_on_error=1:print_stacktrace=1",
    AFL_NO_UI="1",
    AFL_SKIP_CPUFREQ="1",
    AFL_I_DONT_CARE_ABOUT_MISSING_CRASHES="1",
)
if engine == "libfuzzer":
    argv = [
        "/work/output/target",
        "-max_total_time=%d" % seconds,
        "-timeout=%d" % input_timeout,
        "-max_len=%d" % max_len,
        "-seed=%s" % seed,
        "-artifact_prefix=/work/output/crashes/",
        "-print_final_stats=1",
        "-fork=1",
        "-ignore_crashes=1",
        corpus,
    ]
else:
    argv = [
        "afl-fuzz", "-i", "/work/input/corpus", "-o", "/work/output/afl",
        "-m", "none", "-t", "%d+" % (input_timeout * 1000),
        "-V", str(seconds), "--", "/work/output/target",
    ]
report = bounded_execute(
    argv, seconds + 10, max_files, max_bytes, env
)
report["duration_seconds"] = max(0.0, time.monotonic() - started)
with open("/work/output/run.json", "w") as handle:
    json.dump(report, handle, sort_keys=True)
print(report["stdout"][-12000:])
print(report["stderr"][-12000:])
raise SystemExit(124 if report["timed_out"] else (125 if report["quota_exceeded"] else 0))
"""
)

_MINIMIZE_DRIVER = (
    _QUOTA_DRIVER
    + r"""
import sys
engine, seconds, input_timeout, max_bytes = sys.argv[1:5]
max_bytes = int(max_bytes)
env = dict(
    os.environ,
    ASAN_OPTIONS="abort_on_error=1:detect_leaks=0:symbolize=1",
    UBSAN_OPTIONS="halt_on_error=1:abort_on_error=1:print_stacktrace=1",
    AFL_NO_UI="1",
    AFL_SKIP_CPUFREQ="1",
    AFL_I_DONT_CARE_ABOUT_MISSING_CRASHES="1",
)
if engine == "libfuzzer":
    argv = [
        "/work/output/target",
        "-minimize_crash=1",
        "-max_total_time=" + seconds,
        "-timeout=" + input_timeout,
        "-exact_artifact_path=/work/output/minimized.bin",
        "/work/input/crash",
    ]
else:
    argv = [
        "afl-tmin", "-i", "/work/input/crash",
        "-o", "/work/output/minimized.bin", "-m", "none",
        "-t", str(int(input_timeout) * 1000), "--", "/work/output/target",
    ]
report = bounded_execute(
    argv, int(seconds) + 10, 64, max_bytes, env
)
report["output_present"] = os.path.isfile("/work/output/minimized.bin")
with open("/work/output/minimize.json", "w") as handle:
    json.dump(report, handle, sort_keys=True)
print(report["stdout"][-12000:] + report["stderr"][-12000:])
if report["timed_out"]:
    raise SystemExit(124)
if report["quota_exceeded"]:
    raise SystemExit(125)
raise SystemExit(report["returncode"])
"""
)

_REPRODUCE_DRIVER = (
    _QUOTA_DRIVER
    + r"""
import sys
engine, input_timeout, max_bytes = sys.argv[1:4]
env = dict(
    os.environ,
    ASAN_OPTIONS="abort_on_error=1:detect_leaks=0:symbolize=1",
    UBSAN_OPTIONS="halt_on_error=1:abort_on_error=1:print_stacktrace=1",
    AFL_NO_UI="1",
)
if engine == "libfuzzer":
    argv = ["/work/output/target", "/work/input/crash"]
    stdin_path = None
else:
    argv = ["/work/output/target"]
    stdin_path = "/work/input/crash"
report = bounded_execute(
    argv, int(input_timeout), 64, int(max_bytes), env, stdin_path=stdin_path
)
returncode = report["returncode"]
report["signal"] = (
    signal.Signals(-returncode).name
    if returncode is not None and returncode < 0
    else ""
)
with open("/work/output/reproduce.json", "w") as handle:
    json.dump(report, handle, sort_keys=True)
print(report["stdout"][-12000:] + report["stderr"][-12000:])
if report["timed_out"]:
    raise SystemExit(124)
if report["quota_exceeded"]:
    raise SystemExit(125)
"""
)


def _artifact_id(run_id: str, name: str) -> str:
    return "art_bf_" + binary_fuzz_fingerprint(run_id, name)[:24]


def _json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode()


def _ref(kind: EvidenceKind, ref_id: str, role: EvidenceRole) -> str:
    return f"{kind.value}:{ref_id}:{role.value}"


class BinaryFuzzTool(_ScopedSandboxTool):
    """One closed action per governed run; no host paths or arbitrary engine argv."""

    artifact_native = False
    binary_fuzz_native = True
    reject_unobserved_repeat = True
    profile_id = _PROFILE
    executable = "python3"
    scope_exempt = (
        "harness_artifact_id",
        "source_artifact_ids",
        "seed_artifact_ids",
        "build_artifact_id",
        "job_id",
        "crash_id",
    )

    def __init__(self, runner: DockerSandboxRunner | None = None) -> None:
        super().__init__(runner)
        self._definition = ToolDefinition(
            id="binary.fuzz",
            version=1,
            kind=ToolKind.SANDBOX,
            description=(
                "Build, fuzz, minimize or cleanly reproduce a local C/C++ artifact with "
                "pinned AFL++/libFuzzer; networkless, build-scoped and candidate-only"
            ),
            risk_class=RiskClass.R3,
            execution_mode="sequential",
            network=NetworkAccess.NONE,
            timeout_seconds=900,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["build", "run", "resume", "minimize", "reproduce", "status"],
                    },
                    "harness_artifact_id": {"type": "string", "maxLength": 64},
                    "source_artifact_ids": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 64},
                        "maxItems": 4,
                    },
                    "engine": {"type": "string", "enum": ["libfuzzer", "aflplusplus"]},
                    "language": {"type": "string", "enum": ["c", "cpp"]},
                    "build_artifact_id": {"type": "string", "maxLength": 64},
                    "seed_artifact_ids": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 64},
                        "minItems": 1,
                        "maxItems": 64,
                    },
                    "job_id": {"type": "string", "pattern": r"^bfj_[a-f0-9]{24}$"},
                    "crash_id": {"type": "string", "pattern": r"^bfc_[a-f0-9]{24}$"},
                    "limits": {
                        "type": "object",
                        "properties": {
                            "max_seconds": {"type": "integer", "minimum": 1, "maximum": 900},
                            "input_timeout_seconds": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 30,
                            },
                            "max_input_bytes": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 1048576,
                            },
                            "max_corpus_files": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 256,
                            },
                            "max_corpus_bytes": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 20971520,
                            },
                            "max_crashes": {"type": "integer", "minimum": 1, "maximum": 64},
                            "max_stack_bytes": {
                                "type": "integer",
                                "minimum": 1024,
                                "maximum": 131072,
                            },
                        },
                        "additionalProperties": False,
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            capabilities=("fuzzing", "binary", "aflplusplus", "libfuzzer", "crash"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def build_args(self, params: dict[str, Any]) -> list[str]:
        return ["-c", "pass"]

    def build_env(self, params: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        return {"HOME": "/tmp", "TMPDIR": "/tmp"}, {}

    def preflight(self, params: dict[str, Any]) -> None:
        if params.get("action") == "status":
            return
        profile = get_profile(self.profile_id)
        self.runner.validate_invocation(profile, self.executable, ["-c", "pass"])
        self._notice = asyncio.run(self.runner.preflight(profile))

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        service = params.get("_binary_fuzz_service")
        if not isinstance(service, BinaryFuzzService):
            raise ToolValidationError("binary.fuzz requires the runtime BinaryFuzzService")
        action = str(params["action"])
        operation_id = str(params["_operation_id"])
        run_id = str(params["_run_id"])
        if action == "status":
            result = service.status(operation_id, str(params.get("job_id") or ""))
            return ToolOutput(
                stdout=result.model_dump_json(),
                stderr="",
                exit_code=0,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
        if action == "build":
            return self._build(service, params, scope, operation_id, run_id)
        if action in ("run", "resume"):
            return self._run(
                service, params, scope, operation_id, run_id, resume=action == "resume"
            )
        if action == "minimize":
            return self._minimize(service, params, scope, operation_id, run_id)
        return self._reproduce(service, params, scope, operation_id, run_id)

    def _build(
        self,
        service: BinaryFuzzService,
        params: dict[str, Any],
        scope: ScopeContract,
        operation_id: str,
        run_id: str,
    ) -> ToolOutput:
        try:
            engine = BinaryFuzzEngine(str(params.get("engine") or ""))
            language = BinaryFuzzLanguage(str(params.get("language") or ""))
        except ValueError as exc:
            raise ToolValidationError(
                "binary.fuzz build requires a supported engine and language"
            ) from exc
        harness_id = str(params.get("harness_artifact_id") or "")
        if not harness_id:
            raise ToolValidationError("binary.fuzz build requires harness_artifact_id")
        source_ids = tuple(str(item) for item in params.get("source_artifact_ids", []))
        harness, harness_data = service.artifacts.load_input(operation_id, harness_id)
        sources = [service.artifacts.load_input(operation_id, item) for item in source_ids]
        build = BinaryFuzzBuild(
            engine=engine,
            language=language,
            harness_artifact_id=harness.id,
            source_artifact_ids=source_ids,
            source_sha256=(harness.sha256, *(artifact.sha256 for artifact, _ in sources)),
            toolchain_image=get_profile(self.profile_id).image,
            profile_id=self.profile_id,
        )
        workspace = service.artifacts.create_workspace(operation_id)
        service.schedule_cleanup(run_id, workspace)
        extension = "cc" if language is BinaryFuzzLanguage.CPP else "c"
        service.artifacts.stage(workspace, f"harness.{extension}", harness_data)
        for index, (_, data) in enumerate(sources):
            service.artifacts.stage(workspace, f"source{index:02d}.{extension}", data)
        argv = ["-c", _BUILD_DRIVER, engine.value, language.value]
        outcome = self.runner.run(
            get_profile(self.profile_id),
            workspace.id,
            self.executable,
            argv,
            scope,
            env={"HOME": "/tmp", "TMPDIR": "/tmp"},
            network="none",
            mounts=self._mounts(workspace, executable=False),
            user=self._sandbox_user(),
        )
        output = self._process_output(outcome.result)
        produced: list[ProducedArtifact] = []
        target_data = b""
        report: dict[str, Any] = {"tools": {}}
        if not output.timed_out and not output.unknown:
            report = json.loads(service.artifacts.read(workspace.output_dir / "build.json"))
            if report.get("timed_out"):
                output = replace(
                    output,
                    timed_out=True,
                    failure_class=FailureClass.TIMEOUT,
                    external_outcome=ExternalOutcome.UNOBSERVED,
                )
            elif report.get("quota_exceeded"):
                output = replace(output, failure_class=FailureClass.BUDGET)
            if output.exit_code == 0:
                target_data = service.artifacts.read(workspace.output_dir / "target")
        build_id = _artifact_id(run_id, "build")
        metadata = {
            "binary_fuzz_schema": 1,
            "stage": "build",
            "run_id": run_id,
            "workspace_id": workspace.id,
            "engine": engine.value,
            "language": language.value,
            "build": build.model_dump(mode="json"),
            "build_fingerprint": build.fingerprint,
            "image": get_profile(self.profile_id).image,
            "tools": report.get("tools", {}),
            "output_sha256": hashlib.sha256(target_data).hexdigest() if target_data else None,
        }
        if target_data:
            produced.append(
                ProducedArtifact(
                    id=build_id,
                    kind=ArtifactKind.FILE,
                    data=target_data,
                    summary=f"Instrumented {engine.value} target",
                    extension="bin",
                    metadata=metadata,
                )
            )
        manifest_id = _artifact_id(run_id, "build-manifest")
        manifest = {
            **metadata,
            "build_artifact_id": build_id if target_data else None,
            "manifest_artifact_id": manifest_id,
            "returncode": output.exit_code,
        }
        service.artifacts.write_manifest(workspace, manifest)
        produced.append(
            ProducedArtifact(
                id=manifest_id,
                kind=ArtifactKind.COMMAND_OUTPUT,
                data=_json(manifest),
                summary="Binary fuzz build manifest",
                extension="json",
                metadata=metadata,
            )
        )
        result = BinaryFuzzResult(
            action="build",
            status="completed" if target_data else "inconclusive",
            build_artifact_id=build_id if target_data else None,
            artifact_ids=tuple(item.id for item in produced),
            detail=f"build_fingerprint={build.fingerprint}",
        )
        return replace(
            output,
            stdout=result.model_dump_json() + "\n" + output.stdout,
            artifacts=tuple(produced),
        )

    def _run(
        self,
        service: BinaryFuzzService,
        params: dict[str, Any],
        scope: ScopeContract,
        operation_id: str,
        run_id: str,
        *,
        resume: bool,
    ) -> ToolOutput:
        limits = BinaryFuzzLimits.model_validate(params.get("limits", {}))
        if resume:
            job = service.resume_job(operation_id, str(params.get("job_id") or ""))
            build, build_data = service.artifacts.load_build(operation_id, job.build_artifact_id)
            if (
                build.sha256 != job.build_sha256
                or build.metadata.get("build_fingerprint") != job.build_fingerprint
            ):
                raise ToolValidationError(
                    "binary fuzz resume build identity does not match its job"
                )
            corpus_artifact, corpus_data = service.artifacts.load_input(
                operation_id, job.corpus_artifact_id or "", seed=False
            )
            if (
                corpus_artifact.metadata.get("stage") != "corpus"
                or corpus_artifact.metadata.get("build_sha256") != job.build_sha256
                or corpus_artifact.metadata.get("build_fingerprint") != job.build_fingerprint
            ):
                raise ToolValidationError("binary fuzz resume corpus belongs to a different build")
        else:
            build_id = str(params.get("build_artifact_id") or "")
            seed_ids = tuple(str(item) for item in params.get("seed_artifact_ids", []))
            if not seed_ids:
                raise ToolValidationError("binary.fuzz run requires at least one seed artifact")
            if len(seed_ids) > limits.max_corpus_files:
                raise ToolValidationError("binary fuzz seed count exceeds max_corpus_files")
            build, build_data = service.artifacts.load_build(operation_id, build_id)
            if build.metadata.get("engine") != params.get("engine", build.metadata.get("engine")):
                raise ToolValidationError("binary fuzz engine does not match its build")
            job = service.create_job(
                operation_id=operation_id,
                build_artifact_id=build.id,
                build_sha256=build.sha256,
                build_fingerprint=str(build.metadata["build_fingerprint"]),
                engine=BinaryFuzzEngine(str(build.metadata["engine"])),
                seed_artifact_ids=seed_ids,
            )
            corpus_data = None
        workspace = service.artifacts.create_workspace(operation_id)
        service.schedule_cleanup(run_id, workspace)
        service.artifacts.stage_build(workspace, build, build_data)
        if corpus_data is not None:
            service.artifacts.restore_corpus(
                workspace,
                corpus_data,
                max_files=limits.max_corpus_files,
                max_bytes=limits.max_corpus_bytes,
                max_input_bytes=limits.max_input_bytes,
            )
        else:
            aggregate_seed_bytes = 0
            for index, artifact_id in enumerate(job.seed_artifact_ids):
                _, data = service.artifacts.load_input(operation_id, artifact_id, seed=True)
                aggregate_seed_bytes += len(data)
                if len(data) > limits.max_input_bytes:
                    raise ToolValidationError("binary fuzz seed exceeds max_input_bytes")
                if aggregate_seed_bytes > limits.max_corpus_bytes:
                    raise ToolValidationError("binary fuzz seeds exceed max_corpus_bytes")
                service.artifacts.stage(workspace, f"corpus/seed_{index:03d}", data)
        job = service.start(job, run_id)
        argv = [
            "-c",
            _RUN_DRIVER,
            job.engine.value,
            str(limits.max_seconds),
            str(limits.input_timeout_seconds),
            str(limits.max_input_bytes),
            str(int(binary_fuzz_fingerprint(job.id, job.generation)[:15], 16)),
            str(limits.max_corpus_files + limits.max_crashes + 64),
            str(
                len(build_data)
                + limits.max_corpus_bytes
                + limits.max_crashes * limits.max_input_bytes
                + 32 * 1024 * 1024
            ),
        ]
        output: ToolOutput | None = None
        try:
            outcome = self.runner.run(
                get_profile(self.profile_id),
                workspace.id,
                self.executable,
                argv,
                scope,
                env={"HOME": "/tmp", "TMPDIR": "/tmp"},
                network="none",
                mounts=self._mounts(workspace, executable=True),
                user=self._sandbox_user(),
            )
            output = self._process_output(outcome.result)
            return self._collect_run(
                service, workspace, job, output, run_id, limits, resumed=resume
            )
        except Exception as exc:
            typed_outcome = getattr(exc, "external_outcome", None)
            typed_failure = getattr(exc, "failure_class", None)
            service.abort(
                job,
                run_id,
                external_outcome=(
                    output.external_outcome or ExternalOutcome.UNOBSERVED
                    if output is not None
                    else typed_outcome or ExternalOutcome.UNOBSERVED
                ),
                failure_class=typed_failure
                or (output.failure_class if output is not None else None)
                or FailureClass.INTERNAL,
            )
            raise

    def _collect_run(
        self,
        service: BinaryFuzzService,
        workspace: BinaryFuzzWorkspace,
        job: BinaryFuzzJob,
        output: ToolOutput,
        run_id: str,
        limits: BinaryFuzzLimits,
        *,
        resumed: bool,
    ) -> ToolOutput:
        produced: list[ProducedArtifact] = []
        report: dict[str, Any] = {}
        if not output.timed_out and not output.unknown:
            try:
                report = json.loads(service.artifacts.read(workspace.output_dir / "run.json"))
            except (json.JSONDecodeError, ToolValidationError):
                output = replace(output, exit_code=1, failure_class=FailureClass.PARSER)
        if report.get("quota_exceeded"):
            output = replace(
                output,
                exit_code=1,
                failure_class=FailureClass.BUDGET,
                stderr=output.stderr + "\n[writable output quota exceeded; process group killed]",
            )
        if report.get("timed_out"):
            output = replace(
                output,
                exit_code=124,
                timed_out=True,
                failure_class=FailureClass.TIMEOUT,
                external_outcome=ExternalOutcome.UNOBSERVED,
            )
        coverage = _coverage(job.engine, workspace.output_dir, report)
        corpus_root = (
            workspace.output_dir / "afl" / "default" / "queue"
            if job.engine is BinaryFuzzEngine.AFLPLUSPLUS
            else workspace.output_dir / "corpus"
        )
        corpus_id = _artifact_id(run_id, "corpus")
        try:
            corpus = service.artifacts.corpus_snapshot(
                corpus_root,
                max_files=limits.max_corpus_files,
                max_bytes=limits.max_corpus_bytes,
                max_input_bytes=limits.max_input_bytes,
            )
        except ToolValidationError:
            corpus = b""
            output = replace(output, exit_code=1, failure_class=FailureClass.PARSER)
        if corpus:
            produced.append(
                ProducedArtifact(
                    id=corpus_id,
                    kind=ArtifactKind.FILE,
                    data=corpus,
                    summary="Build-scoped binary fuzz corpus snapshot",
                    extension="zip",
                    metadata={
                        "binary_fuzz_schema": 1,
                        "stage": "corpus",
                        "run_id": run_id,
                        "build_artifact_id": job.build_artifact_id,
                        "build_sha256": job.build_sha256,
                        "build_fingerprint": job.build_fingerprint,
                        "engine": job.engine.value,
                    },
                )
            )
        combined = str(report.get("stdout", "")) + "\n" + str(report.get("stderr", ""))
        if not combined:
            combined = output.stdout + "\n" + output.stderr
        analysis = analyze_binary_crash(combined, max_bytes=limits.max_stack_bytes)
        if analysis.truncated:
            analysis = type(analysis)(truncated=True)
        stack_id = _artifact_id(run_id, "stack")
        if combined:
            produced.append(
                ProducedArtifact(
                    id=stack_id,
                    kind=ArtifactKind.LOG,
                    data=combined.encode(errors="replace")[: limits.max_stack_bytes],
                    summary="Bounded binary fuzzer/crash diagnostics",
                    extension="log",
                    metadata={
                        "binary_fuzz_schema": 1,
                        "stage": "diagnostics",
                        "run_id": run_id,
                        "build_sha256": job.build_sha256,
                        "truncated": analysis.truncated,
                    },
                )
            )
        crash_root = (
            workspace.output_dir / "afl" / "default" / "crashes"
            if job.engine is BinaryFuzzEngine.AFLPLUSPLUS
            else workspace.output_dir / "crashes"
        )
        crash_paths = []
        crash_overflow = False
        if crash_root.is_dir():
            for path in crash_root.iterdir():
                if not path.is_file() or path.is_symlink() or path.name.startswith("README"):
                    continue
                crash_paths.append(path)
                if len(crash_paths) > limits.max_crashes:
                    crash_overflow = True
                    break
            crash_paths = sorted(crash_paths, key=lambda item: item.name)[: limits.max_crashes]
        if crash_overflow:
            output = replace(
                output,
                exit_code=1,
                failure_class=FailureClass.BUDGET,
                stderr=output.stderr
                + "\n[crash limit reached; additional crashes were not collected]",
            )
        crashes: list[BinaryCrash] = []
        for index, path in enumerate(crash_paths):
            data = service.artifacts.read(path, max_bytes=limits.max_input_bytes)
            raw_sha = hashlib.sha256(data).hexdigest()
            raw_id = _artifact_id(run_id, f"crash-{index}-{raw_sha}")
            produced.append(
                ProducedArtifact(
                    id=raw_id,
                    kind=ArtifactKind.FILE,
                    data=data,
                    summary="Raw binary fuzz crash input",
                    extension="bin",
                    metadata={
                        "binary_fuzz_schema": 1,
                        "stage": "crash-raw",
                        "run_id": run_id,
                        "build_artifact_id": job.build_artifact_id,
                        "build_sha256": job.build_sha256,
                    },
                )
            )
            # A shared multi-crash log cannot attribute stack frames to one input.
            typed = analysis if len(crash_paths) == 1 and not crash_overflow else type(analysis)()
            crashes.append(
                BinaryCrash(
                    id="bfc_" + binary_fuzz_fingerprint(run_id, raw_id)[:24],
                    operation_id=job.operation_id,
                    job_id=job.id,
                    build_sha256=job.build_sha256,
                    raw_artifact_id=raw_id,
                    raw_sha256=raw_sha,
                    sanitizer=typed.sanitizer,
                    signal=typed.signal,
                    normalized_frames=typed.normalized_frames,
                    stack_artifact_id=stack_id,
                    group_fingerprint=binary_crash_group(
                        build_sha256=job.build_sha256,
                        sanitizer=typed.sanitizer,
                        signal=typed.signal,
                        normalized_frames=typed.normalized_frames,
                        minimized_sha256=raw_sha,
                    ),
                    discovery_run_id=run_id,
                )
            )
        service.record_crashes(tuple(crashes))
        coverage = coverage.model_copy(update={"crashes": len(crashes)})
        coverage_id = _artifact_id(run_id, "coverage")
        coverage_payload = {
            "binary_fuzz_schema": 1,
            "stage": "coverage",
            "run_id": run_id,
            "job_id": job.id,
            "build_artifact_id": job.build_artifact_id,
            "build_fingerprint": job.build_fingerprint,
            "engine": job.engine.value,
            "coverage": coverage.model_dump(mode="json"),
            "limits": limits.model_dump(mode="json"),
            "corpus_artifact_id": corpus_id if corpus else None,
            "crash_ids": [crash.id for crash in crashes],
            "crash_overflow": crash_overflow,
            "fuzzer_returncode": report.get("returncode"),
            "external_outcome": output.external_outcome,
        }
        produced.append(
            ProducedArtifact(
                id=coverage_id,
                kind=ArtifactKind.COMMAND_OUTPUT,
                data=_json(coverage_payload),
                summary="Binary fuzz coverage and campaign summary",
                extension="json",
                metadata={
                    "binary_fuzz_schema": 1,
                    "stage": "coverage",
                    "run_id": run_id,
                    "job_id": job.id,
                    "build_sha256": job.build_sha256,
                },
            )
        )
        service.artifacts.write_manifest(workspace, coverage_payload)
        campaign_ok = bool(
            output.exit_code == 0
            and not report.get("timed_out")
            and not report.get("quota_exceeded")
            and (report.get("returncode") == 0 or bool(crashes))
        )
        completed = bool(
            not output.timed_out
            and not output.unknown
            and output.failure_class is None
            and campaign_ok
        )
        finished = service.finish(
            job,
            run_id=run_id,
            completed=completed,
            corpus_artifact_id=corpus_id if corpus else None,
            coverage_artifact_id=coverage_id,
            coverage=coverage,
            stop_reason=(
                "crash-limit-reached"
                if crash_overflow
                else (
                    "writable-output-quota"
                    if report.get("quota_exceeded")
                    else ("" if completed else "fuzzer-run-inconclusive")
                )
            ),
            failure_class=output.failure_class,
            external_outcome=output.external_outcome or ExternalOutcome.OBSERVED,
        )
        result = BinaryFuzzResult(
            action="resume" if resumed else "run",
            status=finished.status.value,
            job_id=job.id,
            build_artifact_id=job.build_artifact_id,
            artifact_ids=tuple(item.id for item in produced),
            detail=f"crashes={len(crashes)} corpus={corpus_id if corpus else ''}",
        )
        return replace(
            output,
            stdout=result.model_dump_json() + "\n" + output.stdout,
            artifacts=tuple(produced),
            observations=_crash_observations(tuple(crashes)),
        )

    def _minimize(
        self,
        service: BinaryFuzzService,
        params: dict[str, Any],
        scope: ScopeContract,
        operation_id: str,
        run_id: str,
    ) -> ToolOutput:
        limits = BinaryFuzzLimits.model_validate(params.get("limits", {}))
        crash = service.require_crash(operation_id, str(params.get("crash_id") or ""))
        job = service.require_job(operation_id, crash.job_id)
        if crash.status.value != "discovered":
            raise ToolValidationError("binary crash minimization requires a discovered crash")
        build, build_data = service.artifacts.load_build(operation_id, job.build_artifact_id)
        if crash.build_sha256 != build.sha256:
            raise ToolValidationError("binary crash and build identities do not match")
        _, raw = service.artifacts.load_input(operation_id, crash.raw_artifact_id, seed=True)
        workspace = service.artifacts.create_workspace(operation_id)
        service.schedule_cleanup(run_id, workspace)
        service.artifacts.stage_build(workspace, build, build_data)
        service.artifacts.stage(workspace, "crash", raw)
        outcome = self.runner.run(
            get_profile(self.profile_id),
            workspace.id,
            self.executable,
            [
                "-c",
                _MINIMIZE_DRIVER,
                job.engine.value,
                str(limits.max_seconds),
                str(limits.input_timeout_seconds),
                str(len(build_data) + limits.max_input_bytes + 32 * 1024 * 1024),
            ],
            scope,
            env={"HOME": "/tmp", "TMPDIR": "/tmp"},
            network="none",
            mounts=self._mounts(workspace, executable=True),
            user=self._sandbox_user(),
        )
        output = self._process_output(outcome.result)
        if not output.timed_out and not output.unknown:
            try:
                minimize_report = json.loads(
                    service.artifacts.read(workspace.output_dir / "minimize.json")
                )
            except (json.JSONDecodeError, ToolValidationError):
                minimize_report = {}
            if minimize_report.get("timed_out"):
                output = replace(
                    output,
                    timed_out=True,
                    failure_class=FailureClass.TIMEOUT,
                    external_outcome=ExternalOutcome.UNOBSERVED,
                )
            elif minimize_report.get("quota_exceeded"):
                output = replace(output, failure_class=FailureClass.BUDGET)
        minimized_id = _artifact_id(run_id, "minimized")
        data: bytes | None = None
        if not output.timed_out and not output.unknown and output.exit_code == 0:
            try:
                data = service.artifacts.read(
                    workspace.output_dir / "minimized.bin", max_bytes=limits.max_input_bytes
                )
            except ToolValidationError:
                data = None
        if data is None:
            crash = service.mark_inconclusive(crash, run_id=run_id, minimizing=True)
            service.artifacts.write_manifest(
                workspace,
                {
                    "binary_fuzz_schema": 1,
                    "stage": "minimize",
                    "run_id": run_id,
                    "crash_id": crash.id,
                    "build_artifact_id": build.id,
                    "status": crash.status.value,
                },
            )
            result = BinaryFuzzResult(
                action="minimize",
                status=crash.status.value,
                job_id=job.id,
                crash_id=crash.id,
                detail="minimizer did not retain a typed crashing input",
            )
            return replace(
                output,
                stdout=result.model_dump_json(),
                exit_code=1,
                failure_class=output.failure_class or FailureClass.PARSER,
            )
        sha = hashlib.sha256(data).hexdigest()
        crash = service.mark_minimized(
            crash,
            run_id=run_id,
            minimized_artifact_id=minimized_id,
            minimized_sha256=sha,
        )
        service.artifacts.write_manifest(
            workspace,
            {
                "binary_fuzz_schema": 1,
                "stage": "minimize",
                "run_id": run_id,
                "crash_id": crash.id,
                "build_artifact_id": build.id,
                "minimized_artifact_id": minimized_id,
                "minimized_sha256": sha,
                "group_fingerprint": crash.group_fingerprint,
                "status": crash.status.value,
            },
        )
        artifact = ProducedArtifact(
            id=minimized_id,
            kind=ArtifactKind.FILE,
            data=data,
            summary="Minimized binary crash input",
            extension="bin",
            metadata={
                "binary_fuzz_schema": 1,
                "stage": "crash-minimized",
                "run_id": run_id,
                "crash_id": crash.id,
                "raw_artifact_id": crash.raw_artifact_id,
                "build_sha256": crash.build_sha256,
                "group_fingerprint": crash.group_fingerprint,
            },
        )
        result = BinaryFuzzResult(
            action="minimize",
            status=crash.status.value,
            job_id=job.id,
            crash_id=crash.id,
            primary_crash_id=crash.duplicate_of or crash.id,
            artifact_ids=(minimized_id,),
            detail=f"minimized_sha256={sha} duplicate_of={crash.duplicate_of or ''}",
        )
        return replace(
            output,
            stdout=result.model_dump_json(),
            artifacts=(artifact,),
            observations=_crash_observations((crash,)),
        )

    def _reproduce(
        self,
        service: BinaryFuzzService,
        params: dict[str, Any],
        scope: ScopeContract,
        operation_id: str,
        run_id: str,
    ) -> ToolOutput:
        limits = BinaryFuzzLimits.model_validate(params.get("limits", {}))
        crash = service.require_crash(operation_id, str(params.get("crash_id") or ""))
        job = service.require_job(operation_id, crash.job_id)
        if crash.minimized_artifact_id is None:
            raise ToolValidationError("binary crash reproduction requires successful minimization")
        build, build_data = service.artifacts.load_build(operation_id, job.build_artifact_id)
        if crash.build_sha256 != build.sha256:
            raise ToolValidationError("binary crash and build identities do not match")
        _, minimized = service.artifacts.load_input(
            operation_id, crash.minimized_artifact_id, seed=True
        )
        workspace = service.artifacts.create_workspace(operation_id)
        service.schedule_cleanup(run_id, workspace)
        service.artifacts.stage_build(workspace, build, build_data)
        service.artifacts.stage(workspace, "crash", minimized)
        outcome = self.runner.run(
            get_profile(self.profile_id),
            workspace.id,
            self.executable,
            [
                "-c",
                _REPRODUCE_DRIVER,
                job.engine.value,
                str(limits.input_timeout_seconds),
                str(len(build_data) + limits.max_input_bytes + 32 * 1024 * 1024),
            ],
            scope,
            env={"HOME": "/tmp", "TMPDIR": "/tmp"},
            network="none",
            mounts=self._mounts(workspace, executable=True),
            user=self._sandbox_user(),
        )
        output = self._process_output(outcome.result)
        report: dict[str, Any] = {}
        if not output.timed_out and not output.unknown:
            try:
                report = json.loads(service.artifacts.read(workspace.output_dir / "reproduce.json"))
            except (json.JSONDecodeError, ToolValidationError):
                report = {}
                output = replace(output, failure_class=FailureClass.PARSER)
        if report.get("timed_out"):
            output = replace(
                output,
                timed_out=True,
                failure_class=FailureClass.TIMEOUT,
                external_outcome=ExternalOutcome.UNOBSERVED,
            )
        elif report.get("quota_exceeded"):
            output = replace(output, failure_class=FailureClass.BUDGET)
        typed = analyze_binary_crash(
            str(report.get("stderr", "")) + "\n" + str(report.get("stdout", "")),
            max_bytes=limits.max_stack_bytes,
        )
        signal = str(report.get("signal") or "") or typed.signal
        original_typed = bool(crash.sanitizer or crash.signal)
        observed_typed = bool(typed.sanitizer or signal)
        matching = (
            (crash.sanitizer and typed.sanitizer == crash.sanitizer)
            or (crash.signal and signal == crash.signal)
            or (not original_typed and observed_typed)
        )
        target_failed = report.get("returncode") not in (0, None)
        reproduced = bool(
            matching
            and target_failed
            and not typed.truncated
            and not report.get("timed_out")
            and not report.get("quota_exceeded")
            and not output.timed_out
            and not output.unknown
            and output.exit_code == 0
        )
        clean_exit = bool(
            output.exit_code == 0
            and report.get("returncode") == 0
            and not report.get("timed_out")
            and not typed.truncated
        )
        manifest_id = _artifact_id(run_id, "reproduction")
        if reproduced:
            crash = service.mark_reproduction(
                crash,
                run_id=run_id,
                reproduced=True,
                reproduction_artifact_id=manifest_id,
            )
            status = crash.status
        elif clean_exit:
            crash = service.mark_reproduction(
                crash,
                run_id=run_id,
                reproduced=False,
                reproduction_artifact_id=manifest_id,
            )
            status = crash.status
        else:
            crash = service.mark_inconclusive(crash, run_id=run_id, minimizing=False)
            status = crash.status
        refs = (
            _ref(EvidenceKind.RUN, run_id, EvidenceRole.SOURCE),
            _ref(EvidenceKind.ARTIFACT, manifest_id, EvidenceRole.REPRODUCTION),
            _ref(EvidenceKind.ARTIFACT, str(crash.minimized_artifact_id), EvidenceRole.SUPPORTING),
            _ref(EvidenceKind.ARTIFACT, crash.raw_artifact_id, EvidenceRole.SUPPORTING),
            _ref(EvidenceKind.ARTIFACT, build.id, EvidenceRole.SUPPORTING),
        )
        manifest = {
            "binary_fuzz_schema": 1,
            "stage": "reproduction",
            "run_id": run_id,
            "workspace_id": workspace.id,
            "job_id": job.id,
            "crash_id": crash.id,
            "status": status.value,
            "build_artifact_id": build.id,
            "build_sha256": build.sha256,
            "raw_artifact_id": crash.raw_artifact_id,
            "minimized_artifact_id": crash.minimized_artifact_id,
            "original_sanitizer": crash.sanitizer,
            "observed_sanitizer": typed.sanitizer,
            "original_signal": crash.signal,
            "observed_signal": signal,
            "target_returncode": report.get("returncode"),
            "timed_out": report.get("timed_out"),
            "evidence_refs": list(refs),
            "verification": (
                "candidate only; independent finding validation and impact remain separate"
            ),
        }
        service.artifacts.write_manifest(workspace, manifest)
        artifact = ProducedArtifact(
            id=manifest_id,
            kind=ArtifactKind.COMMAND_OUTPUT,
            data=_json(manifest),
            summary=f"Clean binary crash reproduction: {status.value}",
            extension="json",
            metadata={
                "binary_fuzz_schema": 1,
                "stage": "reproduction",
                "run_id": run_id,
                "crash_id": crash.id,
                "status": status.value,
                "evidence_refs": list(refs),
            },
        )
        result = BinaryFuzzResult(
            action="reproduce",
            status=status.value,
            job_id=job.id,
            crash_id=crash.id,
            primary_crash_id=crash.duplicate_of or crash.id,
            artifact_ids=(manifest_id,),
            evidence_refs=refs,
            detail="clean-workspace; network=none; no weaponization",
        )
        failed = status.value == "inconclusive"
        return replace(
            output,
            stdout=result.model_dump_json(),
            exit_code=1 if failed else output.exit_code,
            failure_class=(
                output.failure_class or FailureClass.PARSER if failed else output.failure_class
            ),
            artifacts=(artifact,),
            observations=_crash_observations((crash,)),
        )

    @staticmethod
    def _sandbox_user() -> str:
        return f"{os.getuid() or 65534}:{os.getgid() or 65534}"

    @staticmethod
    def _mounts(workspace: BinaryFuzzWorkspace, *, executable: bool) -> tuple[SandboxMount, ...]:
        return (
            SandboxMount(workspace.input_dir, "/work/input", True),
            SandboxMount(workspace.output_dir, "/work/output", False, executable=executable),
        )

    def _process_output(self, result: Any) -> ToolOutput:
        stderr = result.stderr
        if self._notice is not None:
            stderr = f"[allowlist] {self._notice}\n{stderr}"
        return ToolOutput(
            stdout=result.stdout,
            stderr=stderr,
            exit_code=result.exit_code if result.exit_code is not None else -1,
            timed_out=result.timed_out,
            unknown=result.cancelled,
            failure_class=FailureClass.TRANSPORT_UNKNOWN if result.cancelled else None,
            external_outcome=(
                ExternalOutcome.UNOBSERVED
                if result.timed_out or result.cancelled
                else ExternalOutcome.OBSERVED
            ),
        )


def _coverage(
    engine: BinaryFuzzEngine, root: Path, report: dict[str, Any]
) -> BinaryCoverageSummary:
    text = str(report.get("stdout", "")) + "\n" + str(report.get("stderr", ""))
    executions = paths = edges = corpus_files = corpus_bytes = hangs = 0
    if engine is BinaryFuzzEngine.LIBFUZZER:
        matches = re.findall(
            r"#(\d+)\s+\S+.*?cov:\s*(\d+)(?:\s+ft:\s*\d+)?\s+corp:\s*(\d+)/(\d+)b",
            text,
        )
        if matches:
            latest = matches[-1]
            executions, edges, corpus_files, corpus_bytes = (int(item) for item in latest)
        paths = corpus_files
    else:
        stats_path = root / "afl" / "default" / "fuzzer_stats"
        stats: dict[str, str] = {}
        if stats_path.is_file():
            for line in stats_path.read_text(errors="replace").splitlines():
                name, separator, value = line.partition(":")
                if separator:
                    stats[name.strip()] = value.strip()
        executions = _int(stats.get("execs_done"))
        paths = _int(stats.get("paths_total"))
        edges = _int(stats.get("edges_found"))
        corpus_files = _int(stats.get("corpus_count")) or paths
        hangs = _int(stats.get("saved_hangs"))
    return BinaryCoverageSummary(
        executions=executions,
        paths=paths,
        coverage_edges=edges,
        corpus_files=corpus_files,
        corpus_bytes=corpus_bytes,
        hangs=hangs,
        duration_seconds=float(report.get("duration_seconds") or 0.0),
    )


def _int(value: str | None) -> int:
    try:
        return max(0, int(value or "0"))
    except ValueError:
        return 0


def _crash_observations(crashes: tuple[BinaryCrash, ...]) -> tuple[ObservationDraft, ...]:
    return tuple(
        ObservationDraft(
            kind=ObservationKind.CANDIDATE,
            value=(
                f"binary_crash={crash.id} job={crash.job_id} status={crash.status.value} "
                f"sanitizer={crash.sanitizer or 'untyped'} signal={crash.signal or 'untyped'} "
                f"raw={crash.raw_artifact_id} minimized={crash.minimized_artifact_id or ''} "
                f"reproduction={crash.reproduction_artifact_id or ''} "
                f"primary={crash.duplicate_of or crash.id}"
            ),
            confidence=0.8 if crash.status.value == "reproduced" else 0.4,
            parser_version=BINARY_FUZZ_VERSION,
        )
        for crash in crashes
    )


__all__ = ["BinaryFuzzTool"]
