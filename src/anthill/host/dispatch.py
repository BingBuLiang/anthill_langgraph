"""Atomic execution and task ownership. No model or external I/O in these transactions."""

import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from re import fullmatch
from sqlite3 import DatabaseError
from time import time

from pydantic import ValidationError

from anthill.case.ledger import LedgerRejected
from anthill.case.records import CaseStatus, current_epochs
from anthill.case.tools import (
    RESULT_WRITE_EVENTS,
    diagnosis_validation,
    finish_validation,
    result_feedback,
    result_reference,
    result_rejection,
)
from anthill.communication.tools import (
    MESSAGE_TOOLS,
    HandoffReferencesDenied,
    close_request,
    communication_rejection,
    send,
)
from anthill.context.feedback import REPEATED_DENIAL, rejection_signature
from anthill.context.tools import PERMISSION_GUIDANCE as CONTEXT_GUIDANCE
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.coverage import range_gaps
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.search import SearchSourcesDenied
from anthill.evidence.sources import delivered_archive_ranges
from anthill.evidence.tools import PERMISSION_GUIDANCE as EVIDENCE_GUIDANCE
from anthill.evidence.tools import EvidenceRangeError, ReadObservation, explain_empty_range
from anthill.evidence.windows import cached_window
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.cognition_refs import bind_refs
from anthill.host.coverage import complete_coverage, outstanding_work
from anthill.host.exceptions import BudgetExceeded, ModelCallFailed
from anthill.host.history import COGNITION_WRITE_TOOLS, GENERAL, SCOPING, VERIFIER, formal_request, request_execution
from anthill.host.instances import ROOT_TASK, create_agent
from anthill.host.policy import authorized_stdout
from anthill.host.tools import ACTIONS, enabled_actions, tool_arguments, validate_action
from anthill.tools import FeedbackError, ToolFeedback
from anthill.tools.registry import feedback_metadata, is_external_entry, is_feedback_entry
from anthill.host.validation import protocol_issue, rejection_result, validation_detail
from anthill.network.errors import CliCommandDenied
from anthill.network.tools import PERMISSION_GUIDANCE as NETWORK_GUIDANCE
from anthill.network.tools import cli_rejection
from anthill.reasoning.tools import cognition_reference, cognition_rejection

REPEATED_READ = "REPEATED_READ_NO_NEW_MATERIAL"
_PUBLIC_PERMISSION_GUIDANCE = EVIDENCE_GUIDANCE | NETWORK_GUIDANCE | CONTEXT_GUIDANCE
_REJECTION_GUIDANCE = {
    "HANDOFF_REQUIRED": "Only handoff is available this turn. Call handoff with receiver GDA "
                        "and physical topology references. Use references: [] if none.",
    "STATIC_REPLAY_CATALOG_UNAVAILABLE": "No command catalog is available for this device. "
                                         "Use existing observations or another readable device.",
    "MODEL_CASE_CONTEXT_CHANGED": "The case changed after this turn began. Review the latest "
                                  "case context before submitting an updated action.",
    "TOPOLOGY_CONTEXT_CHANGED": "The topology changed after this turn began. Refresh the "
                                "affected nodes and edges with query_topology before retrying.",
    "ARCHIVE_INVALID_UTF8_RANGE": "The range splits a UTF-8 character. Use complete lines.",
    "ARCHIVE_SOURCE_CHANGED": "The captured output changed. Obtain a current observation.",
    "FINISH_ROOT_REQUIRED": "Only the main investigation can finish. Report your findings "
                            "to the requesting agent.",
    "POLICY_DENIED": "This action is unavailable in your current scope. Choose a tool from "
                     "the current menu and use only authorized inputs.",
}
_TOOL_FAILURE = {
    "outcome": "FAILED", "reason_code": "TOOL_ERROR",
    "guidance": "The tool failed internally. No input correction is known. Check existing results "
                "or try another source. This failure provides no evidence about network state.",
}


