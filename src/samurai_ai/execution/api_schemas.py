"""Bounded, deterministic OpenAPI/GraphQL parameter extraction for fuzz plans."""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

from samurai_ai.domain.execution import ToolValidationError
from samurai_ai.domain.fuzzing import FuzzParameter, ParameterLocation
from samurai_ai.domain.web import RequestTemplate

_MAX_SCHEMA_BYTES = 1_048_576
_MAX_PARAMETERS = 64
_GRAPHQL_OPERATION = re.compile(r"\b(query|mutation|subscription)\b", re.IGNORECASE)
_GRAPHQL_VARIABLE = re.compile(
    r"\$(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?P<type>[A-Za-z_][A-Za-z0-9_![\]]*)"
)
_HEADER_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


def extract_parameters(
    template: RequestTemplate,
    *,
    openapi: dict[str, Any] | None = None,
    graphql_schema: dict[str, Any] | None = None,
    schema_artifact_id: str = "",
) -> tuple[FuzzParameter, ...]:
    """Return only parameters supported by the saved request or supplied schema."""
    body = _json_body(template.body) if template.body else None
    if isinstance(body, dict) and isinstance(body.get("query"), str):
        if openapi is not None:
            raise ToolValidationError("OpenAPI artifact does not match a GraphQL request template")
        return _graphql_parameters(template, body, graphql_schema, schema_artifact_id)
    if graphql_schema is not None:
        raise ToolValidationError("GraphQL schema does not match a non-GraphQL request template")
    if openapi is not None:
        return _openapi_parameters(template, openapi, schema_artifact_id)
    return _template_parameters(template, body)


def parse_schema_artifact(data: bytes, *, kind: str) -> dict[str, Any]:
    if len(data) > _MAX_SCHEMA_BYTES:
        raise ToolValidationError("API schema artifact exceeds the 1 MiB limit")
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolValidationError("API schema artifact must be bounded JSON") from exc
    if not isinstance(value, dict):
        raise ToolValidationError("API schema artifact root must be an object")
    if kind == "openapi":
        version = value.get("openapi")
        if not isinstance(version, str) or not version.startswith("3."):
            raise ToolValidationError("only OpenAPI 3 JSON artifacts are supported")
        if not isinstance(value.get("paths"), dict):
            raise ToolValidationError("OpenAPI artifact has no paths object")
    elif kind == "graphql":
        schema = value.get("data", value)
        if not isinstance(schema, dict) or not isinstance(schema.get("__schema"), dict):
            raise ToolValidationError("GraphQL artifact must contain an introspection __schema")
    else:
        raise ToolValidationError("unsupported API schema kind")
    return value


def parse_custom_seeds(data: bytes) -> tuple[str, ...]:
    if len(data) > 65536:
        raise ToolValidationError("fuzz seed artifact exceeds the 64 KiB limit")
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolValidationError("fuzz seed artifact must be a JSON string array") from exc
    if not isinstance(value, list) or not value or len(value) > 64:
        raise ToolValidationError("fuzz seed artifact must contain 1..64 strings")
    if any(not isinstance(item, str) or len(item) > 512 for item in value):
        raise ToolValidationError("fuzz seed values must be bounded strings")
    return tuple(value)


def _template_parameters(template: RequestTemplate, body: Any) -> tuple[FuzzParameter, ...]:
    parameters: list[FuzzParameter] = []
    parsed = urllib.parse.urlsplit(template.url)
    for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if _NAME_SAFE(name):
            parameters.append(_parameter(name, ParameterLocation.QUERY, value))
    for name in re.findall(r"\{([A-Za-z0-9_.-]+)\}", parsed.path):
        if _NAME_SAFE(name):
            parameters.append(
                FuzzParameter(
                    name=name,
                    location=ParameterLocation.PATH,
                    path_template=parsed.path,
                    provenance=("template:path-v1",),
                )
            )
    for name, value in template.headers.items():
        if _HEADER_SAFE.fullmatch(name) and name.casefold().startswith("x-"):
            parameters.append(
                _parameter(name, ParameterLocation.HEADER, value, "template:header-v1")
            )
    if isinstance(body, dict):
        for name, value in body.items():
            if _NAME_SAFE(name) and _primitive(value):
                parameters.append(
                    _parameter(name, ParameterLocation.BODY, value, "template:json-body-v1")
                )
    return _bounded(parameters)


