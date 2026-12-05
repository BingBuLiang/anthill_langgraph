"""Safe, bounded projection of structured proposal validation errors."""

import re

from pydantic import JsonValue, ValidationError

from anthill.contracts.goals import VerificationGoal
from anthill.diagnosis.agents.exceptions import ModelCallFailed

_SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,48}$")
_SAFE_TAG_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,48}$")
_CUSTOM_PREFIXES = (
    "diagnosis_",
    "evidence_",
    "verification_",
    "scoping_",
    "assessment_",
    "addressing_",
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


def _deref(schema: JsonValue, node: JsonValue) -> dict[str, JsonValue] | None:
    if not isinstance(node, dict):
        return None
    seen: set[str] = set()
    cur: dict[str, JsonValue] = node
    while isinstance(ref := cur.get("$ref"), str):
        if ref in seen or not ref.startswith("#/$defs/") or not isinstance(schema, dict):
            break
        seen.add(ref)
        defs = schema.get("$defs")
        target = defs.get(ref.removeprefix("#/$defs/")) if isinstance(defs, dict) else None
        if not isinstance(target, dict):
            break
        cur = target
    return cur


def _unwrap_variants(schema: JsonValue, node: JsonValue) -> list[dict[str, JsonValue]]:
    resolved = _deref(schema, node)
    if resolved is None:
        return []
    variants: list[dict[str, JsonValue]] = [resolved]
    for key in ("anyOf", "oneOf"):
        branches = resolved.get(key)
        if isinstance(branches, list):
            for branch in branches:
                item = _deref(schema, branch)
                if item is not None and item.get("type") != "null":
                    variants.append(item)
    return variants


def _schema_node_at(schema: JsonValue, loc: tuple[int | str, ...]) -> dict[str, JsonValue] | None:
    if not isinstance(schema, dict):
        return None
    node = _deref(schema, schema)
    for segment in loc:
        if node is None:
            return None
        candidates = _unwrap_variants(schema, node)
        next_node: dict[str, JsonValue] | None = None
        if isinstance(segment, int):
            for candidate in candidates:
                if "items" in candidate:
                    next_node = _deref(schema, candidate["items"])
                    break
        else:
            for candidate in candidates:
                disc = candidate.get("discriminator")
                if isinstance(disc, dict) and isinstance(mapping := disc.get("mapping"), dict):
                    if segment in mapping:
                        next_node = _deref(schema, {"$ref": mapping[segment]})
                        break
                props = candidate.get("properties")
                if isinstance(props, dict) and segment in props:
                    next_node = _deref(schema, props[segment])
                    break
        node = next_node
    return node


def _allowed_fields(schema: JsonValue, node: dict[str, JsonValue] | None) -> tuple[str, ...]:
    if node is None:
        return ()
    fields: set[str] = set()
    for variant in _unwrap_variants(schema, node):
        if isinstance(props := variant.get("properties"), dict):
            fields.update(key for key in props if isinstance(key, str))
    return tuple(sorted(fields))


def _required_fields(schema: JsonValue, node: dict[str, JsonValue] | None) -> tuple[str, ...]:
    if node is None:
        return ()
    fields: set[str] = set()
    for variant in _unwrap_variants(schema, node):
        if isinstance(req := variant.get("required"), list):
            fields.update(key for key in req if isinstance(key, str))
    return tuple(sorted(fields))


def _discriminator_info(
    schema: JsonValue, node: dict[str, JsonValue] | None,
) -> tuple[str | None, tuple[str, ...]]:
    if node is None:
        return None, ()
    for variant in _unwrap_variants(schema, node):
        disc = variant.get("discriminator")
        if isinstance(disc, dict):
            prop = disc.get("propertyName")
            mapping = disc.get("mapping")
            tags = tuple(sorted(mapping.keys())) if isinstance(mapping, dict) else ()
            return (prop if isinstance(prop, str) else None), tags
    return None, ()


def _union_branch_label(loc: tuple[int | str, ...], schema: JsonValue) -> str | None:
    if not isinstance(schema, dict):
        return None
    for index, segment in enumerate(loc):
        if isinstance(segment, str) and index > 0:
            parent = _schema_node_at(schema, loc[:index])
            _, tags = _discriminator_info(schema, parent)
            if segment in tags:
                return segment
    return None


def _safe_value_error_message(issue: dict, path: str) -> str:
    context = issue.get("ctx") or {}
    err = context.get("error")
    err_text = str(err) if err is not None else str(issue.get("msg", ""))
    # Strip Pydantic's generic "Value error, " prefix while keeping only bounded static text.
    if err_text.startswith("Value error, "):
        err_text = err_text.removeprefix("Value error, ")
    if err_text and len(err_text) <= 180 and "\n" not in err_text:
        return f"Constraint failed at '{path or '$'}': {err_text}."
    return f"'{path or '$'}' violated a schema validation constraint; check field combinations and required values."


def validation_detail(
    exc: ValidationError, schema: JsonValue = None, *, redact_unknown: bool = False,
) -> tuple[dict[str, JsonValue], ...]:
    names, literals = schema_vocabulary(schema)
    public_labels = names | literals
    details: list[dict[str, JsonValue]] = []
    for issue in exc.errors(include_input=False, include_url=False):
        error_type = issue["type"]
        context = issue.get("ctx") or {}
        loc = issue["loc"]
        path = ""
        extra_field: str | None = None
        for index, item in enumerate(loc):
            if isinstance(item, int):
                path += f"[{item}]"
            else:
                if index == 1 and loc[0] == "goal":
                    # Pydantic inserts the selected discriminator tag into the error
                    # location. It is a value of goal.mode, not an argument key.
                    discriminator, tags = _discriminator_info(
                        schema, _schema_node_at(schema, ("goal",))
                    )
                    if discriminator == "mode" and item in tags:
                        continue
                if error_type == "extra_forbidden" and index == len(loc) - 1:
                    known_host_field = (
                        path == "verify_hypothesis.goal" and item in VerificationGoal.model_fields
                    )
                    safe_identifier = not redact_unknown and bool(_SAFE_KEY_RE.fullmatch(item))
                    extra_field = item if (item in names or known_host_field or safe_identifier) else None
                    name = extra_field or "<extra>"
                elif public_labels:
                    name = item if item in public_labels else "<field>"
                else:
                    name = item if _SAFE_KEY_RE.fullmatch(item) else "<field>"
                path = f"{path}.{name}" if path else name
        if error_type.startswith(_CUSTOM_PREFIXES) and "field" in context:
            field = context["field"]
            path = f"{path}.{field}" if path else str(field)

        parent_loc = loc[:-1] if loc else ()
        parent_path = path.rsplit(".", 1)[0] if "." in path else "$"
        parent_node = _schema_node_at(schema, parent_loc)
        allowed = _allowed_fields(schema, parent_node)
        branch_tag = _union_branch_label(loc, schema)

        if error_type in {"union_tag_invalid", "union_tag_not_found"}:
            union_node = _schema_node_at(schema, loc)
            disc_prop, allowed_tags = _discriminator_info(schema, union_node)
            if disc_prop and path == "action":
                path = f"action.{disc_prop}"
            elif disc_prop and not path.endswith(f".{disc_prop}"):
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
            constraint = error_type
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
            constraint = error_type
        elif error_type == "missing":
            branch_note = f" for '{branch_tag}'" if branch_tag else ""
            required = _required_fields(schema, parent_node)
            req_note = f" Required fields: {', '.join(required)}." if required else ""
            message = f"Supply missing required field '{path}'{branch_note}.{req_note}"
            constraint = error_type
        elif error_type == "literal_error" and isinstance(expected := context.get("expected"), str):
            message = f"Use one of the allowed values for '{path}': {expected}."
            constraint = error_type
        elif error_type in {"greater_than_equal", "less_than_equal", "greater_than", "less_than"}:
            bound, direction = {
                "greater_than_equal": ("ge", "at least"), "less_than_equal": ("le", "at most"),
                "greater_than": ("gt", "greater than"), "less_than": ("lt", "less than"),
            }[error_type]
            limit = context.get(bound)
            constraint = f"{bound}={limit}"
            message = f"Supply a number {direction} {limit}."
        elif error_type.startswith(_CUSTOM_PREFIXES):
            message = issue["msg"]  # Static templates from the proposal contracts.
            constraint = error_type
        elif error_type == "value_error":
            message = (
                f"Check field combinations and required values at '{path or '$'}'."
                if redact_unknown else _safe_value_error_message(issue, path)
            )
            constraint = error_type
        elif error_type in {"string_too_long", "too_long", "string_too_short", "too_short"}:
            upper = error_type.endswith("_long")
            bound = "max_length" if upper else "min_length"
            constraint = error_type
            message = "Use the type and constraints declared in the output schema."
            if isinstance(limit := context.get(bound), int):
                unit = "characters" if error_type.startswith("string_") else "items"
                direction = "at most" if upper else "at least"
                constraint = f"{bound}={limit}"
                message = f"Supply {direction} {limit} {unit}."
        else:
            message = {
                "json_invalid": "Return one syntactically valid JSON object.",
            }.get(error_type, "Use the type and constraints declared in the output schema.")
            constraint = error_type

        detail = schema_issue(error_type, path[:160] or "$", message[:480])
        detail["constraint"] = constraint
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
    return tuple(ordered[key] for key in sorted(ordered)[:8])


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


def invalid_output(detail: tuple[dict[str, JsonValue], ...]) -> ModelCallFailed:
    summary = ", ".join(f"{item['field_path']}:{item['error_type']}" for item in detail)
    return ModelCallFailed(
        f"INVALID_MODEL_OUTPUT: {summary}",
        detail=detail, stage="MODEL_SCHEMA_VALIDATION",
        retryable=bool(detail) and all(item.get("retryable") is True for item in detail),
        code="INVALID_MODEL_OUTPUT",
    )
