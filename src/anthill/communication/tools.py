"""Atomic communication and delegation inside the Host dispatch savepoint."""

from secrets import token_urlsafe

from pydantic import Field

from anthill.case.ledger import initialize_ledger
from anthill.communication.messages import COMMUNICATION_ACTIONS, SCOPING_REPORT_REFERENCES, VERIFICATION_FIELDS
from anthill.contracts.base import ProposalText, StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue
from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivered_messages, delivered_requests, replyable_requests
from anthill.host.instances import ROOT_TASK, create_agent
from anthill.host.policy import (
    ReportReferencesDenied,
    handoff_pins,
    message_pin_resolver,
    message_pins,
)


class Cancel(StrictModel):
    """Withdraw one open outbound request. Success closes it and returns its ID."""

    request_id: ProposalText = Field(description="Your open outbound request ID.")
    reason: ProposalText | None = Field(None, description="Optional withdrawal reason.")


MESSAGE_TOOLS = {**COMMUNICATION_ACTIONS, "cancel_request": Cancel}
_RECIPIENTS = {"GDA": GENERAL, "HVA": VERIFIER, "Scoping": SCOPING}


_HVA_FIELDS = (
    "Provide coverage, verdict and reason for the requested version. Cite distinct current "
    "delivered grounded Claims in references unless the verdict is UNDETERMINED."
)
_REQUEST_ERRORS = {
    "HYPOTHESIS_REQUIRED": ("hypothesis", "Select the exact delivered hypothesis version."),
    "UNEXPECTED_HYPOTHESIS": ("hypothesis", "Omit hypothesis. Use instruction for exploration."),
    "EXPLORATION_TARGET_REQUIRED": ("targets", "Supply a topology ID or an instruction."),
}
_REPLY_ERRORS = {
    "REQUEST_CLOSED", "REQUEST_NOT_DELIVERED", "REPORT_REQUIRES_FORMAL_REQUEST",
    "REPORT_REQUEST_NOT_DELIVERED", "POLICY_DENIED",
}
_REPORT_ERRORS = {
    "COVERAGE_REQUIRED": ("coverage", _HVA_FIELDS),
    "VERDICT_REQUIRED": ("verdict", _HVA_FIELDS),
    "REASON_REQUIRED": ("reason", _HVA_FIELDS),
    "REPORT_EVIDENCE_DENIED": ("references", _HVA_FIELDS),
    "REPORT_SELF_REFUTATION_CONFLICT": ("verdict", "Review your REFUTES before full support."),
    "REPORT_TARGET_MISMATCH": (
        "request_id", "Reply to the open REQUEST for the exact hypothesis version delivered with it."
    ),
    "UNEXPECTED_COVERAGE": ("coverage", "Omit coverage and verdict for Scoping."),
    "UNEXPECTED_VERDICT": ("verdict", "Omit coverage and verdict for Scoping."),
    "REPORT_CONTENT_REQUIRED": ("reason", "Provide a reason or topology references for Scoping."),
    "REFERENCE_DENIED": ("references", "Use current delivered references authorized for sharing."),
    "AMBIGUOUS_REFERENCE": ("references", "Select a unique delivered topology node or edge ID."),
}


def correctable_report(event):
    return event["name"] == "report" and event["outcome"] == "REJECTED" and (
        event["reason_code"] in _REPORT_ERRORS.keys() - {"REPORT_TARGET_MISMATCH"}
        or event["reason_code"] in {"REQUEST_CLOSED", "INVALID_ACTION", "json_invalid", "duplicate_json_key"}
    )


