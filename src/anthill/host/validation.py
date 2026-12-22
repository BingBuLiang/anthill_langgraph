"""Safe, bounded projection of structured proposal validation errors."""

import re
from typing import Any

from pydantic import JsonValue, ValidationError

_SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,48}$")
_SAFE_TAG_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,48}$")
_VALUE_DETAILS = {"diagnosis_terminal_kind"}
_CUSTOM_PREFIXES = (
    "diagnosis_",
    "evidence_",
    "verification_",
    "scoping_",
    "addressing_",
    "topology_",
)


def schema_vocabulary(schema: JsonValue) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    values: set[str] = set()

    def visit(obj: JsonValue) -> None:
        if isinstance(obj, list):
            for item in obj:
                visit(item)
        elif isinstance(obj, dict):
            if isinstance(properties := obj.get("properties"), dict):
                names.update(properties)
            if isinstance(literal := obj.get("const"), str):
                values.add(literal)
            if isinstance(enums := obj.get("enum"), list):
                values.update(item for item in enums if isinstance(item, str))
            for item in obj.values():
                visit(item)

    visit(schema)
    return names, values


def _field_metadata(schema, loc):
    """Follow the Pydantic location once. Keep the selected discriminated branch."""
    if not isinstance(schema, dict):
        return (), (), None, {}
    definitions = schema.get("$defs", {})

    def variants(node):
        if not isinstance(node, dict):
            return
        if "$ref" in node:
            node = definitions.get(node["$ref"].removeprefix("#/$defs/"), {})
        yield node
        for option in (*node.get("anyOf", ()), *node.get("oneOf", ())):
            if isinstance(option, dict):
                ref = option.get("$ref")
                yield definitions.get(ref.removeprefix("#/$defs/"), {}) if ref else option

    node, branch = schema, None
    parent = tuple(variants(node))
    for segment in loc:
        parent = tuple(variants(node))
        node = {}
        for candidate in parent:
            disc = candidate.get("discriminator", {})
            if isinstance(segment, int) and "items" in candidate:
                node = candidate["items"]
                break
            if segment in disc.get("mapping", {}):
                branch = branch or segment
                node = {"$ref": disc["mapping"][segment]}
                break
            if segment in candidate.get("properties", {}):
                node = candidate["properties"][segment]
                break
    allowed = sorted({key for obj in parent for key in obj.get("properties", {})})
    required = sorted({key for obj in parent for key in obj.get("required", ())})
    disc = next((obj["discriminator"] for obj in variants(node) if "discriminator" in obj), {})
    return allowed, required, branch, disc


def _safe_value_error_message(issue: dict, path: str) -> str:
    context = issue.get("ctx") or {}
    err = context.get("error")
    err_text = str(err) if err is not None else str(issue.get("msg", ""))
    # Strip Pydantic's generic "Value error, " prefix while keeping only bounded static text.
    err_text = err_text.removeprefix("Value error, ")
    if err_text and len(err_text) <= 180 and "\n" not in err_text:
        return f"Constraint failed at '{path or '$'}': {err_text}."
    return f"'{path or '$'}' violated a schema validation constraint; check field combinations and required values."


def report_paths(targets):
    """Expose only bounded version references, otherwise use input order."""
    return {
        target: f'reports["{target}"]'
        if re.fullmatch(r"(?:hyp|claim):[a-zA-Z0-9_.-]{1,80}@[1-9][0-9]{0,9}", target)
        else f"reports[entry {position}]"
        for position, target in enumerate(targets, 1)
    }


_PARAMETER_MARKUP = re.compile(
    r'<｜｜DSML｜｜\s+parameter\s+name="[^"\r\n]{1,160}"\s+string="(?:true|false)"\s*>'
)


