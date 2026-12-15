from pydantic import ValidationError

from anthill.communication.messages import (
    ACTIONS,
    GENERAL,
    VERIFIER,
    action_schema,
    close_request,
    request_targets,
    resolve_receiver,
    send_message,
    validate_action,
)
from anthill.host.exceptions import ModelCallFailed
from anthill.host.policy import message_pins, require_current_basis
from anthill.host.validation import compact_schema, validation_detail


def report(tx, case_id, actor, request, args, *, resolve, snapshot, validate_report):
    if "reviews" in args:
        require_current_basis(tx, case_id, actor, topology=False)
    return validate_report(
        tx, case_id, actor, request, args, resolve=resolve,
        topology_basis=lambda: snapshot(tx, case_id)[1].citation_basis(),
    )


ACTION_NAMES = {("cancel_request" if name == "cancel" else name): name for name in ACTIONS}


def _communication_options(capability):
    return {
        "allow_targets": capability in (None, GENERAL),
        "allow_reviews": capability in (None, VERIFIER),
    }


def communication_tools(*, capability=None, bindings=None, report_assignments=None) -> list[dict]:
    tools = []
    for exposed_name, name in ACTION_NAMES.items():
        schema = action_schema(
            name, report_assignments=report_assignments, **_communication_options(capability),
        )
        if name == "request" and capability == GENERAL:
            schema["required"].remove("receiver")
            schema["anyOf"] = [{"required": ["receiver"]}, {
                "required": ["targets"], "properties": {"targets": {"minItems": 1}},
            }]
            schema["properties"]["receiver"]["description"] = "Recipient capability. Defaults to HVA for verification targets."
        if bindings and exposed_name in bindings:
            for branch in (schema, schema.get("then", {}), schema.get("else", {})):
                if "request_id" in branch.get("required", ()):
                    branch["required"].remove("request_id")
            if name == "report" and "target" in bindings and "reviews" in schema["properties"]:
                review = schema["properties"]["reviews"]["items"]
                review["required"].remove("target_ref")
                review["properties"]["target_ref"]["description"] = "Defaults to the sole assigned version."
            schema["properties"]["request_id"]["description"] = "Defaults to the sole open request."
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": exposed_name,
                    "description": schema.pop("description"),
                    "parameters": compact_schema(schema),
                },
            }
        )
    return tools


def communication_action(name, arguments, capability, bindings):
    if name == "request" and capability == GENERAL and arguments.get("targets"):
        arguments.setdefault("receiver", VERIFIER)
    if bindings and name in bindings:
        arguments.setdefault("request_id", bindings[name])
        if (name == "report" and "target" in bindings
                and arguments["request_id"] == bindings[name]
                and isinstance(arguments.get("reviews"), list)):
            for review in arguments["reviews"]:
                if isinstance(review, dict):
                    review.setdefault("target_ref", bindings["target"])
    primitive = ACTION_NAMES[name]
    options = _communication_options(capability)
    try:
        return name, validate_action(primitive, arguments, **options)
    except ValidationError as error:
        schema = action_schema(primitive, **options)
        if name == "report" and "reviews" in arguments and "then" in schema:
            # Use only the selected branch for allowed fields. Keep the conditional
            # vocabulary so redaction can still point at content and references.
            for field, allowed in schema["then"]["properties"].items():
                if allowed is False:
                    del schema["properties"][field]
        raise ModelCallFailed(
            "INVALID_ACTION", code="INVALID_ACTION", stage="TOOL_ARGUMENT_VALIDATION",
            detail=validation_detail(error, schema, redact_unknown=True),
        ) from None


def send(tx, case_id, actor, name, args, roles, authorize, resolve, validate_report):
    owner, _ = tx.execution(case_id)
    relations = tx.relations(case_id)
    primitive = ACTION_NAMES[name]
    target = resolve_receiver(
        primitive, args, capabilities=roles.ids(), actor=actor, relations=relations,
    )
    if name == "handoff" and actor != owner:
        raise ValueError("POLICY_DENIED")
    if not authorize(tx, case_id, actor, primitive, target):
        raise ValueError("POLICY_DENIED")
    row = tx.instances(case_id).get(target)
    if row is not None and row["status"] == "DONE":
        raise ValueError("TARGET_UNAVAILABLE")
    request = args.get("request_id")
    if name == "cancel_request":
        close_request(
            tx, case_id, actor, request, target, outcome="CANCELLED", reason_code="CALLER_CANCELLED",
            **({"reason": args["reason"]} if args.get("reason") else {}),
        )
        return {"request_id": request}
    pins = message_pins(tx, case_id, actor, args, resolve,
                 handoff_to=target if name == "handoff" else None, authorize=authorize)
    targets = request_targets(tx, case_id, actor, target, args.get("targets", ()))
    if any(resolve(tx, case_id, actor, pin) != pin for pin in targets):
        raise ValueError("REFERENCE_DENIED")
    if not all(authorize(tx, case_id, actor, "disclose", (target, pin)) for pin in (*pins, *targets)):
        raise ValueError("REFERENCE_DENIED")
    body = args.get("content")
    if name == "report":
        if not any(event.get("message_id") == request for _, event in tx.confirmed(case_id, actor)):
            raise ValueError("REQUEST_NOT_DELIVERED")
        if validate_report is not None:
            body = validate_report(tx, case_id, actor, request, args, resolve=resolve)
            if isinstance(body, dict) and not all(
                authorize(tx, case_id, actor, "disclose", (target, pin))
                for review in body["reviews"] for pin in review["references"]
            ):
                raise ValueError("REFERENCE_DENIED")
        elif "reviews" in args:
            raise ValueError("POLICY_DENIED")

    if row is None:
        definition = roles.get(target)
        tx.add_instance(case_id, target, fingerprint=definition.configuration_fingerprint)
    if not authorize(tx, case_id, target, "receive", actor):
        raise ValueError("POLICY_DENIED")
    if name == "handoff":
        if not authorize(tx, case_id, target, "accept_handoff", actor) or not authorize(
            tx, case_id, target, "invoke", target
        ):
            raise ValueError("POLICY_DENIED")
        tx.transfer_owner(case_id, actor, target)
    return send_message(
        tx, case_id, actor, name, target, body, pins,
        request=request, targets=targets, relations=relations,
    )


def request_validation(feedback, first):
    if ( first["error_type"] == "string_pattern_mismatch"
          and str(first["field_path"]).startswith("targets[")):
        feedback["reason_code"] = "REQUEST_TARGET_UNAVAILABLE"


def report_reference(error):
    return {
        "stage": "REFERENCE_VALIDATION", "code": error.code, "field_path": error.field[:160],
        "message": str(error.details.get("message", error.guidance))[:1200],
        "next_step": error.guidance[:1200],
        **{key: error.details[key] for key in (
            "required_targets", "reviewed_targets", "missing_targets", "targets_withheld",
        ) if key in error.details},
    }