def _public_failure(message, *, path=None, errors=None):
    if errors is None and path is not None:
        errors = [FeedbackError(path=path, message=message)]
    return ToolFeedback(status="FAILED", message=message, errors=errors).wire()


def _feedback_rejection(error, name, args, schema=None):
    """Build Host admission feedback for a feedback-contract tool from the error fact."""
    if isinstance(error, ModelCallFailed):
        details = [item for item in error.detail if isinstance(item, dict)]
        errors = [
            FeedbackError(
                path=str(item["field_path"]) if item.get("field_path") else None,
                message=str(item.get("message") or "Correct this tool input before retrying."),
            )
            for item in details
        ]
        message = (
            errors[0].message if len(errors) == 1
            else "The tool call arguments were rejected. Correct each item in errors."
        )
        reason = error.code or "INVALID_ACTION"
        return "REJECTED", reason, ToolFeedback(
            status="FAILED", message=message, errors=errors or None,
        ).wire()
    if isinstance(error, ValidationError):
        errors = []
        for issue in error.errors(include_url=False):
            path = ".".join(str(part) for part in issue["loc"]) or "$"
            errors.append(FeedbackError(
                path=path,
                message=f"Invalid value for '{path}'. Use the type and constraints declared by the tool schema.",
            ))
        message = "The tool call arguments do not match the tool schema. Correct the fields listed in errors."
        return "REJECTED", "INVALID_ACTION", ToolFeedback(
            status="FAILED", message=message, errors=errors,
        ).wire()
    if isinstance(error, PermissionDenied):
        code = str(error)
        message = (
            _PUBLIC_PERMISSION_GUIDANCE.get(code)
            or _REJECTION_GUIDANCE.get(code)
            or "This action is unavailable in the current scope. Choose an available tool and authorized inputs."
        )
        return "REJECTED", code, _public_failure(message)
    if isinstance(error, BudgetExceeded):
        return "REJECTED", "BUDGET_EXHAUSTED", _public_failure(
            "Insufficient budget. Do not repeat this operation or re-record evidence."
        )
    if isinstance(error, CliCommandDenied):
        return "REJECTED", "COMMAND_DENIED", _public_failure(
            "The requested command is denied by the current read policy. Choose an authorized command for this device."
        )
    if isinstance(error, ContractViolation):
        code = getattr(error, "code", str(error).partition(":")[0])
        message = (
            _REJECTION_GUIDANCE.get(code)
            or "Host admission rejected this action. Check the current case state, available tools, and input references before retrying."
        )
        return "REJECTED", code if fullmatch("[A-Z][A-Z0-9_]{1,95}", code or "") else "CONTRACT_DENIED", _public_failure(message)
    if isinstance(error, ValueError):
        code = str(error)
        message = _REJECTION_GUIDANCE.get(code)
        if code == "POLICY_DENIED":
            message = message or _REJECTION_GUIDANCE["POLICY_DENIED"]
        if message is None:
            message = "The tool call was rejected. Review required fields and the available tools before retrying."
        reason = code if fullmatch("[A-Z][A-Z0-9_]{1,95}", code) else "INVALID_ACTION"
        return "REJECTED", reason, _public_failure(message)
    message = _TOOL_FAILURE["guidance"]
    return "FAILED", "TOOL_ERROR", _public_failure(message)


def start(tx, case_id, root, roles, authorize, limits, quotas, *, budget=None):
    """Bind the existing Case and its authorized execution ledger once."""
    case = tx.get(case_id)
    owner, _ = tx.execution(case_id)
    if owner:
        return owner
    definition = roles.get(root)
    if (root == VERIFIER or case.status != CaseStatus.CREATED
            or not authorize(tx, case_id, None, "start", root)):
        raise ContractViolation("INVALID_ROOT")
    if "inbox_capacity" in limits and (
        type(limits["inbox_capacity"]) is not int or limits["inbox_capacity"] < 1
    ):
        raise ContractViolation("INVALID_LIMITS")
    task_id = None
    if root == GENERAL or "save_diagnosis" in definition.tool_tags:
        task_id = ROOT_TASK
        tx.add_task(case_id, task_id, ())
    actor = create_agent(tx, case_id, definition, task_id=task_id).agent_id
    tx.replace(case.advance(CaseStatus.RUNNING), case.revision)
    tx.initialize_execution(case_id, actor, limits)
    ledger = budget if budget is not None else BudgetLedger(quotas)
    if root == SCOPING:
        ledger.limits.setdefault(BudgetResource.LLM_REGULAR_CALL, None)
    tx.create_budget(case_id, ledger)
    tx.record(case_id, kind="started", actor=actor, role=root, task_id=task_id,
              fingerprint=definition.configuration_fingerprint)
    return actor