def communication_rejection(feedback, actor, tx, case_id, name, args):
    code = feedback["reason_code"]
    role = tx.instances(case_id)[actor]["capability"]
    if name == "cancel_request":
        if code in {"REQUEST_CLOSED", "POLICY_DENIED", "TARGET_UNAVAILABLE"} or any(
            row.get("field_path") == "request_id" for row in feedback.get("detail", ())
        ):
            outbound = [rid for rid, (sender, _) in tx.relations(case_id).items()
                        if sender == actor]
            feedback["detail"] = [{
                "field_path": "request_id", "open_requests": outbound,
                "next_step": ("Not cancelled. Select your matching open outbound request."
                              if outbound else "No open outbound request. Do not repeat cancellation."),
            }]
        return
    if name == "inform" and code == "INFORM_CONTENT_REQUIRED":
        feedback["detail"] = [{"field_path": "note", "next_step": "Supply note or references. Nothing sent."}]
        return
    if name == "handoff" and code == "HANDOFF_REFERENCES_REQUIRED":
        feedback["guidance"] = "No transfer. Select current physical topology references for GDA."
        return
    if name in {"request", "inform", "handoff"} and (
        code in {"SELF_TARGET", "INVALID_TARGET", "REQUEST_TARGET_ROLE_DENIED", "TARGET_UNAVAILABLE"}
        or (name == "handoff" and code == "POLICY_DENIED")
    ):
        if name == "request":
            guidance = {
                GENERAL: "Choose Scoping or HVA.", VERIFIER: "Choose Scoping.",
                SCOPING: "No request target is available to Scoping.",
            }.get(role, "Choose another available role.")
        elif name == "handoff":
            guidance = "Only the Scoping owner may transfer to GDA. No transfer occurred."
        else:
            guidance = {
                GENERAL: "Choose Scoping or a uniquely available assigned HVA.",
                VERIFIER: "Choose the requesting GDA or Scoping.",
                SCOPING: "Choose GDA.",
            }.get(role, "Choose another available role.")
        if code == "TARGET_UNAVAILABLE":
            receiver = args.get("receiver")
            if (name == "request" and role == GENERAL
                    and _RECIPIENTS.get(receiver, receiver) == VERIFIER):
                guidance = ("You cannot currently request independent verification again for "
                            "this hypothesis. No request was sent and no REPORT was produced. "
                            "The hypothesis remains unverified by this attempt.")
            else:
                guidance = "Target unavailable or ambiguous. " + guidance
        feedback["detail"] = [{"field_path": "receiver", "next_step": guidance}]
        return
    if name == "request":
        if issue := _REQUEST_ERRORS.get(code):
            field, guidance = issue
            feedback["detail"] = [{"field_path": field, "next_step": guidance}]
        return
    if name != "report":
        return
    if code in _REPLY_ERRORS or any(
        row.get("field_path") == "request_id" for row in feedback.get("detail", ())
    ):
        delivered = delivered_requests(tx, case_id, actor)
        inbound = replyable_requests(tx, case_id, actor, delivered)
        guidance = ("No request was closed. Explicitly select the matching open inbound request_id." if inbound else
                    "No delivered request is open for reply. Use inform for additional findings "
                    "or wait if you have no further work.")
        details = [{"field_path": "request_id", "open_requests": inbound, "next_step": guidance}]
        if inbound:
            details.extend(row for row in feedback.get("detail", ())
                           if row.get("field_path") != "request_id")
        feedback["detail"] = details
        if not inbound or code != "INVALID_ACTION":
            return
    if (code in {"COVERAGE_REQUIRED", "VERDICT_REQUIRED", "REASON_REQUIRED", "INVALID_ACTION"}
            and tx.instances(case_id)[actor]["capability"] == VERIFIER
            and (not args.get("request_id")
                 or args["request_id"] == tx.active_request(case_id, actor))):
        detail = list(feedback.get("detail", ()))
        missing = [key for key in VERIFICATION_FIELDS if not args.get(key)
                   and not any(row["field_path"] == key for row in detail)]
        if missing:
            detail.append({
                "field_path": missing[0], "missing_fields": missing,
                "next_step": f"Supply {', '.join(missing)} for this verification. " + _HVA_FIELDS,
            })
        if detail:
            feedback["detail"] = detail
            return
    if issue := _REPORT_ERRORS.get(feedback["reason_code"]):
        field, guidance = issue
        if tx.instances(case_id)[actor]["capability"] == SCOPING and feedback["reason_code"] == "REFERENCE_DENIED":
            guidance = SCOPING_REPORT_REFERENCES
        detail = {"field_path": field, "next_step": guidance}
        if prior := feedback.get("detail"):
            feedback["detail"] = [
                {**row, "invalid_field": row["field_path"],
                 "next_step": row.get("message", guidance) if role == VERIFIER else guidance}
                for row in prior
            ]
        else:
            feedback["detail"] = [detail]


def close_request(tx, case_id, actor, request, recipient, *, outcome, **detail):
    callee = recipient if outcome == "CANCELLED" else actor
    tx.close_request(case_id, request, callee)
    seq = tx.record(
        case_id, kind="closed", actor=actor, request_id=request, outcome=outcome, **detail
    )
    tx.enqueue(case_id, recipient, seq)