def protocol_issue(arguments, schema):
    """Explain a rejected proposal without echoing untrusted keys or parsing embedded data."""
    names, _ = schema_vocabulary(schema)
    pending = [(arguments, "")]
    while pending:
        value, path = pending.pop()
        if isinstance(value, dict):
            for key in sorted(value, reverse=True):
                item = value[key]
                label = key if key in names else "<field>"
                pending.append((item, (f"{path}.{label}" if path else label)[:160]))
        elif isinstance(value, list):
            pending.extend((value[i], f"{path}[{i}]"[:160]) for i in reversed(range(len(value))))
        elif isinstance(value, str) and _PARAMETER_MARKUP.search(value):
            return {
                **schema_issue("tool_protocol_leakage", path or "$",
                               "Tool parameter markup was embedded in this value. "
                               "Malformed arguments are omitted from history. Rebuild the call "
                               "from the tool schema, supplying each parameter separately."),
                "stage": "TOOL_ARGUMENT_VALIDATION",
                "constraint": "argument_structure",
            }
    return None


def validation_detail(
    exc: ValidationError, schema: JsonValue = None, *, redact_unknown: bool = False,
    report_targets=(),
) -> tuple[dict[str, JsonValue], ...]:
    entries = report_paths(report_targets)
    names, literals = schema_vocabulary(schema)
    public_labels = names | literals
    details: list[dict[str, JsonValue]] = []
    errors = exc.errors(include_url=False)
    for issue in errors:
        error_type = issue["type"]
        context = issue.get("ctx") or {}
        loc = issue["loc"]
        minimum = context.get("min_length")
        actual = issue.get("input")
        if (error_type == "too_short" and isinstance(actual, (list, tuple))
                and isinstance(minimum, int) and len(actual) >= minimum
                and any(isinstance(child["loc"], tuple) and len(child["loc"]) > len(loc)
                        and child["loc"][:len(loc)] == loc for child in errors)):
            # Pydantic counts only the valid items for some bounded tuples.
            # Report the invalid item, not a fictitious shortage of supplied items.
            continue
        path = ""
        extra_field: str | None = None
        for index, item in enumerate(loc):
            if index == 1 and loc[0] == "reports" and item in entries:
                path = entries[item]
            elif isinstance(item, int):
                path += f"[{item}]"
            else:
                if error_type == "extra_forbidden" and index == len(loc) - 1:
                    safe_identifier = bool(_SAFE_KEY_RE.fullmatch(item))
                    extra_field = item if (item in names or safe_identifier) else None
                    name = extra_field or "<extra>"
                elif public_labels:
                    if redact_unknown and item not in public_labels:
                        continue
                    name = item if item in public_labels else "<field>"
                else:
                    name = item if _SAFE_KEY_RE.fullmatch(item) else "<field>"
                path = f"{path}.{name}" if path else name
        if error_type.startswith(_CUSTOM_PREFIXES) and "field" in context:
            field = context["field"]
            path = f"{path}.{field}" if path else str(field)

        parent_path = path.rsplit(".", 1)[0] if "." in path else "$"
        if error_type in {"extra_forbidden", "missing", "union_tag_invalid", "union_tag_not_found"}:
            allowed, required, branch_tag, discriminator = _field_metadata(schema, loc)
        constraint = error_type
        if error_type in {"union_tag_invalid", "union_tag_not_found"}:
            disc_prop = discriminator.get("propertyName")
            allowed_tags = sorted(discriminator.get("mapping", {}))
            if disc_prop and not path.endswith(f".{disc_prop}"):
                path = f"{path}.{disc_prop}" if path else disc_prop
            raw_tag = context.get("tag")
            safe_tag = (
                raw_tag
                if isinstance(raw_tag, str)
                and ((not redact_unknown and _SAFE_TAG_RE.fullmatch(raw_tag)) or raw_tag in allowed_tags)
                else None
            )
            tag_note = f"Invalid type '{safe_tag}'. " if safe_tag else ""
            if allowed_tags:
                message = f"{tag_note}Allowed types for {path}: {', '.join(allowed_tags)}."
            elif isinstance(expected := context.get("expected_tags"), str):
                message = f"{tag_note}Allowed types: {expected}."
            else:
                message = f"{tag_note}Use a valid discriminator value declared by the output schema."
        elif error_type == "extra_forbidden":
            allowed_note = (
                f" Allowed fields on {parent_path}: {', '.join(allowed[:20])}."
                if allowed else ""
            )
            branch_note = f" (for '{branch_tag}')" if branch_tag else ""
            message = (
                f"Remove undeclared field '{extra_field}' from '{parent_path}'{branch_note}.{allowed_note}"
                if extra_field
                else f"Remove undeclared fields from '{parent_path}'{branch_note}.{allowed_note}"
            )
        elif error_type == "missing":
            branch_note = f" for '{branch_tag}'" if branch_tag else ""
            req_note = f" Required fields: {', '.join(required)}." if required else ""
            message = f"Supply missing required field '{path}'{branch_note}.{req_note}"
        elif error_type == "int_type":
            field = schema.get("properties", {}).get(path, {}) if isinstance(schema, dict) else {}
            message = "Supply an integer."
            if "minimum" in field and "maximum" in field:
                message = f"Supply an integer from {field['minimum']} to {field['maximum']} inclusive."
        elif error_type in {"list_type", "tuple_type"}:
            error_type = constraint = "array_required"
            message = "Supply a JSON array."
        elif error_type == "string_type" or (
            error_type == "string_too_short" and context.get("min_length") == 1
        ):
            message = "Supply a non-empty string." if error_type == "string_too_short" else "Supply a string."
        elif error_type == "string_pattern_mismatch":
            pattern = context.get("pattern", "")
            message = {
                "^O[1-9][0-9]*$": "Use an observation ID such as O1.",
                "^E[1-9][0-9]*$": "Use an evidence ID such as E1.",
                "^R[1-9][0-9]*$": "Use a saved Result ID such as R1.",
                "^rel:[1-9][0-9]*$": "Use a delivered relation ID such as rel:1.",
                "^m:": "Use a delivered report ID such as m:abc.",
                "^hyp:": "Use a delivered hypothesis version such as H1@1.",
                "^claim:": "Use a delivered claim version such as C1@1.",
                r"\S": "Supply a non-blank string.",
            }.get(pattern, "Use the format declared for this field.")
            if "claim:" in pattern and "E[" in pattern:
                message = "Use authorized evidence (E1) or a delivered grounded claim version (C1@1)."
        elif error_type in {"literal_error", "enum"} and isinstance(expected := context.get("expected"), str):
            message = f"Use one of the allowed values for '{path}': {expected}."
        elif error_type in {"greater_than_equal", "less_than_equal", "greater_than", "less_than"}:
            bound, direction = {
                "greater_than_equal": ("ge", "at least"), "less_than_equal": ("le", "at most"),
                "greater_than": ("gt", "greater than"), "less_than": ("lt", "less than"),
            }[error_type]
            limit = context.get(bound)
            constraint = f"{bound}={limit}"
            message = f"Supply a number {direction} {limit}."
            field = schema.get("properties", {}).get(path, {}) if isinstance(schema, dict) else {}
            if isinstance(field, dict) and "minimum" in field and "maximum" in field:
                message = f"Supply a number from {field['minimum']} to {field['maximum']} inclusive."
        elif error_type in _VALUE_DETAILS or error_type.startswith(_CUSTOM_PREFIXES):
            message = issue["msg"]  # Static templates from the proposal contracts.
        elif error_type == "value_error":
            message = (
                f"Check field combinations and required values at '{path or '$'}'."
                if redact_unknown else _safe_value_error_message(issue, path)
            )
        elif error_type in {"string_too_long", "too_long", "string_too_short", "too_short"}:
            upper = error_type.endswith("_long")
            bound = "max_length" if upper else "min_length"
            message = "Use the type and constraints declared in the output schema."
            if isinstance(limit := context.get(bound), int):
                unit = "characters" if error_type.startswith("string_") else "items"
                direction = "at most" if upper else "at least"
                constraint = f"{bound}={limit}"
                message = f"Supply {direction} {limit} {unit}."
                if isinstance(actual, (list, tuple, str)):
                    message += f" Received {len(actual)}."
        else:
            message = {
                "json_invalid": "Return one syntactically valid JSON object.",
            }.get(error_type, "Use the type and constraints declared in the output schema.")

        detail = schema_issue(error_type, path[:160] or "$", message[:480])
        detail["constraint"] = constraint
        if error_type in _VALUE_DETAILS:
            actual = issue.get("input")
            if not context["value_present"]:
                actual = "<omitted>"
            elif isinstance(actual, str):
                if _PARAMETER_MARKUP.search(actual):
                    actual = "<omitted>"
                actual = "".join(c if c.isprintable() else " " for c in actual)
                actual = actual[:240] + ("…" if len(actual) > 240 else "")
            elif actual is not None and not isinstance(actual, (bool, int, float)):
                actual = {"dict": "<object>", "list": "<array>"}.get(type(actual).__name__, "<invalid type>")
            elif isinstance(actual, (int, float)) and not isinstance(actual, bool):
                actual = str(actual)[:240] if abs(actual) < 1e100 else "<out-of-range number>"
            detail.update(actual_value=actual, requirement=context["requirement"], next_step=context["next_step"])
        details.append(detail)
    return bounded_issues(tuple(details))