def _replace_stalled_verifier(tx, case_id, actor, row, roles, authorize, active):
    owner, limits = tx.execution(case_id)
    _, budget = tx.budget(case_id)
    if (time() >= limits["deadline"] or tx.get(case_id).status != CaseStatus.RUNNING
            or budget.available(BudgetResource.LLM_CALL) < 1
            or budget.available(BudgetResource.LLM_TOKEN) < limits["token_bound"]
            or (BudgetResource.LLM_REGULAR_CALL in budget.limits
                and budget.available(BudgetResource.LLM_REGULAR_CALL) < 1)
            or not authorize(tx, case_id, owner, "request", VERIFIER)):
        return

    successor = None
    for rid, (caller, callee) in tx.relations(case_id).items():
        if callee != actor or caller != owner or not formal_request(tx, case_id, rid):
            continue
        execution = request_execution(tx, case_id, rid)
        if execution.executor() != actor:
            raise ContractViolation("INVALID_REQUEST_ASSIGNEE")
        if execution.recovered_from is not None:
            continue
        if successor is None:
            try:
                with tx.savepoint():
                    successor = create_agent(
                        tx, case_id, roles.get(VERIFIER), task_id=row["task_id"],
                        hypothesis_id=row["hypothesis_id"],
                    ).agent_id
                    if (not authorize(tx, case_id, successor, "invoke", VERIFIER)
                            or not authorize(tx, case_id, successor, "receive", caller)):
                        raise PermissionDenied("POLICY_DENIED")
            except PermissionDenied:
                return
        tx.reassign_request(case_id, rid, actor, successor)
        seq = tx.record(
            case_id, kind="request_reassigned", request_id=rid, message_id=rid,
            actor=successor, previous_actor=actor, active_recovery=rid == active,
            reason_code="EXECUTION_LOOP_STALLED",
        )
        tx.enqueue(case_id, successor, seq)


def terminate(tx, case_id, actor, reason, *, roles=None, authorize=None, active=None):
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
    if reason == "EXECUTION_LOOP_STALLED" and row["capability"] == VERIFIER:
        _replace_stalled_verifier(tx, case_id, actor, row, roles, authorize, active)
    # Only assignments that could not move still belong to the failed instance.
    for ref, (caller, callee) in tx.relations(case_id).items():
        if callee == actor:
            close_request(tx, case_id, actor, ref, caller, outcome="FAILED", reason_code=reason)
        elif caller == actor:
            close_request(tx, case_id, actor, ref, callee, outcome="CANCELLED", reason_code=reason)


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


def _coverage_review(tx, case_id, actor, journal, rows=None):
    # Only the root task can issue this event. A committed action is not an inbox receipt.
    if tx.instances(case_id)[actor]["task_id"] != ROOT_TASK:
        return None
    if any(event["kind"] == "coverage_review" for event in journal):
        if any(event["kind"] == "coverage_review" for _, event in tx.confirmed(case_id, actor)):
            return None
        return {"outcome": "REJECTED", "reason_code": "REVIEW_PENDING",
                "guidance": "Not finished. Review the pending coverage reminder before retrying."}

    items = [
        {key: row[key] for key in ("device", "feature", "status")}
        for row in (rows if rows is not None else tx.ledger_entries(case_id, ROOT_TASK))
        if row["status"] in {"PENDING", "INVESTIGATING"}
    ]
    if not items:
        return None
    guidance = (
        "Not finished. Review the open items at the first finish attempt. Continue investigation "
        "if relevant or call finish_diagnosis again. Saved results remain unchanged."
        if rows is None else
        "Not finished. Resolve open items before complete, or retain gaps for partial "
        "diagnosis or abstention. Saved results remain unchanged."
    )
    sequence = tx.record(case_id, kind="coverage_review", guidance=guidance, open_items=items)
    tx.enqueue(case_id, actor, sequence)
    return {"outcome": "REJECTED", "reason_code": "COVERAGE_REVIEW", "guidance": guidance}


