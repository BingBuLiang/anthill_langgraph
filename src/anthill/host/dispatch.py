"""Atomic execution and task ownership. No model or external I/O in these transactions."""

from re import fullmatch
from secrets import token_urlsafe
from time import time

from pydantic import ValidationError

from anthill.communication.messages import ACTIONS, resolve_receiver
from anthill.case.records import CaseStatus
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.host.budget import BudgetLedger
from anthill.host.diagnosis_context import RESULT_WRITE_EVENTS, result_feedback, saved_result_coverage
from anthill.case.decision import candidate_for
from anthill.reasoning.result_proposals import result_field
from anthill.evidence.references import ReferenceIssue
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import native_action
from anthill.host.history import COGNITION_WRITE_TOOLS, SCOPING, material_delivered
from anthill.host.observation_citations import observation_citation
from anthill.host.report_authority import GENERAL, VERIFIER, request_targets
from anthill.host.resources import BudgetResource
from anthill.host.validation import validation_detail
from anthill.network.cli_policy import cli_admission_issue
from anthill.network.errors import CliCommandDenied


CLOSING_TOOLS = frozenset({"save_diagnosis", "finish"})

_PUBLIC_PERMISSION_GUIDANCE = {
    "ARCHIVE_CURSOR_INVALID": "Restart the search or use the cursor returned for the same query.",
    "ARCHIVE_SOURCE_STALE": "Obtain current authorized evidence before restoring this text.",
    "ARCHIVE_SOURCE_UNAVAILABLE": "Use another authorized observation or obtain current evidence.",
    "ARCHIVE_TEXT_DISABLED": "Raw archive text is unavailable; use authorized structured evidence.",
    "DEVICE_OUTSIDE_SCOPE": "Choose a device in readable_devices and an authorized operation.",
    "EVIDENCE_UNAVAILABLE": "Use a current evidence reference available to you.",
    "EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE": (
        "inspect_evidence accepts an Evidence Fact reference, not a Span. For original text, "
        "reuse the delivered Span or call read_observation with its authorized observation and range."
    ),
    "OBSERVATION_REQUIRES_OBSERVATION_TOOL": (
        "Use read_observation for original output or recall_context for authorized observation metadata. "
        "Use inspect_evidence only with an Evidence Fact reference."
    ),
    "RECALL_CURSOR_INVALID": "Restart recall_context or use the cursor returned for the same target.",
    "RECALL_UNAVAILABLE": "Use a visible message, own turn or exact material reference.",
    "USE_READ_CLI": "For CLI reads, use read_cli with device, command, and purpose.",
}


def start(tx, case_id, root, roles, authorize, limits, quotas, *, budget=None):
    """Bind the existing Case and its authorized execution ledger once."""
    case = tx.get(case_id)
    owner, _ = tx.execution(case_id)
    if owner:
        return owner
    definition = roles.get(root)
    if case.status != CaseStatus.CREATED or not authorize(tx, case_id, None, "start", root):
        raise ContractViolation("INVALID_ROOT")
    if "inbox_capacity" in limits and (
        type(limits["inbox_capacity"]) is not int or limits["inbox_capacity"] < 1
    ):
        raise ContractViolation("INVALID_LIMITS")
    actor = definition.definition_id
    tx.add_instance(case_id, actor, fingerprint=definition.configuration_fingerprint)
    tx.replace(case.advance(CaseStatus.RUNNING), case.revision)
    tx.initialize_execution(case_id, actor, limits)
    ledger = budget if budget is not None else BudgetLedger(quotas)
    if actor == SCOPING:
        ledger.limits.setdefault(BudgetResource.LLM_REGULAR_CALL, None)
    tx.create_budget(case_id, ledger)
    tx.record(case_id, kind="started", actor=actor)
    return actor


