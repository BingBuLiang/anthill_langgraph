"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter
from typing_extensions import TypedDict


# Wire fields only. A formal reply is the message itself.
_REPORT_REF = Annotated[str, Field(min_length=1, max_length=400)]
FORMAL_REPORT = TypeAdapter(
    TypedDict(
        "FormalReport",
        {
            "request_id": _REPORT_REF,
            "reviews": Annotated[
                list[
                    TypedDict(
                        "ReviewFields",
                        {
                            "target_ref": _REPORT_REF,
                            "coverage": Literal["FULL_MECHANISM", "PARTIAL"],
                            "verdict": Literal[
                                "SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"
                            ],
                            "references": list[_REPORT_REF],
                            "reason": Annotated[str, Field(min_length=1)],
                        },
                    )
                ],
                Field(min_length=1),
            ],
        },
    )
)


PARAMETERS = {
    "request": ("receiver", "content", "references", "targets"),
    "report": ("request_id", "content", "references", "reviews"),
    "inform": ("receiver", "content", "references"),
    "handoff": ("receiver", "content", "references"),
    "cancel": ("request_id",),
    "wait": (),
    "finish": ("content", "references"),
}


def validate_action(name: str, arguments: dict) -> dict:
    fields = PARAMETERS.get(name)
    if fields is None or not isinstance(arguments, dict) or arguments.keys() - set(fields):
        raise ValueError("INVALID_ACTION")
    if name == "report":
        if "reviews" in arguments:
            if set(arguments) != {"request_id", "reviews"}:
                raise ValueError("INVALID_ACTION")
            reviews = FORMAL_REPORT.validate_python(arguments, strict=True, extra="forbid")["reviews"]
            if any(not row["reason"].strip() for row in reviews):
                raise ValueError("INVALID_ACTION")
            fields = ("request_id",)
        else:
            fields = ("request_id", "content", "references")
    for key in fields:
        value = arguments.get(key)
        if key in {"references", "targets"}:
            refs = arguments.get(key, [])
            if not isinstance(refs, list) or not all(
                isinstance(r, str) and r.strip() for r in refs
            ):
                raise ValueError("INVALID_ACTION")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError("INVALID_ACTION")
    return arguments


def resolve_receiver(name, arguments, *, capabilities, actor, relations):
    """REPORT and CANCEL address the opposite endpoint of one open request."""
    if name in {"report", "cancel"}:
        endpoints = relations.get(arguments["request_id"])
        if endpoints is None:
            raise ValueError("REQUEST_CLOSED")
        caller, callee = endpoints
        sender, receiver = (callee, caller) if name == "report" else (caller, callee)
        if actor != sender:
            raise ValueError("POLICY_DENIED")
        return receiver
    target = arguments["receiver"]
    if target not in capabilities:
        raise ValueError("INVALID_TARGET")
    if target == actor:
        raise ValueError("SELF_TARGET")
    return target