def _finish(tx, case_id, actor, args, identity, admit_finish, authorize):
    """A single BEGIN IMMEDIATE snapshot covers admission and finalization."""
    owner, limits = tx.execution(case_id)
    if owner != actor or admit_finish is None or not authorize(tx, case_id, actor, "finish", actor):
        raise ValueError("POLICY_DENIED")
    journal = tx.diagnosis_events(case_id)
    _, pending = result_feedback(journal, actor)
    _, reply, _ = tx.turn(case_id, identity[0])
    if pending or any(call["function"]["name"] in RESULT_WRITE_EVENTS for call in reply["tool_calls"]):
        raise ReferenceIssue(
            "RESULT", "FEEDBACK_PENDING", "references", "",
            guidance="Call finish_diagnosis in a separate model turn after receiving coverage feedback for saved Results.",
        )
    basis = tx.changes
    result = admit_finish(tx, case_id, actor, args["references"])
    if tx.changes != basis or tx.execution(case_id)[0] != actor:
        raise ContractViolation("ADMISSION_CHANGED")
    if result is None:
        raise ContractViolation("ADMISSION_REJECTED")
    if time() >= limits["deadline"]:
        raise ContractViolation("DEADLINE_REACHED")
    rows, gap = None, None
    if result.diagnostic_decision == "complete":
        if len(reply["tool_calls"]) != 1:
            return {"outcome": "REJECTED", "reason_code": "FINISH_SEPARATE_TURN_REQUIRED",
                    "guidance": "Review feedback, then call finish_diagnosis alone in a new turn."}
        instances = tx.instances(case_id)
        if instances[actor]["task_id"] != ROOT_TASK:
            raise ContractViolation("FINISH_ROOT_REQUIRED")
        if work := outstanding_work(tx, case_id, actor, instances):
            return {"outcome": "REJECTED", "reason_code": "INVESTIGATION_PENDING",
                    "guidance": work}
        rows, gap = complete_coverage(
            tx, case_id, actor, instances, journal,
            authorize(tx, case_id, actor, "menu", "read_observation"),
        )
        if rows is None:
            return {"outcome": "REJECTED", "reason_code": "INVESTIGATION_PENDING",
                    "guidance": gap}
    elif result.diagnostic_decision == "partial":
        # Mixed selections skip outstanding_work, but GDA must see objections to confirmed faults.
        confirmed = {
            pin for row in result.results if row.decision == "CONCLUDE" for pin in row.mechanisms
        }
        for _, event in tx.pending(case_id, actor):
            if event["kind"] != "closed" or event.get("outcome") != "REPORTED":
                continue
            report = tx.message(case_id, event["message_id"])
            if (report.get("hypothesis") in confirmed and report.get("coverage") == "PARTIAL"
                    and report.get("verdict") == "REFUTED"):
                return {"outcome": "REJECTED", "reason_code": "INVESTIGATION_PENDING",
                        "guidance": "Review the incoming partial refutation before finishing."}
    if review := _coverage_review(tx, case_id, actor, journal, rows):
        return review
    if gap:
        return {"outcome": "REJECTED", "reason_code": "COVERAGE_INCOMPLETE",
                "guidance": gap + " Keep unresolved gaps for partial diagnosis or abstention."}
    if time() >= limits["deadline"]:
        raise ContractViolation("DEADLINE_REACHED")
    tx.complete(case_id, actor, result, identity)
    if not tx.change_status(case_id, actor, "RUNNING", "DONE"):
        raise ContractViolation("INACTIVE_TURN")
    return {}