def _openapi_parameters(
    template: RequestTemplate, schema: dict[str, Any], artifact_id: str
) -> tuple[FuzzParameter, ...]:
    parsed = urllib.parse.urlsplit(template.url)
    match = _match_openapi_path(schema["paths"], parsed.path)
    if match is None:
        raise ToolValidationError("OpenAPI schema has no path matching the saved request")
    path_template, path_item = match
    operation = path_item.get(template.method.casefold())
    if not isinstance(operation, dict):
        raise ToolValidationError("OpenAPI schema has no operation matching the saved method")
    declarations = [path_item.get("parameters", []), operation.get("parameters", [])]
    original_query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    body = _json_body(template.body) if template.body else {}
    parameters: list[FuzzParameter] = []
    provenance = (f"openapi:{artifact_id}:{path_template}",)
    for declaration_group in declarations:
        if not isinstance(declaration_group, list):
            raise ToolValidationError("OpenAPI parameters must be an array")
        for declaration in declaration_group:
            if not isinstance(declaration, dict) or "$ref" in declaration:
                raise ToolValidationError("OpenAPI parameter references are not supported")
            name = declaration.get("name")
            location = declaration.get("in")
            if location not in ("query", "path", "header") or not isinstance(name, str):
                continue
            if not _NAME_SAFE(name):
                raise ToolValidationError("OpenAPI parameter name is outside the closed alphabet")
            parameter_schema = declaration.get("schema", {})
            if not isinstance(parameter_schema, dict):
                raise ToolValidationError("OpenAPI parameter schema must be an object")
            original = _original_parameter(
                name,
                location,
                original_query,
                template.headers,
                path_template,
                parsed.path,
                parameter_schema,
            )
            parameters.append(
                FuzzParameter(
                    name=name,
                    location=ParameterLocation(location),
                    schema_type=_schema_type(parameter_schema),
                    original_value=original,
                    path_template=path_template if location == "path" else "",
                    provenance=provenance,
                )
            )
    request_body = operation.get("requestBody")
    if request_body is not None:
        if not isinstance(request_body, dict):
            raise ToolValidationError("OpenAPI requestBody must be an object")
        content = request_body.get("content", {})
        media = content.get("application/json") if isinstance(content, dict) else None
        body_schema = media.get("schema") if isinstance(media, dict) else None
        properties = body_schema.get("properties") if isinstance(body_schema, dict) else None
        if properties is not None:
            if not isinstance(properties, dict) or not isinstance(body, dict):
                raise ToolValidationError("OpenAPI JSON body does not match the saved request")
            for name, property_schema in properties.items():
                if not isinstance(property_schema, dict) or "$ref" in property_schema:
                    raise ToolValidationError("OpenAPI body references are not supported")
                if not _NAME_SAFE(name):
                    raise ToolValidationError(
                        "OpenAPI body property is outside the closed alphabet"
                    )
                value = body.get(name, property_schema.get("default", ""))
                if not _primitive(value):
                    continue
                parameters.append(
                    FuzzParameter(
                        name=name,
                        location=ParameterLocation.BODY,
                        schema_type=_schema_type(property_schema),
                        original_value=_string(value),
                        pointer=f"/{name}",
                        provenance=provenance,
                    )
                )
    if not parameters:
        raise ToolValidationError("matching OpenAPI operation exposes no supported parameters")
    return _bounded(parameters)


def _graphql_parameters(
    template: RequestTemplate,
    body: dict[str, Any],
    schema: dict[str, Any] | None,
    artifact_id: str,
) -> tuple[FuzzParameter, ...]:
    query = str(body["query"])
    operations = _GRAPHQL_OPERATION.findall(query)
    if any(operation.casefold() in ("mutation", "subscription") for operation in operations):
        raise ToolValidationError("GraphQL mutation/subscription fuzzing is denied")
    if not operations and not query.lstrip().startswith("{"):
        raise ToolValidationError("GraphQL query operation could not be parsed")
    variables = body.get("variables", {})
    if not isinstance(variables, dict):
        raise ToolValidationError("GraphQL variables must be an object")
    definitions = list(_GRAPHQL_VARIABLE.finditer(query))
    if not definitions:
        raise ToolValidationError("GraphQL query exposes no typed variables")
    allowed_arguments = _graphql_query_arguments(schema) if schema is not None else None
    parameters: list[FuzzParameter] = []
    for definition in definitions:
        name = definition.group("name")
        if allowed_arguments is not None and name not in allowed_arguments:
            raise ToolValidationError("GraphQL variable is absent from the introspection schema")
        schema_type = _graphql_scalar(definition.group("type"))
        parameters.append(
            FuzzParameter(
                name=name,
                location=ParameterLocation.GRAPHQL_VARIABLE,
                schema_type=schema_type,
                original_value=_string(variables.get(name, "")),
                pointer=f"/variables/{name}",
                provenance=(
                    (f"graphql-introspection:{artifact_id}",)
                    if schema is not None
                    else ("graphql-query-v1",)
                ),
            )
        )
    return _bounded(parameters)


