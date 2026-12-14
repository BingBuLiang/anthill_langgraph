"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import ProposalText, StrictModel

_ReportRef = Annotated[ProposalText, Field(max_length=400)]
_Target = Annotated[str, Field(pattern=r"^(hyp|claim):.+@[1-9][0-9]*$")]
_Result = Annotated[str, Field(pattern=r"^result:.+")]


class DirectedMessage(StrictModel):
    receiver: ProposalText = Field(description="Recipient capability.")
    content: ProposalText = Field(description="Message to the recipient.")
    references: list[ProposalText] = Field(
        default_factory=list, description="Authorized citations."
    )


class Request(DirectedMessage):
    """Ask another role to investigate. Equivalent open requests reuse the original ID."""

    content: ProposalText = Field(description="Open question, purpose and necessary boundaries.")
    references: list[ProposalText] = Field(default_factory=list, description="Background only.")


class RequestWithTargets(Request):
    """Ask for investigation or independent verification. Equivalent open requests reuse the ID."""

    targets: list[_Target] = Field(
        default_factory=list,
        description="For HVA verification only. List exact versions once. Leave the verdict open.",
    )


class Report(StrictModel):
    """Answer one delivered open request."""

    request_id: ProposalText = Field(description="Original request ID.")
    content: ProposalText = Field(description="Findings and important limitations.")
    references: list[ProposalText] = Field(
        default_factory=list, description="Authorized citations."
    )


class FormalReport(StrictModel):
    """For verification, send reviews alone, one per assigned target."""

    class Review(StrictModel):
        target_ref: _ReportRef = Field(description="Exact version assigned in targets.")
        coverage: Literal["FULL_MECHANISM", "PARTIAL"] = Field(description="Actual coverage.")
        verdict: Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"] = Field(
            description="Independent judgment."
        )
        references: list[_ReportRef] = Field(description="Delivered evidence or grounded Claims.")
        reason: ProposalText = Field(description="Decisive reasons, counterevidence and limits.")

    request_id: _ReportRef = Field(description="Original request ID.")
    reviews: list[Review] = Field(min_length=1, description="All and only requested targets.")


class Inform(DirectedMessage):
    """One-way notice. Does not delegate work, answer or close a request."""


class Handoff(DirectedMessage):
    """Transfer ownership. Cite structure and sources. Separate observations, inferences
    and important unknowns. Avoid retelling the investigation or choosing an RCA.
    """


class Cancel(StrictModel):
    """Withdraw your open outbound request."""

    request_id: ProposalText = Field(description="Original request ID.")


class Wait(StrictModel):
    """Wait for new input."""


class Finish(StrictModel):
    """After coverage feedback select saved Result IDs only. Host rechecks reports."""

    content: ProposalText = Field(description="Closing statement.")
    references: list[_Result] = Field(
        min_length=1, description="Result IDs saved by propose_result."
    )


ACTIONS: dict[str, type[StrictModel]] = {
    "request": Request,
    "report": Report,
    "inform": Inform,
    "handoff": Handoff,
    "cancel": Cancel,
    "wait": Wait,
    "finish": Finish,
}


def _models(name: str, allow_targets: bool, allow_reviews: bool):
    """Select the same permitted argument shapes for the SDK and parser."""
    model = ACTIONS.get(name)
    if model is None:
        raise ValueError("INVALID_ACTION")
    if model is Request and allow_targets:
        return RequestWithTargets, None
    if model is Report and allow_reviews:
        return Report, FormalReport
    return model, None


def action_schema(name: str, *, allow_targets: bool, allow_reviews: bool) -> dict:
    model, formal = _models(name, allow_targets, allow_reviews)
    schema = model.model_json_schema()
    if formal is None:
        return schema

    # Keep one object-shaped REPORT tool. With reviews present only the formal
    # fields are legal, including the existing bound on its request ID.
    alternative = formal.model_json_schema()
    fields = alternative["properties"]
    reviews = fields.pop("reviews")
    reviews["items"] = alternative["$defs"][formal.Review.__name__]
    schema["description"] += " " + alternative["description"]
    schema["properties"]["reviews"] = reviews
    schema["if"] = {"required": ["reviews"]}
    schema["then"] = {
        "required": alternative["required"],
        "properties": fields
        | {key: False for key in model.model_fields if key not in formal.model_fields},
    }
    schema["else"] = {"required": schema["required"]}
    schema["required"] = [key for key in schema["required"] if key in alternative["required"]]
    return schema


def validate_action(name: str, arguments: dict, *, allow_targets=True, allow_reviews=True) -> dict:
    model, formal = _models(name, allow_targets, allow_reviews)
    if formal is not None and isinstance(arguments, dict) and "reviews" in arguments:
        model = formal
    return model.model_validate(arguments, strict=True).model_dump(exclude_unset=True)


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