def _visible_repeat(tx, case_id, actor, invocation, args):
    """Only throttle an exact, still valid cache hit covered by this turn's raw receipts."""
    proposal = ReadObservation.model_validate(args)
    if tx.pending(case_id, actor):
        return False
    for item in invocation["read_guard"]:
        owner, reply, finished = tx.turn(case_id, item["turn"])
        if owner != actor or not finished:
            continue
        call = reply["tool_calls"][item["ordinal"]]
        _, previous = tool_arguments(call, {"read_observation"})
        prior = ReadObservation.model_validate(previous)
        if proposal.model_dump(exclude={"purpose"}) != prior.model_dump(exclude={"purpose"}):
            continue
        result = tx.actions(case_id, item["turn"])[item["ordinal"]]["result"]
        oid = proposal.observation
        source = tx.observation(case_id, oid)
        if (not authorized_stdout(tx.get(case_id), source)
                or not source.matches_epochs(current_epochs(tx, case_id))
                or not observation_fresh(source, datetime.now(UTC))):
            return False
        ref = next(r for r in source.raw_output_refs if r.stream == "stdout")
        stamp = tx.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
        if ref.digest != result["_archive_digest"] or list(stamp) != result.get("_archive_stamp"):
            return False
        bounds = (result["start_byte"], result["end_byte"])
        selectors = proposal.line_selector() if proposal.lines else {"byte_range": bounds}
        hit = cached_window(tx, case_id, actor, oid, ref, bounds, selectors, stamp)
        if not hit or hit["material_ref"] != result["material_ref"]:
            return False
        visible = delivered_archive_ranges(
            tx, case_id, actor, oid, "stdout", ref.digest, visible_only=True,
        )
        return not range_gaps(bounds, visible)
    return False