def _graphql_query_arguments(schema: dict[str, Any] | None) -> set[str]:
    if schema is None:
        return set()
    root = schema.get("data", schema)
    introspection = root.get("__schema") if isinstance(root, dict) else None
    if not isinstance(introspection, dict):
        raise ToolValidationError("GraphQL introspection __schema is missing")
    query_type = introspection.get("queryType")
    types = introspection.get("types")
    if not isinstance(query_type, dict) or not isinstance(types, list):
        raise ToolValidationError("GraphQL introspection queryType/types are missing")
    query_name = query_type.get("name")
    query = next(
        (item for item in types if isinstance(item, dict) and item.get("name") == query_name),
        None,
    )
    fields = query.get("fields") if isinstance(query, dict) else None
    if not isinstance(fields, list):
        raise ToolValidationError("GraphQL query fields are missing")
    return {
        str(argument["name"])
        for field in fields
        if isinstance(field, dict) and isinstance(field.get("args"), list)
        for argument in field["args"]
        if isinstance(argument, dict) and isinstance(argument.get("name"), str)
    }


def _match_openapi_path(
    paths: dict[str, Any], concrete_path: str
) -> tuple[str, dict[str, Any]] | None:
    for template, item in paths.items():
        if not isinstance(template, str) or not isinstance(item, dict):
            continue
        expected = template.strip("/").split("/")
        actual = concrete_path.strip("/").split("/")
        if len(expected) != len(actual):
            continue
        if all(
            (part.startswith("{") and part.endswith("}")) or part == value
            for part, value in zip(expected, actual, strict=True)
        ):
            return template, item
    return None


def _original_parameter(
    name: str,
    location: str,
    query: dict[str, str],
    headers: dict[str, str],
    path_template: str,
    concrete_path: str,
    schema: dict[str, Any],
) -> str:
    if location == "query":
        return query.get(name, _string(schema.get("default", "")))
    if location == "header":
        return next(
            (value for key, value in headers.items() if key.casefold() == name.casefold()), ""
        )
    expected = path_template.strip("/").split("/")
    actual = concrete_path.strip("/").split("/")
    marker = "{" + name + "}"
    if marker in expected:
        return urllib.parse.unquote(actual[expected.index(marker)])
    return ""


def _parameter(
    name: str,
    location: ParameterLocation,
    value: Any,
    provenance: str = "template:query-v1",
) -> FuzzParameter:
    return FuzzParameter(
        name=name,
        location=location,
        original_value=_string(value),
        schema_type=_value_type(value),
        pointer=f"/{name}" if location is ParameterLocation.BODY else "",
        provenance=(provenance,),
    )


def _schema_type(schema: dict[str, Any]) -> str:
    value = schema.get("type", "string")
    return value if value in ("string", "integer", "number", "boolean") else "string"


def _graphql_scalar(value: str) -> str:
    name = value.replace("!", "").replace("[", "").replace("]", "")
    return {"Int": "integer", "Float": "number", "Boolean": "boolean"}.get(name, "string")


def _value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


def _json_body(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ToolValidationError("fuzzing request body must be valid JSON") from exc


def _primitive(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _bounded(parameters: list[FuzzParameter]) -> tuple[FuzzParameter, ...]:
    unique = {parameter.key: parameter for parameter in parameters}
    if not unique:
        raise ToolValidationError("saved request exposes no supported typed parameters")
    if len(unique) > _MAX_PARAMETERS:
        raise ToolValidationError("fuzz campaign exceeds the 64 parameter limit")
    return tuple(unique[key] for key in sorted(unique))


def _NAME_SAFE(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name))


__all__ = ["extract_parameters", "parse_custom_seeds", "parse_schema_artifact"]