def bounded_issues(
    issues: tuple[dict[str, JsonValue], ...],
) -> tuple[dict[str, JsonValue], ...]:
    ordered: dict[tuple[str, ...], dict[str, JsonValue]] = {}
    limits = {"stage": 64, "field_path": 160, "error_type": 64, "constraint": 96}
    for issue in issues:
        labels = {key: str(issue.get(key, ""))[:size] for key, size in limits.items()}
        identity = tuple(labels.values())
        message = str(issue.get("message", ""))[:480]
        retryable = issue.get("retryable") is True
        if prior := ordered.get(identity):
            message = min(message, str(prior["message"]))
            retryable &= prior["retryable"] is True
        ordered[identity] = {**labels, "message": message, "retryable": retryable}
        if labels["error_type"] in _VALUE_DETAILS and "actual_value" in issue:
            ordered[identity].update(
                actual_value=issue["actual_value"],
                requirement=str(issue["requirement"])[:480],
                next_step=str(issue["next_step"])[:480],
            )
    return tuple(ordered[key] for key in sorted(ordered))


def schema_issue(
    error_type: str, field_path: str, message: str,
) -> dict[str, JsonValue]:
    return {
        "stage": "MODEL_SCHEMA_VALIDATION",
        "error_type": error_type,
        "field_path": field_path,
        "constraint": error_type,
        "message": message,
        "retryable": True,
    }