def _request(tx, case_id, actor, target, args, resolve):
    role = tx.instances(case_id)[actor]["capability"]
    hypothesis = args.get("hypothesis")
    if role in {GENERAL, VERIFIER, SCOPING} and target not in {VERIFIER, SCOPING}:
        raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
    if target == VERIFIER:
        if role != GENERAL:
            raise ContractViolation("REQUEST_TARGET_ROLE_DENIED")
        if not hypothesis:
            raise ContractViolation("HYPOTHESIS_REQUIRED")
        (hypothesis,) = message_pins(tx, case_id, actor, [hypothesis], resolve, kind="hyp")
    elif hypothesis:
        raise ContractViolation("UNEXPECTED_HYPOTHESIS")
    elif not args.get("targets") and not args.get("instruction"):
        raise ContractViolation("EXPLORATION_TARGET_REQUIRED")
    targets = message_pins(
        tx,
        case_id,
        actor,
        args.get("targets", ()),
        resolve,
        kind="topology" if target in {VERIFIER, SCOPING} else None, field="targets",
    )
    references = args.get("references", ())
    for index, ref in enumerate(references):
        if not ref.startswith("E") or not ref[1:].isdigit():
            raise ReferenceIssue("REFERENCE", "DENIED", f"references[{index}]", ref,
                                 guidance="Use authorized Evidence IDs or omit references.")
    return {
        **({"references": message_pins(tx, case_id, actor, references, resolve)}
           if references else {}),
        "hypothesis": hypothesis,
        "targets": targets,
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
    kind = "topology" if tx.instances(case_id)[actor]["capability"] == SCOPING else None
    bind = message_pin_resolver(tx, case_id, actor, resolve, kind=kind)
    pins, issues = [], []
    for i, ref in enumerate(args.get("references", ())):
        try:
            pins.append(bind(i, ref))
        except ReferenceIssue as error:
            issues.append(error)
    if issues:
        raise ReportReferencesDenied(issues)
    return {"reason": args.get("reason"), "references": pins}


def _reuse(tx, case_id, actor, target, payload, relations):
    for rid, parties in relations.items():
        if parties != (actor, target):
            continue
        prior = tx.message(case_id, rid)
        if (
            prior.get("hypothesis") == payload["hypothesis"]
            and prior.get("instruction") == payload["instruction"]
            and set(prior.get("references", ())) == set(payload.get("references", ()))
            and set(prior["targets"]) == set(payload["targets"])
        ):
            confirmed = rid in dict(delivered_messages(tx, case_id, target))
            return {
                "request_id": rid,
                "request_status": "OPEN",
                "reused": True,
                "delivery_status": "DELIVERED" if confirmed else "PENDING",
            }


class HandoffReferencesDenied(ContractViolation):
    def __init__(self, detail):
        super().__init__("REFERENCE_DENIED")
        self.detail = detail


def send(
    tx, case_id, actor, name, args, roles, authorize, resolve, validate_report, *, forced=False
):
    relations = tx.relations(case_id)
    rows = tx.instances(case_id)
    role = rows[actor]["capability"]
    task_id = rows[actor]["task_id"]
    binding = None
    payload = None
    rid = args.get("request_id")
    if rid:
        if rid not in relations:
            raise ValueError("REQUEST_CLOSED")
        caller, callee = relations[rid]
        sender, target = (callee, caller) if name == "report" else (caller, callee)
        if sender != actor:
            # A foreign request must be indistinguishable from an unknown ID.
            raise ValueError("REQUEST_CLOSED" if name == "report" else "POLICY_DENIED")
        recipient = rows[target]["capability"]
    else:
        recipient = _RECIPIENTS.get(args["receiver"], args["receiver"])
        if recipient not in roles.ids():
            raise ValueError("INVALID_TARGET")
        if recipient == role:
            raise ValueError("SELF_TARGET")
        if name == "handoff" and (
            tx.execution(case_id)[0] != actor or role in {GENERAL, VERIFIER}
            or (role == SCOPING and recipient != GENERAL)
        ):
            raise ValueError("POLICY_DENIED")
        if role == SCOPING and recipient == GENERAL:
            task_id = ROOT_TASK
        if name == "request":
            payload = _request(tx, case_id, actor, recipient, args, resolve)
            if recipient == VERIFIER:
                binding = payload["hypothesis"].rpartition("@")[0]
        # Role addressing must never pick an arbitrary same-role instance.
        matches = [key for key, item in rows.items() if item["capability"] == recipient
                   and (recipient == SCOPING or item["task_id"] == task_id)
                   and (recipient != VERIFIER or item["status"] != "DONE")
                   and (binding is None or item["hypothesis_id"] == binding)]
        if role == VERIFIER and recipient == GENERAL and name == "inform":
            current = tx.active_request(case_id, actor)
            if current:
                matches = [key for key in matches if key == relations[current][0]]
        if len(matches) > 1:
            raise ValueError("TARGET_UNAVAILABLE")
        target = next(iter(matches), None)
    if not authorize(tx, case_id, actor, "cancel" if name == "cancel_request" else name, recipient):
        raise ValueError("POLICY_DENIED")
    row = rows.get(target)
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

    scoping_handoff = role == SCOPING and name == "handoff"
    excluded = []
    if name == "report":
        payload = _report(tx, case_id, actor, rid, args, resolve, validate_report)
    elif payload is None:
        refs = args.get("references", ())
        if name == "handoff" and not refs and not forced:
            raise ContractViolation("HANDOFF_REFERENCES_REQUIRED")
        if name == "inform" and not refs and not args.get("note"):
            raise ContractViolation("INFORM_CONTENT_REQUIRED")
        if scoping_handoff:
            selected, excluded = handoff_pins(tx, case_id, actor, recipient, refs, authorize)
            if not selected and not forced:
                raise HandoffReferencesDenied(excluded)
            payload = {"references": selected}
        else:
            payload = {"references": message_pins(tx, case_id, actor, refs, resolve)}
        if args.get("note"):
            payload["note"] = args["note"]

    if not scoping_handoff:
        for field in ("references", "targets", "hypothesis"):
            if not payload.get(field) or (field == "hypothesis" and name != "request"):
                continue
            pins = [payload[field]] if field == "hypothesis" else payload[field]
            issues = []
            for i, pin in enumerate(pins):
                if not authorize(tx, case_id, actor, "disclose", (recipient, pin)):
                    path = field if field == "hypothesis" else f"{field}[{i}]"
                    ref = args[field] if field == "hypothesis" else args[field][i]
                    issue = ReferenceIssue(
                        "REFERENCE", "DENIED", path, ref,
                        guidance="Use a reference authorized for this recipient.",
                    )
                    if name != "report":
                        raise issue
                    issues.append(issue)
            if issues:
                raise ReportReferencesDenied(issues)
            if name == "request" and field != "hypothesis":
                payload[field] = list(dict.fromkeys(pins))
    if row is None:
        if recipient == VERIFIER and (name != "request" or task_id is None):
            raise ValueError("TARGET_UNAVAILABLE")
        if recipient == GENERAL:
            if role != SCOPING or name not in {"handoff", "inform"}:
                raise ValueError("TARGET_UNAVAILABLE")
            tx.add_task(case_id, task_id, ())
        if recipient == SCOPING:
            task_id = None
        target = create_agent(
            tx, case_id, roles.get(recipient), task_id=task_id, hypothesis_id=binding,
        ).agent_id
    if not authorize(tx, case_id, target, "receive", actor):
        raise ValueError("POLICY_DENIED")
    if name == "request" and (prior := _reuse(tx, case_id, actor, target, payload, relations)):
        return prior
    if name == "handoff":
        if not authorize(tx, case_id, target, "accept_handoff", actor) or not authorize(
            tx, case_id, target, "invoke", recipient
        ):
            raise ValueError("POLICY_DENIED")
        if scoping_handoff:
            tx.set_task_scope(case_id, task_id, tuple(payload["references"]))
            # Host archive-text policy only. This neither invokes nor grants a read tool.
            allow_text = authorize(tx, case_id, target, "menu", "read_observation")
            initialize_ledger(tx, case_id, task_id, payload["references"], allow_text=allow_text)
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
    if name == "inform":
        return {"message_id": mid, "delivery_status": "PENDING"}
    if excluded:
        return {
            "message_id": mid, "transferred": True,
            "guidance": "Ownership transferred. The listed references were excluded.",
            "detail": [{**item, "next_step": "Excluded from the completed transfer."}
                       for item in excluded],
        }
    return {"message_id": mid, "transferred": True}
