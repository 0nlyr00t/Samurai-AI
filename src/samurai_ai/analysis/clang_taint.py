"""Fixed stdlib-only Clang AST driver for the networkless source-analysis sandbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, cast

MAX_AST_BYTES = 16 * 1024 * 1024
MAX_FUNCTIONS = 512
MAX_CANDIDATES = 64
MAX_HUNKS = 256
_FUNCTION_KINDS = frozenset(
    {"FunctionDecl", "CXXMethodDecl", "CXXConstructorDecl", "CXXDestructorDecl"}
)
_CALL_KINDS = frozenset({"CallExpr", "CXXMemberCallExpr"})
_SOURCE_RETURN = {
    "getenv": "environment",
}
_SOURCE_OUTPUT = {
    "read": (1, "read"),
    "recv": (1, "recv"),
    "recvfrom": (1, "recv"),
    "fgets": (0, "read"),
    "gets": (0, "read"),
    "fread": (0, "read"),
}
#: sink -> (rule, required tainted argument indexes)
_SINKS = {
    "strcpy": ("unbounded-copy", (1,)),
    "strcat": ("unbounded-copy", (1,)),
    "sprintf": ("unbounded-copy", (1,)),
    "vsprintf": ("unbounded-copy", (1,)),
    "memcpy": ("tainted-length", (2,)),
    "memmove": ("tainted-length", (2,)),
    "strncpy": ("tainted-length", (2,)),
    "system": ("command-injection", (0,)),
    "popen": ("command-injection", (0,)),
    "execl": ("command-injection", (0,)),
    "execvp": ("command-injection", (0,)),
    "printf": ("format-string", (0,)),
    "fprintf": ("format-string", (1,)),
    "fopen": ("path-traversal", (0,)),
    "open": ("path-traversal", (0,)),
}
_GUARDS = {
    "bounds": ("len", "size", "bounds", "overflow", "limit", "capacity"),
    "null": ("null", "none", "nullptr"),
    "length": ("strlen", "length", "count"),
    "auth": ("auth", "permission", "allowed", "check"),
    "type": ("type", "cast", "convert"),
}
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _location(node: dict[str, Any], inherited: str = "") -> tuple[str, dict[str, Any]]:
    loc = node.get("loc") or {}
    if not isinstance(loc, dict):
        return inherited, {}
    for key in ("expansionLoc", "spellingLoc"):
        value = loc.get(key)
        if isinstance(value, dict):
            loc = value
            break
    file = str(loc.get("file") or inherited)
    return file, loc


def _range(node: dict[str, Any], inherited: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    file, loc = _location(node, inherited)
    source_range = node.get("range") or {}
    begin = source_range.get("begin") or loc
    end = source_range.get("end") or loc

    def normalize(value: dict[str, Any]) -> dict[str, Any]:
        for key in ("expansionLoc", "spellingLoc"):
            if isinstance(value.get(key), dict):
                return cast("dict[str, Any]", value[key])
        return value

    begin = normalize(begin) if isinstance(begin, dict) else {}
    end = normalize(end) if isinstance(end, dict) else {}
    file = str(begin.get("file") or file)
    if isinstance(end, dict) and not end.get("file"):
        end = dict(end, file=file)
    return file, begin, end


def _logical_file(file: str, current: str) -> str:
    if not file:
        return current
    normalized = file.replace("\\", "/")
    marker = "/work/input/src/"
    if marker in normalized:
        return normalized.split(marker, 1)[1]
    if normalized.startswith("src/"):
        return normalized[4:]
    if normalized == current:
        return current
    return ""


def _walk(node: Any, inherited: str = "") -> Iterator[tuple[dict[str, Any], str]]:
    if not isinstance(node, dict):
        return
    file, _ = _location(node, inherited)
    yield node, file
    for child in node.get("inner") or ():
        yield from _walk(child, file)


def _body(node: dict[str, Any]) -> dict[str, Any] | None:
    return next(
        (child for child in node.get("inner") or () if child.get("kind") == "CompoundStmt"),
        None,
    )


def _parameters(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [child for child in node.get("inner") or () if child.get("kind") == "ParmVarDecl"]


def _parse_patch(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    hunks: list[dict[str, Any]] = []
    diagnostics: list[str] = []
    path = ""
    current: dict[str, Any] | None = None

    def incomplete() -> None:
        if current is not None and (current["_old"] or current["_new"]):
            diagnostics.append("patch hunk body does not match its declared counts")

    for line in text.splitlines():
        if line.startswith("diff --git "):
            incomplete()
            path = ""
            current = None
            continue
        match = _HUNK.match(line)
        if match:
            incomplete()
            if not path:
                diagnostics.append("patch hunk has no valid target file")
                current = None
                continue
            start = int(match.group(3))
            new_count = int(match.group(4) or "1")
            current = {
                "path": path,
                "new_start": start,
                "new_end": start + max(new_count, 1) - 1,
                "new_count": new_count,
                "_old": int(match.group(2) or "1"),
                "_new": new_count,
            }
            hunks.append(current)
            continue
        complete = current is None or not (current["_old"] or current["_new"])
        if line.startswith("--- ") and complete:
            current = None
            path = ""
            continue
        if line.startswith("+++ ") and complete:
            current = None
            value = line[4:].split("\t", 1)[0].strip()
            path = value[2:] if value.startswith("b/") else value
            if (
                not path
                or path == "/dev/null"
                or path.startswith("/")
                or ".." in PurePosixPath(path).parts
            ):
                diagnostics.append("patch contains an unsupported path")
                path = ""
            continue
        if current is None:
            continue
        if line == "-- " and not current["_old"] and not current["_new"]:
            current = None
            continue
        if line.startswith("\\"):
            continue
        prefix = line[:1]
        if prefix not in {" ", "+", "-"}:
            if current["_old"] or current["_new"]:
                incomplete()
            current = None
            continue
        if prefix in {" ", "-"}:
            if current["_old"] < 1:
                diagnostics.append("patch hunk exceeds its declared old-side count")
            else:
                current["_old"] -= 1
        if prefix in {" ", "+"}:
            if current["_new"] < 1:
                diagnostics.append("patch hunk exceeds its declared new-side count")
            else:
                current["_new"] -= 1
        if prefix == "+":
            lowered = line[1:].lower()
            guards = set(current.get("added_guards") or ())
            guards.update(
                guard
                for guard, markers in _GUARDS.items()
                if any(marker in lowered for marker in markers)
            )
            current["added_guards"] = sorted(guards)
    incomplete()
    if not hunks and text.strip():
        diagnostics.append("patch contains no supported unified-diff hunks")
    public = [
        {key: value for key, value in hunk.items() if not key.startswith("_")} for hunk in hunks
    ]
    return public, list(dict.fromkeys(diagnostics))[:32]


def _function_range(
    node: dict[str, Any], current_path: str, artifact_id: str, content: bytes
) -> dict[str, Any] | None:
    file, begin, end = _range(node, current_path)
    path = _logical_file(file, current_path)
    if path != current_path or not all(
        isinstance(value, int) for value in (begin.get("offset"), end.get("offset"))
    ):
        return None
    start = begin["offset"]
    stop = end["offset"] + int(end.get("tokLen") or 0)
    if start < 0 or stop < start or stop > len(content):
        return None

    def position(offset: int) -> tuple[int, int]:
        line = content.count(b"\n", 0, offset) + 1
        previous = content.rfind(b"\n", 0, offset)
        return line, offset - previous

    start_line, start_column = position(start)
    end_line, end_column = position(stop)
    return {
        "artifact_id": artifact_id,
        "path": path,
        "start_line": start_line,
        "start_column": start_column,
        "end_line": end_line,
        "end_column": end_column,
        "start_offset": start,
        "end_offset": stop,
    }


def _collect_functions(
    documents: list[tuple[dict[str, Any], dict[str, Any]]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, list[str]],
    list[str],
    dict[tuple[str, str], str],
]:
    functions: dict[str, dict[str, Any]] = {}
    names: dict[str, list[str]] = {}
    diagnostics: list[str] = []
    declarations: dict[tuple[str, str], dict[str, Any]] = {}
    previous: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for ast, source in documents:
        translation_unit = source["path"]
        for node, _inherited in _walk(ast, translation_unit):
            if node.get("kind") not in _FUNCTION_KINDS:
                continue
            declaration_id = str(node.get("id") or "")
            if declaration_id:
                key = (translation_unit, declaration_id)
                declarations[key] = node
                if node.get("previousDecl"):
                    previous.append((key, (translation_unit, str(node["previousDecl"]))))
            if _body(node) is None:
                continue
            source_range = _function_range(
                node, translation_unit, source["artifact_id"], source["_content"]
            )
            name = str(node.get("name") or "")
            if source_range is None or not name:
                diagnostics.append(
                    f"skipped function without a local exact range in {translation_unit}"
                )
                continue
            function_id = (
                "fn_"
                + hashlib.sha256(
                    f"{translation_unit}:{source_range['start_offset']}:{name}".encode()
                ).hexdigest()[:16]
            )
            if function_id not in functions:
                names.setdefault(name, []).append(function_id)
            functions[function_id] = {
                "id": function_id,
                "name": name,
                "range": source_range,
                "node": node,
                "source": source,
                "translation_unit": translation_unit,
            }

    parent: dict[tuple[str, str], tuple[str, str]] = {key: key for key in declarations}

    def find(key: tuple[str, str]) -> tuple[str, str]:
        parent.setdefault(key, key)
        root = key
        while parent[root] != root:
            root = parent[root]
        parent[key] = root
        return root

    for key, earlier in previous:
        left = find(key)
        right = find(earlier)
        if left != right:
            parent[left] = right
    components: dict[tuple[str, str], str | None] = {}
    for function_id, function in functions.items():
        root = find((function["translation_unit"], str(function["node"].get("id") or "")))
        if root in components:
            components[root] = None
        else:
            components[root] = function_id
    aliases: dict[tuple[str, str], str] = {}
    for key in declarations:
        target = components.get(find(key))
        if target is not None:
            aliases[key] = target
    return functions, names, diagnostics[:32], aliases


def _decl_key(node: dict[str, Any]) -> str:
    referenced = node.get("referencedDecl")
    if isinstance(referenced, dict):
        return str(referenced.get("id") or referenced.get("name") or "")
    return str(node.get("id") or node.get("name") or "")


def _direct_function_reference(node: dict[str, Any]) -> tuple[str, str]:
    if node.get("kind") not in _CALL_KINDS or not node.get("inner"):
        return "", ""
    callee = node["inner"][0]
    while callee.get("kind") in {"ParenExpr", "ImplicitCastExpr"} and callee.get("inner"):
        callee = callee["inner"][0]
    if node.get("kind") == "CXXMemberCallExpr":
        if callee.get("kind") != "MemberExpr":
            return "", ""
        return (
            str(callee.get("name") or ""),
            str(callee.get("referencedMemberDecl") or ""),
        )
    referenced = callee.get("referencedDecl")
    if (
        callee.get("kind") != "DeclRefExpr"
        or not isinstance(referenced, dict)
        or referenced.get("kind") not in _FUNCTION_KINDS
    ):
        return "", ""
    return str(referenced.get("name") or ""), str(referenced.get("id") or "")


def _direct_callee(node: dict[str, Any]) -> str:
    name, _ = _direct_function_reference(node)
    if name.startswith("__builtin___") and name.endswith("_chk"):
        return name[len("__builtin___") : -len("_chk")]
    if name.startswith("__builtin_"):
        return name[len("__builtin_") :]
    return name


def _referenced_id(node: dict[str, Any]) -> str:
    return _direct_function_reference(node)[1]


def _resolve_target(
    node: dict[str, Any],
    translation_unit: str,
    functions: dict[str, dict[str, Any]],
    aliases: dict[tuple[str, str], str],
) -> str | None:
    reference = _referenced_id(node)
    if not reference:
        return None
    target = aliases.get((translation_unit, reference))
    if target is None or target not in functions:
        return None
    if functions[target]["node"].get("virtual", False):
        return None
    return target


def _substitute(labels: set[str], function_id: str, arguments: list[set[str]]) -> set[str]:
    result: set[str] = set()
    prefix = f"param:{function_id}:"
    for label in labels:
        if label.startswith(prefix):
            index = int(label.rsplit(":", 1)[1])
            if index < len(arguments):
                result.update(arguments[index])
        elif not label.startswith("param:"):
            result.add(label)
    return result


def _expr_labels(
    node: dict[str, Any] | None,
    state: dict[str, set[str]],
    functions: dict[str, dict[str, Any]],
    aliases: dict[tuple[str, str], str],
    returns: dict[str, set[str]],
    translation_unit: str,
) -> set[str]:
    if not isinstance(node, dict):
        return set()
    kind = str(node.get("kind") or "")
    if kind == "DeclRefExpr":
        return set(state.get(_decl_key(node), set()))
    if kind in {
        "IntegerLiteral",
        "FloatingLiteral",
        "StringLiteral",
        "CharacterLiteral",
        "CXXBoolLiteralExpr",
        "GNUNullExpr",
    }:
        return set()
    if kind == "UnaryExprOrTypeTraitExpr":
        return set()
    if kind in _CALL_KINDS:
        callee = _direct_callee(node)
        arguments = [
            _expr_labels(arg, state, functions, aliases, returns, translation_unit)
            for arg in (node.get("inner") or [])[1:]
        ]
        if callee in _SOURCE_RETURN:
            return {f"source:{_SOURCE_RETURN[callee]}"}
        target = _resolve_target(node, translation_unit, functions, aliases)
        if target is not None:
            return _substitute(returns.get(target, set()), target, arguments)
        if callee in _SINKS or callee in _SOURCE_OUTPUT:
            return set()
        return set()
    labels: set[str] = set()
    for child in node.get("inner") or ():
        labels.update(_expr_labels(child, state, functions, aliases, returns, translation_unit))
    return labels


def _analyze_function(
    function: dict[str, Any],
    functions: dict[str, dict[str, Any]],
    aliases: dict[tuple[str, str], str],
    returns: dict[str, set[str]],
) -> tuple[set[str], list[dict[str, Any]], list[dict[str, Any]]]:
    node = function["node"]
    state: dict[str, set[str]] = {}
    for index, parameter in enumerate(_parameters(node)):
        state[_decl_key(parameter)] = {f"param:{function['id']}:{index}"}
    returned: set[str] = set()
    candidates: list[dict[str, Any]] = []
    call_sites: list[dict[str, Any]] = []
    body = _body(node) or {}
    source = function["source"]
    translation_unit = function["translation_unit"]

    def visit(current: dict[str, Any]) -> None:
        nonlocal returned
        kind = str(current.get("kind") or "")
        if kind == "VarDecl":
            children = current.get("inner") or []
            state[_decl_key(current)] = (
                _expr_labels(children[-1], state, functions, aliases, returns, translation_unit)
                if children
                else set()
            )
        elif kind == "BinaryOperator" and current.get("opcode") in {"=", "+=", "-=", "*=", "/="}:
            children = current.get("inner") or []
            if len(children) == 2 and children[0].get("kind") == "DeclRefExpr":
                labels = _expr_labels(
                    children[1], state, functions, aliases, returns, translation_unit
                )
                if current.get("opcode") != "=":
                    labels.update(
                        _expr_labels(
                            children[0], state, functions, aliases, returns, translation_unit
                        )
                    )
                state[_decl_key(children[0])] = labels
        elif kind == "ReturnStmt":
            children = current.get("inner") or []
            if children:
                returned.update(
                    _expr_labels(children[-1], state, functions, aliases, returns, translation_unit)
                )
        elif kind in _CALL_KINDS:
            callee = _direct_callee(current)
            arguments_ast = (current.get("inner") or [])[1:]
            arguments = [
                _expr_labels(arg, state, functions, aliases, returns, translation_unit)
                for arg in arguments_ast
            ]
            resolved = _resolve_target(current, translation_unit, functions, aliases)
            if resolved is not None:
                call_sites.append({"target": resolved, "arguments": arguments, "name": callee})
            if callee in _SOURCE_OUTPUT:
                index, source_name = _SOURCE_OUTPUT[callee]
                if index < len(arguments_ast):
                    target = arguments_ast[index]
                    for descendant, _ in _walk(target):
                        if descendant.get("kind") == "DeclRefExpr":
                            state[_decl_key(descendant)] = {f"source:{source_name}"}
                            break
            if callee in _SINKS:
                rule, required = _SINKS[callee]
                sink_labels: set[str] = set()
                for index in required:
                    if index < len(arguments):
                        sink_labels.update(arguments[index])
                if sink_labels:
                    source_range = _function_range(
                        current,
                        function["range"]["path"],
                        source["artifact_id"],
                        source["_content"],
                    )
                    if source_range is not None:
                        candidates.append(
                            {
                                "rule_id": rule,
                                "rule_version": 1,
                                "sink": callee,
                                "range": source_range,
                                "function_id": function["id"],
                                "_labels": set(sink_labels),
                            }
                        )
        for child in current.get("inner") or ():
            visit(child)

    visit(body)
    return returned, candidates, call_sites


def _entry_parameters(function: dict[str, Any], explicit: set[str]) -> set[int]:
    count = len(_parameters(function["node"]))
    name = function["name"]
    if name == "main":
        return {1} if count > 1 else set()
    if name == "LLVMFuzzerTestOneInput":
        return set(range(min(2, count)))
    if name in explicit:
        return set(range(count))
    return set()


def _friendly(labels: set[str]) -> tuple[str, ...]:
    values = sorted(
        label.replace("source:", "") for label in labels if not label.startswith("param:")
    )
    if not values and any(label.startswith("param:") for label in labels):
        values = ["function parameter"]
    return tuple(values[:8])


def analyze_documents(
    config: dict[str, Any],
    documents: list[tuple[dict[str, Any], dict[str, Any]]],
    patch_text: str,
) -> dict[str, Any]:
    functions, names, diagnostics, aliases = _collect_functions(documents)
    if len(functions) > MAX_FUNCTIONS:
        raise ValueError("source analysis exceeds its function limit")
    explicit = set(config.get("entrypoints") or ())
    for name in sorted(explicit):
        if name not in names:
            raise ValueError(f"declared entrypoint is not defined: {name}")
    patch_hunks, patch_diagnostics = _parse_patch(patch_text)
    diagnostics.extend(patch_diagnostics)
    if patch_text and patch_diagnostics:
        raise ValueError("patch parsing failed closed")
    returns: dict[str, set[str]] = {key: set() for key in functions}
    final_candidates: list[dict[str, Any]] = []
    final_calls: dict[str, list[dict[str, Any]]] = {}
    for _ in range(8):
        changed = False
        for function_id in sorted(functions):
            new_returns, candidates, calls = _analyze_function(
                functions[function_id], functions, aliases, returns
            )
            if new_returns != returns[function_id]:
                returns[function_id] = new_returns
                changed = True
            final_candidates = [c for c in final_candidates if c["function_id"] != function_id]
            final_candidates.extend(candidates)
            final_calls[function_id] = calls
        if not changed:
            break

    for function in functions.values():
        start = function["range"]["start_line"]
        end = function["range"]["end_line"]
        function["patch_hunks"] = [
            hunk
            for hunk in patch_hunks
            if hunk["new_count"] > 0
            and hunk["path"] == function["range"]["path"]
            and hunk["new_start"] <= end
            and hunk["new_end"] >= start
        ]
        function["changed"] = bool(function["patch_hunks"])
        function["entrypoint"] = (
            function["name"] in {"main", "LLVMFuzzerTestOneInput"} or function["name"] in explicit
        )

    queue: deque[tuple[str, set[int], tuple[str, ...], bool]] = deque()
    contexts: dict[tuple[str, tuple[int, ...], bool], tuple[str, ...]] = {}
    for function_id in sorted(functions):
        function = functions[function_id]
        if function["entrypoint"]:
            parameters = _entry_parameters(function, explicit)
            queue.append((function_id, parameters, (function_id,), function["changed"]))
            contexts[(function_id, tuple(sorted(parameters)), function["changed"])] = (function_id,)
    reachable: dict[str, tuple[set[str], tuple[str, ...], bool]] = {}
    visits = 0
    while queue and visits <= MAX_FUNCTIONS * 8:
        function_id, tainted_parameters, path, changed_context = queue.popleft()
        visits += 1
        function = functions[function_id]
        for candidate in final_candidates:
            if candidate["function_id"] != function_id:
                continue
            labels = set()
            for label in candidate["_labels"]:
                if label.startswith(f"param:{function_id}:"):
                    index = int(label.rsplit(":", 1)[1])
                    if index in tainted_parameters:
                        labels.add(f"source:entry-{function['name']}")
                elif not label.startswith("param:"):
                    labels.add(label)
            if labels:
                previous = reachable.get(candidate_identity(candidate, config))
                if (
                    previous is None
                    or (changed_context and not previous[2])
                    or (changed_context == previous[2] and len(path) < len(previous[1]))
                ):
                    reachable[candidate_identity(candidate, config)] = (
                        labels,
                        path,
                        changed_context,
                    )
        for call in final_calls.get(function_id, []):
            target = call["target"]
            if target in path:
                continue
            tainted: set[int] = set()
            for index, labels in enumerate(call["arguments"]):
                actual = set()
                for label in labels:
                    if label.startswith(f"param:{function_id}:"):
                        parameter = int(label.rsplit(":", 1)[1])
                        if parameter in tainted_parameters:
                            actual.add(f"source:entry-{function['name']}")
                    elif not label.startswith("param:"):
                        actual.add(label)
                if actual:
                    tainted.add(index)
            next_changed = changed_context or functions[target]["changed"]
            key = (target, tuple(sorted(tainted)), next_changed)
            next_path = (*path, target)
            if key not in contexts:
                contexts[key] = next_path
                queue.append((target, tainted, next_path, next_changed))

    output_candidates: list[dict[str, Any]] = []
    output_hypotheses: list[dict[str, Any]] = []
    for candidate in sorted(
        final_candidates,
        key=lambda item: (
            item["range"]["path"],
            item["range"]["start_offset"],
            item["rule_id"],
            item["sink"],
        ),
    ):
        identity = candidate_identity(candidate, config)
        match = reachable.get(identity)
        path = match[1] if match else ()
        changed_path = [functions[item] for item in path if functions[item]["changed"]]
        reachable_status = bool(match and match[2] and changed_path and patch_hunks)
        status = "reachable_candidate" if reachable_status else "static_candidate"
        labels = match[0] if match else candidate["_labels"]
        source_kind = _friendly(labels)[0] if _friendly(labels) else "unknown"
        hunks: dict[str, dict[str, Any]] = {}
        for function in changed_path:
            for hunk in function["patch_hunks"]:
                hunk_key = f"{hunk['path']}:{hunk['new_start']}:{hunk['new_end']}"
                hunks[hunk_key] = hunk
        output = {
            "id": identity,
            "rule_id": candidate["rule_id"],
            "rule_version": 1,
            "status": status,
            "confidence": 0.65 if reachable_status else 0.35,
            "sink": candidate["sink"],
            "source_kind": source_kind,
            "range": candidate["range"],
            "function_id": candidate["function_id"],
            "taint_path": _friendly(labels),
            "call_path": [functions[item]["name"] for item in path],
            "patch_hunks": sorted(
                hunks.values(), key=lambda item: (item["path"], item["new_start"])
            ),
        }
        output_candidates.append(output)
        tool = (
            "binary.fuzz"
            if candidate["rule_id"] in {"unbounded-copy", "tainted-length"}
            else "exploit.run"
        )
        output_hypotheses.append(
            {
                "candidate_id": identity,
                "kind": "local_reproduction",
                "title": (
                    f"Test {candidate['rule_id']} at "
                    f"{candidate['range']['path']}:{candidate['range']['start_line']}"
                ),
                "next_test": (
                    f"Use a separately reviewed governed {tool} input to test this "
                    "exact source range; static analysis supplies no exploit."
                ),
                "stop_condition": (
                    "Stop after independently resolved proof, a falsifying clean "
                    "run, or the explicit reproduction budget is exhausted."
                ),
                "expected_evidence": ["run", "artifact"],
                "required_tools": [tool],
            }
        )
    truncated = len(output_candidates) > MAX_CANDIDATES or len(patch_hunks) > MAX_HUNKS
    if truncated:
        output_candidates = []
        output_hypotheses = []
        diagnostics.append("analysis result was truncated; candidates suppressed")
    function_output = []
    for function_id in sorted(functions):
        function = functions[function_id]
        calls = sorted({call["target"] for call in final_calls.get(function_id, [])})
        function_output.append(
            {
                "id": function_id,
                "name": function["name"],
                "range": function["range"],
                "entrypoint": function["entrypoint"],
                "changed": function["changed"],
                "calls": calls,
            }
        )
    return {
        "schema_version": 1,
        "language": config["language"],
        "parser": "clang-ast-json-v1",
        "semantic_rules": "c-taint-v1",
        "fingerprint": config["fingerprint"],
        "sources": config["sources"],
        "patch_artifact_id": config.get("patch_artifact_id"),
        "patch_sha256": config.get("patch_sha256"),
        "entrypoints": sorted(explicit),
        "functions": function_output,
        "patch_hunks": patch_hunks[:MAX_HUNKS],
        "candidates": output_candidates,
        "hypotheses": output_hypotheses,
        "diagnostics": diagnostics[:32],
        "truncated": truncated,
    }


def candidate_identity(candidate: dict[str, Any], config: dict[str, Any]) -> str:
    value = (
        f"{config['fingerprint']}:{candidate['rule_id']}:{candidate['function_id']}:"
        f"{candidate['range']['start_offset']}:{candidate['sink']}"
    )
    return "sc_" + hashlib.sha256(value.encode()).hexdigest()[:24]


def _run_clang(argv: list[str], output: Path) -> subprocess.CompletedProcess[str]:
    with output.open("w") as stdout:
        process = subprocess.Popen(
            argv,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        timed_out = False
        oversized = False
        deadline = time.monotonic() + 60
        while process.poll() is None:
            if output.stat().st_size > MAX_AST_BYTES:
                oversized = True
                os.killpg(process.pid, signal.SIGKILL)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                os.killpg(process.pid, signal.SIGKILL)
                break
            time.sleep(0.02)
        _, stderr = process.communicate(timeout=5)
    if oversized or output.stat().st_size > MAX_AST_BYTES:
        raise ValueError("Clang AST output exceeds its size limit")
    if timed_out:
        raise TimeoutError("Clang AST generation timed out")
    return subprocess.CompletedProcess(argv, process.returncode, "", stderr[-65536:])


def main() -> None:
    root = Path("/work/input")
    output_root = Path("/work/output")
    config = json.loads((root / "config.json").read_text())
    compiler = "clang++" if config["language"] == "cpp" else "clang"
    clang_language = "c++" if config["language"] == "cpp" else "c"
    standard = "c++17" if config["language"] == "cpp" else "c11"
    documents = []
    try:
        for index, source in enumerate(config["sources"]):
            path = root / "src" / source["path"]
            ast_path = output_root / f"ast{index:02d}.json"
            done = _run_clang(
                [
                    compiler,
                    "-x",
                    clang_language,
                    "-std=" + standard,
                    "-fsyntax-only",
                    "-ferror-limit=10",
                    "-fno-color-diagnostics",
                    "-Xclang",
                    "-ast-dump=json",
                    str(path),
                ],
                ast_path,
            )
            if done.returncode != 0:
                raise ValueError("Clang rejected the translation unit")
            with ast_path.open() as handle:
                parsed = json.load(handle)
            analyzed_source = dict(source, _content=path.read_bytes())
            documents.append((parsed, analyzed_source))
            ast_path.unlink()
        patch_text = ""
        if config.get("patch_artifact_id"):
            patch_text = (root / "patch.diff").read_text()
        result = analyze_documents(config, documents, patch_text)
    except (OSError, ValueError, TimeoutError, json.JSONDecodeError) as exc:
        result = {
            "schema_version": 1,
            "language": config["language"],
            "parser": "clang-ast-json-v1",
            "semantic_rules": "c-taint-v1",
            "fingerprint": config["fingerprint"],
            "sources": config["sources"],
            "patch_artifact_id": config.get("patch_artifact_id"),
            "patch_sha256": config.get("patch_sha256"),
            "entrypoints": sorted(set(config.get("entrypoints") or ())),
            "functions": [],
            "patch_hunks": [],
            "candidates": [],
            "hypotheses": [],
            "diagnostics": [str(exc)[:200]],
            "truncated": True,
        }
        (output_root / "result.json").write_text(json.dumps(result, sort_keys=True))
        raise SystemExit(4) from exc
    (output_root / "result.json").write_text(json.dumps(result, sort_keys=True))
    print(
        json.dumps(
            {
                "functions": len(result["functions"]),
                "candidates": len(result["candidates"]),
                "reachable": sum(
                    c["status"] == "reachable_candidate" for c in result["candidates"]
                ),
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