_VERSION = r"[1-9][0-9]*@[1-9][0-9]*$"
_AGENT_PATTERNS = {
    "^hyp:": "^H" + _VERSION,
    "^claim:": "^C" + _VERSION,
    "^(E[1-9][0-9]*$|claim:)": f"^(?:E[1-9][0-9]*$|C{_VERSION})",
    "^(?:E[1-9][0-9]*$|claim:.+@[1-9][0-9]*$)": f"^(?:E[1-9][0-9]*$|C{_VERSION})",
}


def compact_schema(
    value: object, *, named_members: bool = False,
) -> Any:
    """Keep descriptions, named members and constraints at every schema depth."""
    if isinstance(value, list):
        return [compact_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: (
            _AGENT_PATTERNS.get(item, item) if not named_members and key == "pattern"
            else item if not named_members and key in {"const", "enum"}
            else compact_schema(
                item,
                named_members=not named_members and key in {
                    "properties", "patternProperties", "$defs", "definitions", "dependentSchemas",
                },
            )
        )
        for key, item in value.items()
        if named_members or key not in {"title", "examples", "default"}
    }


def rejection_result(feedback):
    errors = [{
        "field": row.get("field_path") or "$",
        "code": row.get("code") or row.get("error_type") or feedback["reason_code"],
        "guidance": row.get("next_step") or row.get("message") or feedback.get("guidance")
        or "Use the authorized parameters and retry.",
    } for row in (feedback.get("detail") or ({},))]
    return {"status": "REJECTED", "errors": errors}