def dispatch(
    tx, case_id, turn, ordinal, *, roles, authorize, resolve, tools=None, registry=None,
    validate_report=None, admit_finish=None, progressed=False, previous_denial=None,
    admit_read=None,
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
    registered = tools if registry is None else registry
    is_feedback = name in registered and is_feedback_entry(registered[name])
    resident_fields = (
        tuple(feedback_metadata(registered[name]).get("resident_fields", ()))
        if is_feedback else ()
    )
    feedback: dict[str, object]
    outcome = reason_code = None
    tool_feedback = None
    args = {}
    argument_issue = None
    try:
        invocation = tx.invocation(case_id, turn)
        handoff_only = instances[actor]["capability"] == SCOPING and invocation.get("handoff")
        if handoff_only and name != "handoff":
            raise ContractViolation("HANDOFF_REQUIRED")
        if not authorize(tx, case_id, actor, "dispatch", name):
            raise ValueError("POLICY_DENIED")
        tags = roles.get(instances[actor]["capability"]).tool_tags
        exposed = enabled_actions(tags) | (tools.keys() & set(tags))
        name, args = tool_arguments(
            call, exposed, resolve_material=lambda data: bind_refs(tx, case_id, actor, name, data),
        )
        args = validate_action(name, args)
        if "menu" in invocation and name not in invocation["menu"]:
            # No inbound request was offered. Do not disclose other agents' requests.
            if name == "report":
                raise ValueError("REQUEST_CLOSED")
            # Only this batch's committed REQUEST can create a new cancellation right.
            if name != "cancel_request" or not any(
                event["name"] == "request" and event["outcome"] == "ACCEPTED"
                and event.get("request_id") == args["request_id"] and not event["reused"]
                for event in prior
            ):
                raise ValueError("POLICY_DENIED")
        # Only this archive denial has a side-effect-free authoritative preflight.
        if (previous_denial and name == "read_observation"
                and previous_denial["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"):
            oid = ReadObservation.model_validate(args).observation
            if not authorized_stdout(tx.get(case_id), tx.observation(case_id, oid)):
                raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        # Topology scans charge the Case before the graph delta's own savepoint.
        topology_write = name in {"record_topology", "correct_topology"}
        with nullcontext() if topology_write else tx.savepoint():
            if (name == "read_observation" and invocation.get("read_guard")
                    and not progressed and _visible_repeat(tx, case_id, actor, invocation, args)):
                feedback = {
                    "outcome": "REJECTED", "reason_code": REPEATED_READ,
                    "guidance": "This range is already visible. Use the existing text or inspect "
                                "a different relevant range to obtain new information.",
                }
            elif name in ACTIONS:
                if name == "wait":
                    result = {}
                elif name == "finish_diagnosis":
                    result = _finish(
                        tx, case_id, actor, args, (turn, call["id"]),
                        admit_finish, authorize,
                    )
                else:
                    result = send(
                        tx, case_id, actor, name, args, roles, authorize, resolve,
                        validate_report, forced=bool(handoff_only),
                    )
                feedback = {"outcome": "ACCEPTED", **result}
            else:
                tool = tools[name]
                value = tool[1](tx, case_id, actor, args)
                if is_external_entry(tool):
                    tx.record(case_id, kind="external_started", actor=actor, turn=turn,
                              ordinal=ordinal, name=name)
                    return value
                if is_feedback:
                    outcome, tool_feedback = "EXECUTED", value
                else:
                    feedback = {"outcome": "EXECUTED", **(
                        value if name == "save_diagnosis" else {"result": value}
                    )}
    except DatabaseError:
        logging.exception("Storage failure executing %s in turn %s", name, turn)
        terminate(tx, case_id, owner, "STORAGE_ERROR")
        return None
    except ValidationError as error:
        if is_feedback:
            schema = registered[name][0]["function"]["parameters"]
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, schema,
            )
        else:
            schema = tools[name][0]["function"]["parameters"] if name in tools else None
            argument_issue = protocol_issue(args, schema)
            feedback = {
                "outcome": "REJECTED", "reason_code": "INVALID_ACTION",
                "detail": validation_detail(
                    error, schema, redact_unknown=True,
                    report_targets=args["reports"] if name == "save_diagnosis"
                    and args.get("kind") == "PARTIAL" and isinstance(args.get("reports"), dict) else (),
                ),
            }
            if name == "save_diagnosis":
                diagnosis_validation(args, feedback)
            elif name == "read_observation":
                explain_empty_range(tx, case_id, args, feedback["detail"])
    except ModelCallFailed as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, registered[name][0]["function"]["parameters"],
            )
        else:
            feedback = {"outcome": "REJECTED", "reason_code": "INVALID_ACTION"}
            if error.code in {"json_invalid", "duplicate_json_key"}:
                feedback.update(reason_code=error.code, detail=error.detail)
            elif error.detail:
                feedback["detail"] = error.detail
                if name in ACTIONS and error.code == "INVALID_ACTION":
                    argument_issue = protocol_issue(args, ACTIONS[name].model_json_schema())
                # Keep existing repair guidance when a malformed pin fails before domain admission.
                if name == "finish_diagnosis":
                    finish_validation(feedback, error)
    except CliCommandDenied as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            feedback = cli_rejection(error, args)
    except PermissionDenied as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            code = str(error)
            guidance = _PUBLIC_PERMISSION_GUIDANCE.get(code)
            feedback = {"outcome": "REJECTED", "reason_code": code if guidance else "POLICY_DENIED"}
            if isinstance(error, SearchSourcesDenied):
                feedback.update(detail=error.detail, guidance=error.guidance)
            elif name == "read_cli" and code.startswith((
                "device read denied:", "device not readable:",
            )):
                feedback["detail"] = [{
                    "field_path": "device", "device": args["device"],
                    "message": "This device is outside the task's read scope. Use readable_devices.",
                }]
            elif name == "read_cli" and code.startswith(("configuration ", "config section ")):
                feedback["detail"] = [{
                    "field_path": "command", "device": args["device"],
                    "message": "The requested configuration includes restricted sections. "
                               "Choose an authorized narrower command for this device.",
                }]
            elif guidance:
                feedback["guidance"] = guidance
                field = {"inspect_evidence": "ref", "record_evidence": "observation_id",
                         "read_observation": "observation", "list_commands": "device"}.get(name)
                if field and field in args:
                    feedback["detail"] = [{"field_path": field, "reference": args[field],
                                           "message": guidance}]
    except BudgetExceeded as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            feedback = {
                "outcome": "REJECTED", "reason_code": "BUDGET_EXHAUSTED",
                "guidance": "Insufficient budget. Do not repeat this operation or re-record evidence.",
            }
    except ContractViolation as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            code = getattr(error, "code", str(error).partition(":")[0])
            feedback = {"outcome": "REJECTED", "reason_code": (
                code if isinstance(code, str) and fullmatch("[A-Z][A-Z0-9_]{1,95}", code)
                else "CONTRACT_DENIED"
            )}
            if isinstance(error, EvidenceRangeError):
                feedback["detail"] = [error.detail]
            elif isinstance(error, (HandoffReferencesDenied, LedgerRejected)):
                feedback["detail"] = error.detail
            elif isinstance(error, ReferenceIssue):
                detail = {"stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
                          "message": error.guidance[:480] or "Select an authorized, delivered reference."}
                if name in {"request", "inform", "handoff", "report", "read_cli"} and error.ref:
                    detail["reference"] = error.ref[:160]
                if name == "read_cli" and "current_ref" in error.details:
                    detail["current_ref"] = error.details["current_ref"]
                if name in COGNITION_WRITE_TOOLS:
                    detail = cognition_reference(error)
                elif name in {"save_diagnosis", "finish_diagnosis"}:
                    detail = result_reference(tx, case_id, actor, name, args, error)
                feedback["detail"] = [detail]
    except (DomainError, RuntimeError, TimeoutError) as error:
        if name in ACTIONS:
            raise
        logging.exception("Tool %s failed in turn %s", name, turn)
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            feedback = _TOOL_FAILURE
    except ValueError as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, None,
            )
        else:
            code = str(error)
            if code not in {
                "INVALID_ACTION", "INVALID_TARGET", "REQUEST_CLOSED", "POLICY_DENIED",
                "REFERENCE_DENIED", "REQUEST_NOT_DELIVERED", "SELF_TARGET", "TARGET_UNAVAILABLE",
            }:
                logging.exception("Unexpected failure in %s, turn %s", name, turn)
                feedback = _TOOL_FAILURE
            else:
                feedback = {"outcome": "REJECTED", "reason_code": code}
    if is_feedback:
        event = {
            "kind": "action", "actor": actor, "turn": turn, "ordinal": ordinal,
            "name": name, "outcome": outcome, "feedback": tool_feedback,
        }
        if reason_code:
            event["reason_code"] = reason_code
        if resident_fields:
            event["resident_fields"] = list(resident_fields)
        return _record_action(tx, case_id, event, admit_read)
    if name in MESSAGE_TOOLS and feedback["outcome"] == "REJECTED":
        communication_rejection(feedback, actor, tx, case_id, name, args)
    if (feedback["outcome"] == "REJECTED" and not feedback.get("detail")
            and not feedback.get("guidance")):
        code = feedback["reason_code"]
        if code == "POLICY_DENIED" and "menu" in invocation and name not in invocation["menu"]:
            feedback["guidance"] = f"{name} is not available this turn. Choose a listed tool."
        elif code == "POLICY_DENIED" and name == "update_ledger":
            feedback["guidance"] = "Only the owner of this diagnostic task can update its ledger."
        elif code in _REJECTION_GUIDANCE:
            feedback["guidance"] = _REJECTION_GUIDANCE[code]
    if name in {"save_diagnosis", "finish_diagnosis"} and feedback["outcome"] == "REJECTED":
        result_rejection(feedback)
    if name in {"read_cli", "cancel_request"} and feedback["outcome"] == "REJECTED":
        if "result" not in feedback:
            feedback["result"] = rejection_result(feedback)
    if name in COGNITION_WRITE_TOOLS and feedback["outcome"] == "REJECTED":
        cognition_rejection(feedback)
    # Domain guidance may replace details. Preserve it and the structural error together.
    if argument_issue:
        feedback["detail"] = [*feedback.get("detail", ()), argument_issue]
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name, **feedback)
    # Keep the existing protective receipt only after the current admission failed.
    if (previous_denial and event.get("reason_code") in {
        "ARCHIVE_SOURCE_UNAVAILABLE", "EVIDENCE_UNAVAILABLE", "COMMAND_FAMILY_DENIED",
    } and rejection_signature(previous_denial) == rejection_signature(event)):
        event.update(reason_code=REPEATED_DENIAL, guidance=(
            f"Repeated rejection ({event['reason_code']}). Stop repeating this request. "
            "Choose a different valid action now."
        ))
    return _record_action(tx, case_id, event, admit_read)


