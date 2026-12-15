"""Agent-visible actions. Execution identity and task ownership are never model arguments."""

from secrets import token_urlsafe
from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.contracts.references import canonical_ref
from anthill.host.history import delivered_messages, material_delivered
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.result_proposals import Finish

_ReportRef = Annotated[ProposalText, Field(max_length=400)]
_Target = Annotated[str, Field(pattern=r"^(hyp|claim):.+@[1-9][0-9]*$")]


class DirectedMessage(StrictModel):
    receiver: ProposalText = Field(description="Recipient capability.")
    content: ProposalText = Field(description="Message to the recipient.")
    references: list[ProposalText] = Field(
        default_factory=list,
        description="Delivered evidence, spans, topology or exact claim and hypothesis versions.",
    )


class Request(DirectedMessage):
    """Ask another role an open question. Identical open requests reuse their ID and delivery status."""

    content: ProposalText = Field(description="Open question, purpose and necessary boundaries.")
    references: list[ProposalText] = Field(
        default_factory=list,
        description="Delivered material or exact claim and hypothesis versions for context only.",
    )


class RequestWithTargets(Request):
    """Request investigation or independent verification. Identical open requests reuse their ID."""

    targets: list[_Target] = Field(
        default_factory=list,
        description="For HVA verification only. List exact versions once. Leave the verdict open.",
    )


class Report(StrictModel):
    """Answer one delivered open request. An accepted report closes that request."""

    request_id: ProposalText = Field(description="Open inbound request ID.")
    content: ProposalText = Field(description="Findings and important limitations.")
    references: list[ProposalText] = Field(
        default_factory=list,
        description="Delivered evidence, spans, topology or exact claim and hypothesis versions.",
    )


class FormalReport(StrictModel):
    """Review all assigned targets together. An invalid review leaves the request open."""

    class Review(StrictModel):
        target_ref: _ReportRef = Field(description="Exact version assigned in targets.")
        coverage: Literal["FULL_MECHANISM", "PARTIAL"] = Field(
            description=(
                "Scope of assessment, not confidence. FULL_MECHANISM: assessed the entire assigned mechanism. "
                "PARTIAL: assessed only some premises or causal links."
            )
        )
        verdict: Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"] = Field(
            description=(
                "Judgment of the assessed scope. SUPPORTED: sufficiently supported. "
                "REFUTED: contradicted by evidence. PROVISIONAL: directional support with material gaps. "
                "UNDETERMINED: no reliable directional judgment."
            )
        )
        references: list[_ReportRef] = Field(description="Delivered evidence or grounded Claims.")
        reason: ProposalText = Field(
            description=(
                "Decisive reasoning, counterevidence and limitations. "
                "Identify unresolved material causal conditions."
            )
        )

    request_id: _ReportRef = Field(description="Open inbound request ID.")
    reviews: list[Review] = Field(min_length=1, description="All and only requested targets.")


class Inform(DirectedMessage):
    """Share information without opening or closing a request."""


class Handoff(DirectedMessage):
    """Transfer Case ownership with sourced findings and gaps."""


class Cancel(StrictModel):
    """Withdraw your open outbound request."""

    request_id: ProposalText = Field(description="Open outbound request ID.")
    reason: ProposalText | None = Field(None, description="Optional reason for withdrawing this request.")


class Wait(StrictModel):
    """Suspend this session until new input arrives. Open requests remain active."""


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


def action_schema(
    name: str, *, allow_targets: bool, allow_reviews: bool,
    report_assignments: dict[str, bool] | None = None,
) -> dict:
    model, formal = _models(name, allow_targets, allow_reviews)
    schema = model.model_json_schema()
    if formal is None or (report_assignments and not any(report_assignments.values())):
        return schema

    # Keep one object-shaped REPORT tool. With reviews present only the formal
    # fields are legal, including the existing bound on its request ID.
    alternative = formal.model_json_schema()
    fields = alternative["properties"]
    fields["reviews"]["items"] = alternative.pop("$defs")[formal.Review.__name__]
    if report_assignments and all(report_assignments.values()):
        return alternative
    reviews = fields.pop("reviews")
    schema["description"] += " " + alternative["description"]
    schema["properties"]["reviews"] = reviews
    schema["if"] = {"required": ["reviews"]}
    schema["then"] = {
        "required": alternative["required"],
        "properties": fields
        | {key: False for key in model.model_fields if key not in formal.model_fields},
    }
    schema["else"] = {"required": schema["required"]}
    if report_assignments:  # A genuinely mixed inbox needs both shapes, with explicit IDs.
        fields["request_id"]["enum"] = [r for r, formal in report_assignments.items() if formal]
        ordinary = [r for r, formal in report_assignments.items() if not formal]
        schema["else"]["properties"] = {"request_id": {"enum": ordinary}}
    schema["required"] = [key for key in schema["required"] if key in alternative["required"]]
    return schema


def validate_action(name: str, arguments: dict, *, allow_targets=True, allow_reviews=True) -> dict:
    model, formal = _models(name, allow_targets, allow_reviews)
    if formal is not None and isinstance(arguments, dict) and "reviews" in arguments:
        model = formal
    parsed = model.model_validate(arguments, strict=True)
    if isinstance(parsed, Finish):
        return parsed.internal()
    return parsed.model_dump(exclude_unset=True)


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


def close_request(tx, case_id, actor, request, recipient, *, outcome, **detail):
    """Close once against the original callee; only REPORT carries an Agent message."""
    callee = recipient if outcome == "CANCELLED" else actor
    tx.close_request(case_id, request, callee)
    seq = tx.record(case_id, kind="closed", actor=actor, request_id=request,
                    outcome=outcome, **detail)
    tx.enqueue(case_id, recipient, seq)


