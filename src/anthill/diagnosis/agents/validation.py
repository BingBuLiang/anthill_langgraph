"""Safe, bounded projection of structured proposal validation errors."""

import re

from pydantic import JsonValue, ValidationError

from anthill.contracts.goals import VerificationGoal
from anthill.diagnosis.agents.exceptions import ModelCallFailed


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


def validation_detail(
    exc: ValidationError, schema: JsonValue = None,
) -> tuple[dict[str, JsonValue], ...]:
    names, literals = schema_vocabulary(schema)
    public_labels = names | literals
    custom_types = ("diagnosis_", "evidence_", "verification_")
    details: list[dict[str, JsonValue]] = []
    for issue in exc.errors(include_input=False, include_url=False):
        error_type = issue["type"]
        context = issue.get("ctx") or {}
        path = ""
        extra_field = None
        for index, item in enumerate(issue["loc"]):
            if isinstance(item, int):
                path += f"[{item}]"
            else:
                if error_type == "extra_forbidden" and index == len(issue["loc"]) - 1:
                    known_host_field = (
                        path == "verify_hypothesis.goal" and item in VerificationGoal.model_fields
                    )
                    extra_field = item if item in names or known_host_field else None
                    name = extra_field or "<extra>"
                elif public_labels:
                    name = item if item in public_labels else "<field>"
                else:
                    name = item if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,48}", item) else "<field>"
                path = f"{path}.{name}" if path else name
        if error_type.startswith(custom_types) and "field" in context:
            field = context["field"]
            path = f"{path}.{field}" if path else field
        if error_type in {"union_tag_invalid", "union_tag_not_found"} and path == "action":
            path = "action.kind"
        message = {
            "json_invalid": "Return one syntactically valid JSON object.",
            "missing": "Supply this required field.",
            "literal_error": "Use an allowed value from the output schema.",
            "value_error": "This object violates a validation constraint in the output schema.",
        }.get(error_type, "Use the type and constraints declared in the output schema.")
        constraint = error_type
        if error_type == "literal_error" and isinstance(expected := context.get("expected"), str):
            message = f"Use one of the allowed values: {expected}."
        elif error_type == "extra_forbidden":
            message = (
                f"Remove undeclared field '{extra_field}' from this object."
                if extra_field else "Remove undeclared fields from this object."
            )
        elif error_type in {"union_tag_invalid", "union_tag_not_found"}:
            message = "Use a discriminator value declared by the output schema."
        if error_type.startswith(custom_types):
            message = issue["msg"]  # Static templates from the proposal contracts.
        elif error_type in {"string_too_long", "too_long", "string_too_short", "too_short"}:
            upper = error_type.endswith("_long")
            bound = "max_length" if upper else "min_length"
            if isinstance(limit := context.get(bound), int):
                unit = "characters" if error_type.startswith("string_") else "items"
                direction = "at most" if upper else "at least"
                constraint = f"{bound}={limit}"
                message = f"Supply {direction} {limit} {unit}."
        detail = schema_issue(error_type, path[:160] or "$", message[:240])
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
        message = str(issue.get("message", ""))[:240]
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