def _close(tx, case_id, actor, request, recipient, *, outcome, **detail):
    """Close once against the original callee; only REPORT carries an Agent message."""
    callee = recipient if outcome == "CANCELLED" else actor
    tx.close_request(case_id, request, callee)
    seq = tx.record(case_id, kind="closed", actor=actor, request_id=request,
                    outcome=outcome, **detail)
    tx.enqueue(case_id, recipient, seq)


def terminate(tx, case_id, actor, reason):
    """A failed execution has a system outcome, never an Agent report."""
    row = tx.instances(case_id)[actor]
    if row["status"] == "DONE":
        return
    tx.change_status(case_id, actor, row["status"], "DONE")
    owner, _ = tx.execution(case_id)
    if actor == owner:
        case = tx.get(case_id)
        tx.replace(case.advance(CaseStatus.STOPPED), case.revision)
        outcome = {"CANCELLED": "CANCELLED", "TIMEOUT": "TIMEOUT"}.get(reason, "FAILED")
        tx.record(case_id, kind="stopped", actor=actor, outcome=outcome, reason_code=reason)
        return
    # One failed role can own zero, one or many requests. Its failure is not a REPORT.
    tx.record(case_id, kind="agent_failed", actor=actor, reason_code=reason)
    for ref, (caller, callee) in tx.relations(case_id).items():
        if callee == actor:
            _close(tx, case_id, actor, ref, caller, outcome="FAILED", reason_code=reason)
        elif caller == actor:
            _close(tx, case_id, actor, ref, callee, outcome="CANCELLED", reason_code=reason)


def drain_cleanup(tx, case_id):
    """Only the end of the Case closes every open request and stops all roles."""
    owner, _ = tx.execution(case_id)
    rows = tx.instances(case_id)
    if rows[owner]["status"] != "DONE":
        return
    for actor, row in rows.items():
        if row["status"] != "DONE":
            tx.change_status(case_id, actor, row["status"], "DONE")
    for ref, (_, callee) in tx.relations(case_id).items():
        tx.close_request(case_id, ref, callee)
        tx.record(case_id, kind="closed", actor=callee, request_id=ref,
                  outcome="CANCELLED", reason_code="CASE_TERMINAL")


def _pins(tx, case_id, actor, args, resolve, *, handoff_to=None, authorize=None):
    pins = []
    for ref in args.get("references", ()):
        if handoff_to is not None and ref.startswith("obs:"):
            def current(pin):
                if authorize(tx, case_id, actor, "disclose", (handoff_to, pin)):
                    return resolve(tx, case_id, actor, pin)

            pin = observation_citation(
                tx, case_id, ref, material_delivered(tx, case_id, actor), current,
            )
        else:
            pin = resolve(tx, case_id, actor, ref)
        if not isinstance(pin, str) or not pin:
            raise ValueError("REFERENCE_DENIED")
        pins.append(pin)
    return pins


def finish_result_field(tx, case_id, actor, args, error):
    refs = args.get("references", ())
    ref = error.details.get("result_ref") or (refs[0] if len(refs) == 1 else None)
    saved = candidate_for(tx, case_id, ref) if ref else None
    proposal = saved["proposal"] if saved and saved["actor"] == actor else None
    return result_field(error.field, proposal)


def _finish(tx, case_id, actor, args, identity, admit_finish, authorize):
    """A single BEGIN IMMEDIATE snapshot covers admission and finalization."""
    owner, limits = tx.execution(case_id)
    if owner != actor or admit_finish is None or not authorize(tx, case_id, actor, "finish", actor):
        raise ValueError("POLICY_DENIED")
    _, pending = result_feedback(tx.diagnosis_events(case_id), actor)
    _, reply, _ = tx.turn(case_id, identity[0])
    if pending or any(call["function"]["name"] in RESULT_WRITE_EVENTS for call in reply["tool_calls"]):
        raise ReferenceIssue(
            "RESULT", "FEEDBACK_PENDING", "references", "",
            guidance="Submit FINISH in a separate model turn after receiving coverage feedback for saved Results.",
        )
    basis = tx.changes
    result = admit_finish(tx, case_id, actor, args["content"], args["references"], identity)
    if tx.changes != basis or tx.execution(case_id)[0] != actor:
        raise ContractViolation("ADMISSION_CHANGED")
    if result is None:
        raise ContractViolation("ADMISSION_REJECTED")
    if time() >= limits["deadline"]:
        raise ContractViolation("DEADLINE_REACHED")
    tx.complete(case_id, actor, result, identity)
    if not tx.change_status(case_id, actor, "RUNNING", "DONE"):
        raise ContractViolation("INACTIVE_TURN")
    return {}