def send_message(tx, case_id: str, actor: str, name: str, target: str, body: str | dict,
                 pins, *, request: str | None, targets, relations) -> dict:
    """Record an authorized message and its request or delivery event in the caller's transaction."""
    if name == "request":
        # Compare only authorized, resolved pins. Preserve the first message's reference order.
        pins = [pin for pin in dict.fromkeys(pins) if pin not in targets]
        bindings = set(pins)
        for ref, parties in relations.items():
            if parties != (actor, target):
                continue
            prior = tx.message(case_id, ref)
            if (prior["content"] == body and set(prior["references"]) == bindings
                    and set(prior.get("targets", ())) == set(targets)):
                delivered = any(
                    e.get("message_id") == ref for _, e in tx.confirmed(case_id, target)
                )
                return {
                    "request_id": ref, "request_status": "OPEN", "reused": True,
                    "delivery_status": "DELIVERED" if delivered else "PENDING",
                }
    identity = ("r:" if name == "request" else "m:") + token_urlsafe(9)
    tx.add_message(case_id, identity, name.upper(), actor, target, body, pins, request, targets=targets)
    if name == "report":
        close_request(tx, case_id, actor, request, target, outcome="REPORTED", message_id=identity)
        return {"message_id": identity, "request_id": request}
    if name == "request":
        tx.open_request(case_id, identity, actor, target)
    seq = tx.record(case_id, kind="sent", actor=actor, message_id=identity)
    tx.enqueue(case_id, target, seq)
    if name == "request":
        return {"request_id": identity, "request_status": "OPEN", "reused": False,
                "delivery_status": "PENDING"}
    return {"message_id": identity}


def visible_message(message, resolve, *, citation=None):
    """Narrow the supplied pins without changing the message or expanding a receipt."""
    visible = dict(message)
    for field in ("references", "targets"):
        if field not in message:
            continue
        pins = []
        for ref in message[field]:
            try:
                if resolve(ref) == ref:
                    pins.append(ref)
            except PermissionDenied:
                continue
        visible[field] = pins
        if len(pins) < len(message[field]):
            visible[field + "_withheld"] = True
    if visible.get("references_withheld") or visible.get("targets_withheld"):
        # Free text cannot be partitioned safely by citation. Withhold the affected body.
        visible.pop("content", None)
        visible.pop("reason", None)
        visible["body_withheld"] = True
    if "reviews" in message:
        visible["reviews"] = [visible_message(item, citation or resolve) for item in message["reviews"]]
    return visible


def delivered_requests(tx, case_id, actor):
    return {
        event["message_id"] for _, event in tx.confirmed(case_id, actor)
        if "message_id" in event and tx.message(case_id, event["message_id"])["primitive"] == "REQUEST"
    }


VERIFIER = "diagnosis.verifier"
GENERAL = "diagnosis.general"


def request_targets(tx, case_id, actor, receiver, targets):
    """Only previously delivered, current versions may be assigned for verification."""
    if not targets:
        return []
    if actor != GENERAL or receiver != VERIFIER:
        raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    delivered = material_delivered(tx, case_id, actor)
    for ref in targets:
        key = canonical_ref(ref)
        subject = state.hypothesis(key) or state.claims.get(key)
        if not subject or ref != f"{key}@{subject.version}" or ref not in delivered:
            raise ContractViolation("REQUEST_TARGET_UNAVAILABLE")
    return list(dict.fromkeys(targets))


def formal_request(tx, case_id, inbound):
    """Use original immutable parties and versioned targets, not free text."""
    if inbound is None:
        return None
    message = tx.message(case_id, inbound)
    parties = tx.instances(case_id)
    targets = tuple(message.get("targets", ()))
    if (
        message["primitive"] != "REQUEST"
        or not targets
        or parties[message["sender"]]["capability"] != GENERAL
        or parties[message["receiver"]]["capability"] != VERIFIER
    ):
        return None
    if not any(
        event["kind"] == "action"
        and event["name"] == "request"
        and event["outcome"] == "ACCEPTED"
        and event["actor"] == message["sender"]
        and event.get("request_id") == inbound
        for event in tx.diagnosis_events(case_id)
    ):
        raise ContractViolation("REPORT_REQUEST_PROVENANCE")
    return message, targets


def assigned_targets(tx, case_id, actor):
    """Only the targets confirmed on each open request can authorize its associations."""
    if actor != VERIFIER:
        return set()
    open_requests = tx.relations(case_id)
    return {
        pin for rid, shown in delivered_messages(tx, case_id, actor)
        if rid in open_requests and open_requests[rid][1] == actor
        and (request := formal_request(tx, case_id, rid))
        for pin in request[1] if pin in shown
    }


def formal_reports(tx, case_id):
    """Only an accepted reply closing its original request is authoritative."""
    events = tx.diagnosis_events(case_id)
    accepted = {
        (e.get("message_id"), e.get("request_id"), e["actor"])
        for e in events if e["kind"] == "action" and e["name"] == "report" and e["outcome"] == "ACCEPTED"
    }
    for e in events:
        if e["kind"] != "closed" or e["outcome"] != "REPORTED":
            continue
        mid, rid, sender = e["message_id"], e["request_id"], e["actor"]
        if (mid, rid, sender) not in accepted or sender != VERIFIER:
            continue
        msg = tx.message(case_id, mid, include_basis=True)
        if "reviews" not in msg:
            continue
        context = formal_request(tx, case_id, rid)
        if not context:
            continue
        request, targets = context
        if (msg["primitive"] == "REPORT" and msg["request_id"] == rid
                and msg["sender"] == sender == request["receiver"]
                and msg["receiver"] == request["sender"] != sender
                and len(msg["reviews"]) == len(set(targets))
                and {r["target_ref"] for r in msg["reviews"]} == set(targets)):
            yield msg
