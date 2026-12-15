"""Atomic communication and delegation inside the Host dispatch savepoint."""

from secrets import token_urlsafe

from pydantic import Field

from anthill.communication.messages import COMMUNICATION_ACTIONS
from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivered_messages
from anthill.host.policy import message_pins


class Cancel(StrictModel):
    """Withdraw one open outbound request."""

    request_id: ProposalText = Field(description="Your open outbound request ID.")
    reason: ProposalText | None = Field(None, description="Optional withdrawal reason.")


MESSAGE_TOOLS = {**COMMUNICATION_ACTIONS, "cancel_request": Cancel}
_RECIPIENTS = {"GDA": GENERAL, "HVA": VERIFIER, "Scoping": SCOPING}


def close_request(tx, case_id, actor, request, recipient, *, outcome, **detail):
    callee = recipient if outcome == "CANCELLED" else actor
    tx.close_request(case_id, request, callee)
    seq = tx.record(
        case_id, kind="closed", actor=actor, request_id=request, outcome=outcome, **detail
    )
    tx.enqueue(case_id, recipient, seq)


def _request(tx, case_id, actor, target, args, resolve):
    hypothesis = args.get("hypothesis")
    if target == VERIFIER:
        if actor != GENERAL:
            raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
        if not hypothesis:
            raise ContractViolation("HYPOTHESIS_REQUIRED")
        (hypothesis,) = message_pins(tx, case_id, actor, [hypothesis], resolve, kind="hyp")
    elif hypothesis:
        raise ContractViolation("UNEXPECTED_HYPOTHESIS")
    elif not args.get("targets") and not args.get("instruction"):
        raise ContractViolation("EXPLORATION_TARGET_REQUIRED")
    if actor in {GENERAL, VERIFIER, SCOPING} and target not in {VERIFIER, SCOPING}:
        raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
    targets = message_pins(
        tx,
        case_id,
        actor,
        args.get("targets", ()),
        resolve,
        kind="topology" if target in {VERIFIER, SCOPING} else None,
    )
    return {
        "hypothesis": hypothesis,
        "targets": list(dict.fromkeys(targets)),
        "instruction": args.get("instruction"),
    }


def _report(tx, case_id, actor, rid, args, resolve, validate_report):
    if rid not in dict(delivered_messages(tx, case_id, actor)):
        raise ValueError("REQUEST_NOT_DELIVERED")
    original = tx.message(case_id, rid)
    if original.get("hypothesis"):
        if validate_report is None:
            raise ValueError("POLICY_DENIED")
        return validate_report(tx, case_id, actor, rid, args, resolve=resolve)
    for key in ("coverage", "verdict"):
        if args.get(key):
            raise ContractViolation("UNEXPECTED_" + key.upper())
    if not args.get("references") and not args.get("reason"):
        raise ContractViolation("REPORT_CONTENT_REQUIRED")
    return {
        "reason": args.get("reason"),
        "references": message_pins(
            tx,
            case_id,
            actor,
            args.get("references", ()),
            resolve,
            kind="topology" if actor == SCOPING else None,
        ),
    }


def _reuse(tx, case_id, actor, target, payload, relations):
    for rid, parties in relations.items():
        if parties != (actor, target):
            continue
        prior = tx.message(case_id, rid)
        if (
            prior.get("hypothesis") == payload["hypothesis"]
            and prior.get("instruction") == payload["instruction"]
            and set(prior["targets"]) == set(payload["targets"])
        ):
            confirmed = rid in dict(delivered_messages(tx, case_id, target))
            return {
                "request_id": rid,
                "request_status": "OPEN",
                "reused": True,
                "delivery_status": "DELIVERED" if confirmed else "PENDING",
            }


def send(
    tx, case_id, actor, name, args, roles, authorize, resolve, validate_report, *, forced=False
):
    relations = tx.relations(case_id)
    rid = args.get("request_id")
    if rid:
        if rid not in relations:
            raise ValueError("REQUEST_CLOSED")
        caller, callee = relations[rid]
        sender, target = (callee, caller) if name == "report" else (caller, callee)
        if sender != actor:
            raise ValueError("POLICY_DENIED")
    else:
        target = _RECIPIENTS.get(args["receiver"], args["receiver"])
        if target not in roles.ids():
            raise ValueError("INVALID_TARGET")
        if target == actor:
            raise ValueError("SELF_TARGET")
    if name == "handoff" and (
        tx.execution(case_id)[0] != actor or (actor == SCOPING and target != GENERAL)
    ):
        raise ValueError("POLICY_DENIED")
    if not authorize(tx, case_id, actor, "cancel" if name == "cancel_request" else name, target):
        raise ValueError("POLICY_DENIED")
    row = tx.instances(case_id).get(target)
    if row is not None and row["status"] == "DONE":
        raise ValueError("TARGET_UNAVAILABLE")
    if name == "cancel_request":
        close_request(
            tx,
            case_id,
            actor,
            rid,
            target,
            outcome="CANCELLED",
            reason_code="CALLER_CANCELLED",
            **({"reason": args["reason"]} if args.get("reason") else {}),
        )
        return {"request_id": rid}

    if name == "request":
        payload = _request(tx, case_id, actor, target, args, resolve)
    elif name == "report":
        payload = _report(tx, case_id, actor, rid, args, resolve, validate_report)
    else:
        refs = args.get("references", ())
        if name == "handoff" and not refs and not forced:
            raise ContractViolation("HANDOFF_REFERENCES_REQUIRED")
        if name == "inform" and not refs and not args.get("note"):
            raise ContractViolation("INFORM_CONTENT_REQUIRED")
        payload = {
            "references": message_pins(
                tx,
                case_id,
                actor,
                refs,
                resolve,
                kind="topology" if actor == SCOPING and name == "handoff" else None,
            )
        }
        if args.get("note"):
            payload["note"] = args["note"]

    pins = [*payload.get("references", ()), *payload.get("targets", ())]
    if payload.get("hypothesis") and name == "request":
        pins.append(payload["hypothesis"])
    if not all(authorize(tx, case_id, actor, "disclose", (target, pin)) for pin in pins):
        raise ValueError("REFERENCE_DENIED")
    if row is None:
        tx.add_instance(case_id, target, fingerprint=roles.get(target).configuration_fingerprint)
    if not authorize(tx, case_id, target, "receive", actor):
        raise ValueError("POLICY_DENIED")
    if name == "request" and (prior := _reuse(tx, case_id, actor, target, payload, relations)):
        return prior
    if name == "handoff":
        if not authorize(tx, case_id, target, "accept_handoff", actor) or not authorize(
            tx, case_id, target, "invoke", target
        ):
            raise ValueError("POLICY_DENIED")
        tx.transfer_owner(case_id, actor, target)
    mid = tx.next_request_id(case_id) if name == "request" else "m:" + token_urlsafe(9)
    tx.add_message(case_id, mid, name.upper(), actor, target, payload, rid)
    if name == "report":
        close_request(tx, case_id, actor, rid, target, outcome="REPORTED", message_id=mid)
        return {"message_id": mid, "request_id": rid}
    if name == "request":
        tx.open_request(case_id, mid, actor, target)
    seq = tx.record(case_id, kind="sent", actor=actor, message_id=mid)
    tx.enqueue(case_id, target, seq)
    if name == "request":
        return {
            "request_id": mid,
            "request_status": "OPEN",
            "reused": False,
            "delivery_status": "PENDING",
        }
    return {"message_id": mid}