def complete_external(tx, case_id, turn, ordinal, commit, value, error, *, admit_read=None):
    """Settle an authorized external read without reviving an ended instance."""
    actor, reply, ended = tx.turn(case_id, turn)
    if ended or not tx.external_started(case_id, turn, ordinal):
        raise ContractViolation("INACTIVE_TURN")
    owner, limits = tx.execution(case_id)
    if error == "STORAGE_ERROR":
        terminate(tx, case_id, owner, error)
    elif time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
    rows = tx.instances(case_id)
    late = rows[owner]["status"] == "DONE" or rows[actor]["status"] == "DONE"
    if late:
        error = "LATE_RETURN"
    result = None
    try:
        with tx.savepoint():
            result = commit(tx, value, error)
    except DatabaseError:
        logging.exception("Storage failure completing %s/%s", turn, ordinal)
        terminate(tx, case_id, owner, "STORAGE_ERROR")
        return None
    except (ValueError, RuntimeError, DomainError, TimeoutError):
        logging.exception("External commit failed in %s/%s", turn, ordinal)
        error = "TOOL_ERROR"
    if isinstance(result, dict) and result.get("status") == "STORAGE_ERROR":
        terminate(tx, case_id, owner, "STORAGE_ERROR")
        return None
    if isinstance(result, dict) and result.get("status") == "TOOL_ERROR":
        error = "TOOL_ERROR"
    if late:
        tx.record(case_id, kind="late_return", actor=actor, turn=turn, ordinal=ordinal)
        return None
    feedback = ({"outcome": "FAILED", "reason_code": error}
                if error else {"outcome": "EXECUTED", "result": result})
    if error == "TOOL_ERROR":
        feedback = _TOOL_FAILURE
    if error and isinstance(result, dict) and result.get("usage_uncertain"):
        feedback = {**feedback, "guidance": (
            "Read dispatched but completion is unconfirmed. Do not repeat it. "
            "No network conclusion can be drawn."
        )}
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal,
                 name=reply["tool_calls"][ordinal]["function"]["name"], **feedback)
    return _record_action(tx, case_id, event, admit_read)


def _record_action(tx, case_id, event, admit_read):
    """Commit a local failure and its system receipts with the failed action."""
    if admit_read and not admit_read(tx, event):
        feedback_contract = "feedback" in event
        event = {k: event[k] for k in ("kind", "actor", "turn", "ordinal", "name")}
        event.update(outcome="REJECTED", reason_code=REPEATED_READ)
        if feedback_contract:
            event["feedback"] = _public_failure(
                "No further corrections remain for restoring prior material."
            )
        else:
            event["guidance"] = "No further corrections remain for restoring prior material."
    tx.record(case_id, **event)
    actor = event["actor"]
    if (event["outcome"] == "FAILED" and event.get("reason_code") in {"TOOL_ERROR", "TIMEOUT"}
            and actor != tx.execution(case_id)[0]):
        terminate(tx, case_id, actor, event["reason_code"])
    return event