def _send(tx, case_id, actor, name, args, roles, authorize, resolve, validate_report):
    owner, _ = tx.execution(case_id)
    relations = tx.relations(case_id)
    primitive = "cancel" if name == "cancel_request" else name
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
        _close(tx, case_id, actor, request, target,
               outcome="CANCELLED", reason_code="CALLER_CANCELLED",
               **({"reason": args["reason"]} if args.get("reason") else {}))
        return {"request_id": request}
    pins = _pins(tx, case_id, actor, args, resolve,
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
    if name == "request":
        # Compare only authorized, resolved pins. Preserve the first message's reference order.
        pins = [pin for pin in dict.fromkeys(pins) if pin not in targets]
        bindings = set(pins)
        for ref, parties in relations.items():
            if parties != (actor, target):
                continue
            prior = tx.message(case_id, ref)
            if (prior["content"] == args["content"] and set(prior["references"]) == bindings
                    and set(prior.get("targets", ())) == set(targets)):
                delivered = any(
                    e.get("message_id") == ref for _, e in tx.confirmed(case_id, target)
                )
                return {
                    "request_id": ref, "request_status": "OPEN", "reused": True,
                    "delivery_status": "DELIVERED" if delivered else "PENDING",
                }
    if name == "handoff":
        if not authorize(tx, case_id, target, "accept_handoff", actor) or not authorize(
            tx, case_id, target, "invoke", target
        ):
            raise ValueError("POLICY_DENIED")
        tx.transfer_owner(case_id, actor, target)
    identity = ("r:" if name == "request" else "m:") + token_urlsafe(9)
    tx.add_message(case_id, identity, name.upper(), actor, target, body, pins, request, targets=targets)
    if name == "report":
        _close(tx, case_id, actor, request, target, outcome="REPORTED", message_id=identity)
        return {"message_id": identity, "request_id": request}
    if name == "request":
        tx.open_request(case_id, identity, actor, target)
    seq = tx.record(case_id, kind="sent", actor=actor, message_id=identity)
    tx.enqueue(case_id, target, seq)
    if name == "request":
        return {"request_id": identity, "request_status": "OPEN", "reused": False,
                "delivery_status": "PENDING"}
    return {"message_id": identity}


def dispatch(
    tx, case_id, turn, ordinal, *, roles, authorize, resolve, tools=None,
    validate_report=None, admit_finish=None,
):
    """Only the persisted response supplies the actor and original action arguments."""
    actor, reply, finished = tx.turn(case_id, turn)
    prior = tx.actions(case_id, turn)
    if 0 <= ordinal < len(prior):
        return prior[ordinal]
    if finished or reply is None or ordinal != len(prior) or ordinal >= len(reply["tool_calls"]):
        raise ContractViolation("INVALID_ACTION_IDENTITY")
    owner, limits = tx.execution(case_id)
    instances = tx.instances(case_id)
    if (instances[actor]["turn"] != turn or instances[actor]["status"] != "RUNNING"
            or instances[owner]["status"] == "DONE"):
        raise ContractViolation("INACTIVE_TURN")
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
        return None

    if tx.external_started(case_id, turn, ordinal):
        raise ContractViolation("EXTERNAL_ALREADY_STARTED")
    call = reply["tool_calls"][ordinal]
    name = call["function"]["name"]
    tools = tools or {}
    feedback: dict[str, object]
    try:
        invocation = tx.invocation(case_id, turn)
        handoff_only = actor == SCOPING and invocation.get("handoff")
        if handoff_only and name != "handoff":
            raise ContractViolation("HANDOFF_REQUIRED")
        if (actor == VERIFIER and name != "report"
                and invocation.get("report_opportunity") is True):
            raise ContractViolation("REPORT_REQUIRED")
        if invocation.get("closing") and name not in CLOSING_TOOLS:
            raise ContractViolation("CLOSING_ACTION_REQUIRED")
        if not authorize(tx, case_id, actor, "dispatch", name):
            raise ValueError("POLICY_DENIED")
        bindings = None
        if name in {"report", "cancel_request"}:
            bindings = tx.invocation(case_id, turn).get("bindings")
        name, args = native_action(
            call, tools, capability=instances[actor]["capability"], bindings=bindings,
        )
        if handoff_only and args["receiver"] != GENERAL:
            raise ValueError("INVALID_TARGET")
        with tx.savepoint():
            if name in (ACTIONS.keys() | {"cancel_request"}):
                if name == "wait":
                    result = {}
                elif name == "finish":
                    result = _finish(
                        tx, case_id, actor, args, (turn, call["id"]),
                        admit_finish, authorize,
                    )
                else:
                    result = _send(
                        tx, case_id, actor, name, args, roles, authorize, resolve,
                        validate_report,
                    )
                feedback = {"outcome": "ACCEPTED", **result}
            else:
                tool = tools[name]
                before = tx.changes if name == "save_diagnosis" else None
                value = tool[1](tx, case_id, actor, args)
                if tool[2:] == ("external",):
                    tx.record(case_id, kind="external_started", actor=actor, turn=turn,
                              ordinal=ordinal, name=name)
                    return value
                feedback = {"outcome": "EXECUTED", "result": value}
                if before is not None:
                    feedback.update(status="SAVED" if tx.changes != before else "UNCHANGED",
                                    **saved_result_coverage(tx, case_id, actor, value))
    except ValidationError as error:
        schema = tools[name][0]["function"]["parameters"] if name in tools else None
        feedback = {
            "outcome": "REJECTED", "reason_code": "INVALID_ACTION",
            "detail": validation_detail(error, schema, redact_unknown=True),
        }
        if (name == "save_diagnosis" and args.get("kind", "CONCLUDE") == "CONCLUDE"
                and "locations" not in args and not any(d.get("field_path") == "locations"
                                                         for d in feedback["detail"])):
            feedback["detail"] = [{
                "field_path": "locations", "error_type": "missing",
                "message": "Provide a fault location with supporting sources.",
                "next_step": "Add at least one fault location in locations. No Result was saved.",
            }, *feedback["detail"]]
    except ModelCallFailed as error:
        feedback = {"outcome": "REJECTED", "reason_code": "INVALID_ACTION"}
        if error.code in {"json_invalid", "duplicate_json_key"}:
            feedback.update(reason_code=error.code, detail=error.detail)
        elif error.detail:
            feedback["detail"] = error.detail
            # Keep existing repair guidance when a malformed pin fails before domain admission.
            first = error.detail[0]
            if name == "finish" and all(
                str(item["field_path"]).split("[")[0] == "results"
                and item["error_type"] in {"missing", "too_short", "string_pattern_mismatch"}
                for item in error.detail
            ):
                feedback["reason_code"] = "FINISH_PROPOSAL_REQUIRED"
                guidance = "Select at least one Result saved by save_diagnosis in finish.results."
                feedback["detail"] = [{
                    "code": feedback["reason_code"], "field_path": first["field_path"],
                    "message": guidance, "next_step": guidance, "repair": "FINISH",
                }]
            elif (name == "request" and first["error_type"] == "string_pattern_mismatch"
                  and str(first["field_path"]).startswith("targets[")):
                feedback["reason_code"] = "REQUEST_TARGET_UNAVAILABLE"
    except CliCommandDenied as error:
        asked = args.get("command") if name == "read_cli" else None
        issue = cli_admission_issue(error, requested=asked)
        assert issue is not None
        available = issue["allowed_commands"]
        guidance = "Choose a supported read-only command for this device."
        if len(available) > 4:
            base = (asked or "").partition("|")[0].strip().casefold()
            first = base.split()[0] if base else ""
            relevant = [cmd for cmd in available if cmd.casefold() == base]
            relevant.extend(cmd for cmd in available if first and cmd.casefold().split()[0] == first
                            and cmd not in relevant)
            issue["allowed_commands"] = relevant[:4]
            guidance = "Use list_commands to see the authorized catalog for this device."
        issue["guidance"] = guidance
        feedback = {"outcome": "REJECTED", "reason_code": error.code, "detail": [issue],
                    "result": {"status": "REJECTED", "code": "COMMAND_NOT_SUPPORTED",
                               "guidance": guidance}}
    except PermissionDenied as error:
        code = str(error)
        guidance = _PUBLIC_PERMISSION_GUIDANCE.get(code)
        feedback = {"outcome": "REJECTED", "reason_code": code if guidance else "POLICY_DENIED"}
        if guidance:
            feedback["guidance"] = guidance
    except BudgetExceeded:
        feedback = {"outcome": "REJECTED", "reason_code": "BUDGET_EXHAUSTED"}
    except ContractViolation as error:
        code = getattr(error, "code", str(error).partition(":")[0])
        feedback = {"outcome": "REJECTED", "reason_code": (
            code if isinstance(code, str) and fullmatch("[A-Z][A-Z0-9_]{1,95}", code)
            else "CONTRACT_DENIED"
        )}
        report_targets = name == "report" and code == "REPORT_REVIEWS_REQUIRED"
        if name in COGNITION_WRITE_TOOLS and isinstance(error, ReferenceIssue):
            feedback["detail"] = [{
                "stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
                "message": error.guidance[:480], **{key: error.details[key] for key in (
                    "allowed_fault_targets", "current_ref",
                ) if key in error.details},
            }]
        elif isinstance(error, ReferenceIssue) and not (name in {"save_diagnosis", "finish"} or report_targets):
            feedback["detail"] = [{
                "stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
                "message": error.guidance[:480] or "Select an authorized, delivered reference.",
            }]
        elif isinstance(error, ReferenceIssue):
            # Only REPORT coverage lists may carry references already delivered to this HVA.
            feedback["detail"] = [{
                "stage": "REFERENCE_VALIDATION", "code": feedback["reason_code"], "field_path": (finish_result_field(tx, case_id, actor, args, error) if name == "finish" else error.field)[:160],
                "message": str(error.details.get("message", error.guidance))[:1200],
                "next_step": error.guidance[:1200],
                **({"repair": error.details.get("repair", "FINISH" if name == "finish" else "Result")}
                   if not report_targets else {}),
                **({key: error.details[key] for key in ("result_ref", "unexplained_symptoms")
                    if key in error.details}),
                **({key: error.details[key] for key in (
                    "required_targets", "reviewed_targets", "missing_targets", "targets_withheld",
                ) if key in error.details} if report_targets else {}),
            }]
    except (DomainError, RuntimeError):
        if name in (ACTIONS.keys() | {"cancel_request"}):
            raise
        feedback = {"outcome": "FAILED", "reason_code": "TOOL_ERROR"}
    except ValueError as error:
        code = str(error)
        if code not in {
            "INVALID_ACTION", "INVALID_TARGET", "REQUEST_CLOSED", "POLICY_DENIED",
            "REFERENCE_DENIED", "REQUEST_NOT_DELIVERED", "SELF_TARGET", "TARGET_UNAVAILABLE",
        }:
            code = "INVALID_ACTION"
        feedback = {"outcome": "REJECTED", "reason_code": code}
    if name in {"save_diagnosis", "finish"} and feedback["outcome"] == "REJECTED":
        errors = []
        for issue in feedback.get("detail") or ({"field_path": "$"},):
            item = {
                "field": issue["field_path"], "code": issue.get("code") or feedback["reason_code"],
                "guidance": (issue.get("message") if feedback["reason_code"] == "CTBENCH_ANSWER_FIELDS" else None)
                or issue.get("next_step") or issue.get("message") or feedback.get("guidance")
                or "Review the available Results and correct the input before retrying.",
            }
            if issue.get("result_ref"):
                item["result"] = issue["result_ref"]
            if issue.get("unexplained_symptoms"):
                item["unexplained_symptoms"] = issue["unexplained_symptoms"]
            errors.append(item)
        feedback["result"] = {"status": "REJECTED", "errors": errors}
    if name in {"read_cli", "read_network_state", "cancel_request"} and feedback["outcome"] == "REJECTED":
        if "result" not in feedback:
            errors = [{
                "field": row.get("field_path") or "$",
                "code": row.get("code") or row.get("error_type") or feedback["reason_code"],
                "guidance": row.get("next_step") or row.get("message") or feedback.get("guidance")
                or "Use the authorized parameters and retry.",
            } for row in (feedback.get("detail") or ({},))]
            feedback["result"] = {"status": "REJECTED", "errors": errors}
    if name in COGNITION_WRITE_TOOLS and feedback["outcome"] == "REJECTED":
        errors = []
        for issue in feedback.get("detail") or ({"field_path": "$"},):
            field = issue.get("field_path") or "$"
            code = issue.get("code") or feedback["reason_code"]
            guidance = issue.get("next_step") or issue.get("message") or feedback.get("guidance") or (
                "Review the submitted fields and retry. Nothing from this batch was recorded."
            )
            if field.endswith(".reason") or issue.get("error_type") == "diagnosis_relation_reason_required":
                code, guidance = "RELATION_REASON_REQUIRED", "Explain why the finding supports or refutes the target."
            elif code.endswith("_STALE") and field in {"ref", "revise"}:
                code = "STALE_VERSION"
            elif code == "COGNITION_MATERIAL_NOT_DELIVERED":
                code = "SOURCE_UNAVAILABLE"
            errors.append({"field": field, "code": code, "guidance": guidance, **{
                key: issue[key] for key in ("allowed_fault_targets", "current_ref") if key in issue
            }})
        feedback["result"] = {"status": "REJECTED", "committed": False, "errors": errors}
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name, **feedback)
    tx.record(case_id, **event)
    return event


def complete_external(tx, case_id, turn, ordinal, commit, value, error):
    """Settle an authorized external read without reviving an ended instance."""
    actor, reply, ended = tx.turn(case_id, turn)
    if ended or not tx.external_started(case_id, turn, ordinal):
        raise ContractViolation("INACTIVE_TURN")
    owner, limits = tx.execution(case_id)
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
    rows = tx.instances(case_id)
    late = rows[owner]["status"] == "DONE" or rows[actor]["status"] == "DONE"
    if late:
        error = "LATE_RETURN"
    try:
        with tx.savepoint():
            result = commit(tx, value, error)
    except (ValueError, RuntimeError, DomainError):
        error = "TOOL_ERROR"
    if late:
        tx.record(case_id, kind="late_return", actor=actor, turn=turn, ordinal=ordinal)
        return None
    feedback = ({"outcome": "FAILED", "reason_code": error}
                if error else {"outcome": "EXECUTED", "result": result})
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal,
                 name=reply["tool_calls"][ordinal]["function"]["name"], **feedback)
    tx.record(case_id, **event)
    return event
