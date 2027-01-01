"""Atomic execution and task ownership. No model or external I/O in these transactions."""

import logging
from contextlib import nullcontext
from re import fullmatch
from sqlite3 import DatabaseError

from pydantic import ValidationError

from anthill.case.finish import finish_references, outstanding_work, readiness, reference_feedback
from anthill.case.records import CaseStatus
from anthill.case.results import recover_saved_results
from anthill.context.topology import topology_snapshot
from anthill.communication.tools import close_request, send
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.references import ReferenceIssue
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.cognition_refs import bind_refs
from anthill.host.coverage import complete_coverage
from anthill.host.exceptions import BudgetExceeded, ModelCallFailed
from anthill.host.history import GENERAL, SCOPING, VERIFIER, formal_request, request_execution
from anthill.host.instances import ROOT_TASK, create_agent
from anthill.host.legacy_contract import (
    PUBLIC_PERMISSION_GUIDANCE as _PUBLIC_PERMISSION_GUIDANCE,
    REJECTION_GUIDANCE as _REJECTION_GUIDANCE,
    apply_legacy_feedback,
    contract_rejection,
    legacy_executed_feedback,
    malformed_rejection,
    permission_rejection,
    savepointless_action,
    validation_rejection,
    visible_repeat,
)
from anthill.host.time_budget import finalizing, now as time
from anthill.host.tools import ACTIONS, enabled_actions, tool_arguments, validate_action
from anthill.tools import FeedbackError, ToolFeedback
from anthill.tools.registry import feedback_metadata, is_external_entry, is_feedback_entry
from anthill.network.errors import CliCommandDenied
from anthill.network.tools import cli_rejection

REPEATED_READ = "REPEATED_READ_NO_NEW_MATERIAL"
_TOOL_FAILURE = {
    "outcome": "FAILED", "reason_code": "TOOL_ERROR",
    "guidance": "The tool failed internally. No input correction is known. Check existing results "
                "or try another source. This failure provides no evidence about network state.",
}


class _RepeatedRead(Exception):
    """Roll back the local preparation, including any tentative attribution."""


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
            if name == "finish_diagnosis" and issue["type"] in {
                "finish_unresolved_required", "finish_reason_required",
            }:
                errors.append(FeedbackError(path=path, message=issue["msg"]))
                continue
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
    if (name in {"record_topology", "correct_topology"} and isinstance(error, ReferenceIssue)
            and error.code == "EVIDENCE_CONTENT_REQUIRED"):
        return "REJECTED", error.code, _public_failure(error.guidance, path=error.field)
    if name == "finish_diagnosis" and isinstance(error, ReferenceIssue):
        path, message = reference_feedback(error)
        return "REJECTED", error.code, _public_failure(message, path=path)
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
    owner, limits = tx.execution(case_id)
    if actor == owner:
        case = tx.get(case_id)
        result, excluded = recover_saved_results(
            tx, case, actor, reason, topology_basis=lambda tx: topology_snapshot(
                tx, case_id, limits.get("allow_model_raw_output", False),
            )[1].citation_basis(),
        )
        unresolved = [
            {key: item[key] for key in ("item_id", "device", "feature", "status")}
            for item in tx.ledger_entries(case_id, row["task_id"])
            if item["status"] in {"PENDING", "INVESTIGATING", "UNRESOLVED"}
        ]
        tx.stop(case_id, actor, reason, result, excluded, unresolved)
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


def _finish(tx, case_id, actor, args, identity, admit_finish, authorize):
    """A single BEGIN IMMEDIATE snapshot covers admission and finalization."""
    owner, limits = tx.execution(case_id)
    if owner != actor or admit_finish is None or not authorize(tx, case_id, actor, "finish", actor):
        raise ValueError("POLICY_DENIED")
    if args.reason == "TIME_BUDGET" and not finalizing(limits, time()):
        return {"outcome": "REJECTED", "reason_code": "NOT_FINALIZING",
                "guidance": "TIME_BUDGET is available only in FINALIZING. Continue investigating."}
    journal = tx.diagnosis_events(case_id)
    _, reply, _ = tx.turn(case_id, identity[0])
    if len(reply["tool_calls"]) != 1:
        return {"outcome": "REJECTED", "reason_code": "FINISH_SEPARATE_TURN_REQUIRED",
                "guidance": "Review feedback, then call finish_diagnosis alone in a new turn."}
    basis = tx.changes
    excluded = {}
    result = admit_finish(tx, case_id, actor, args.results, reason=args.reason,
                          unresolved=args.unresolved, excluded=excluded)
    if tx.changes != basis or tx.execution(case_id)[0] != actor:
        raise ContractViolation("ADMISSION_CHANGED")
    if result is None:
        raise ContractViolation("ADMISSION_REJECTED")
    if time() >= limits["deadline"]:
        raise ContractViolation("DEADLINE_REACHED")
    instances = tx.instances(case_id)
    if instances[actor]["task_id"] != ROOT_TASK:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    if result.decision != "PARTIAL":
        rejection = readiness(
            tx, case_id, actor, instances, journal,
            authorize(tx, case_id, actor, "menu", "read_observation"),
            complete_coverage=complete_coverage,
        )
        if rejection:
            return rejection
    if time() >= limits["deadline"]:
        raise ContractViolation("DEADLINE_REACHED")
    tx.complete(case_id, actor, result, identity, excluded=excluded)
    if not tx.change_status(case_id, actor, "RUNNING", "DONE"):
        raise ContractViolation("INACTIVE_TURN")
    return {}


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
    runtime_facts = None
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
        if finalizing(limits, time()):
            if name == "request":
                raise ContractViolation("FINALIZATION_NO_REQUEST")
            items = args.get("hypotheses")
            if name == "update_hypothesis" and isinstance(items, list) and any(
                isinstance(item, dict) and not item.get("ref") for item in items
            ):
                raise ContractViolation("FINALIZATION_NO_HYPOTHESIS")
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
        # Topology scans charge the Case before the graph delta's own savepoint.
        with nullcontext() if savepointless_action(name) else tx.savepoint():
            if name == "finish_diagnosis" and is_feedback:
                result = _finish(
                    tx, case_id, actor, finish_references(args), (turn, call["id"]),
                    admit_finish, authorize,
                )
                if result.get("outcome") == "REJECTED":
                    outcome, reason_code = "REJECTED", result["reason_code"]
                    tool_feedback = _public_failure(result["guidance"])
                    if "pending" in result:
                        tool_feedback["pending"] = result["pending"]
                else:
                    outcome, tool_feedback = "EXECUTED", {"status": "ACCEPTED"}
            elif name in ACTIONS:
                if name == "wait":
                    result = {}
                else:
                    result = send(
                        tx, case_id, actor, name, args, roles, authorize, resolve,
                        validate_report, forced=bool(handoff_only),
                    )
                feedback = {"outcome": "ACCEPTED", **result}
            else:
                tool = tools[name]
                value = tool[1](tx, case_id, actor, args)
                # Static replay can resolve locally before an external operation exists.
                if is_external_entry(tool) and callable(value[0]):
                    tx.record(case_id, kind="external_started", actor=actor, turn=turn,
                              ordinal=ordinal, name=name)
                    return value
                if is_feedback:
                    # A tool may return (public feedback, private runtime facts).
                    if isinstance(value, tuple) and len(value) == 2:
                        value, runtime_facts = value
                        if not isinstance(runtime_facts, dict):
                            raise ValueError("INVALID_RUNTIME_FACTS")
                    else:
                        runtime_facts = None
                    if hasattr(value, "wire"):
                        value = value.wire()
                    if invocation.get("read_guard") and visible_repeat(call, value, runtime_facts):
                        raise _RepeatedRead(value["observation_id"])
                    outcome, tool_feedback = "EXECUTED", value
                else:
                    feedback = {"outcome": "EXECUTED", **legacy_executed_feedback(name, value)}
    except _RepeatedRead as error:
        outcome, reason_code = "REJECTED", REPEATED_READ
        tool_feedback = _public_failure(
            f"重复读取已拒绝。请直接复核 {error} 的已有原文，或检查尚未覆盖的范围或其他设备状态。",
            path="command" if name == "read_cli" else "line_range",
        )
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
            feedback, argument_issue = validation_rejection(
                tx, case_id, name, args, error, schema,
            )
    except ModelCallFailed as error:
        if is_feedback:
            outcome, reason_code, tool_feedback = _feedback_rejection(
                error, name, args, registered[name][0]["function"]["parameters"],
            )
        else:
            feedback, issue = malformed_rejection(name, args, error)
            if issue is not None:
                argument_issue = issue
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
            feedback = permission_rejection(name, args, error)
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
            feedback = contract_rejection(tx, case_id, actor, name, args, error)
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
        if outcome == "EXECUTED" and runtime_facts:
            event["runtime_facts"] = runtime_facts
        if resident_fields:
            event["resident_fields"] = list(resident_fields)
        return _record_action(tx, case_id, event, admit_read)
    menu_blocked = "menu" in invocation and name not in invocation["menu"]
    feedback = apply_legacy_feedback(
        tx, case_id, actor, name, args, feedback, previous_denial,
        menu_blocked=menu_blocked, argument_issue=argument_issue,
    )
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name, **feedback)
    return _record_action(tx, case_id, event, admit_read)


def complete_external(tx, case_id, turn, ordinal, commit, value, error, *, admit_read=None,
                      registry=None):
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
    name = reply["tool_calls"][ordinal]["function"]["name"]
    entry = (registry or {}).get(name)
    if (not (entry and is_feedback_entry(entry)) and isinstance(result, dict)
            and result.get("status") == "STORAGE_ERROR"):
        terminate(tx, case_id, owner, "STORAGE_ERROR")
        return None
    if (not (entry and is_feedback_entry(entry)) and isinstance(result, dict)
            and result.get("status") == "TOOL_ERROR"):
        error = "TOOL_ERROR"
    if late:
        tx.record(case_id, kind="late_return", actor=actor, turn=turn, ordinal=ordinal)
        return None
    if entry and is_feedback_entry(entry):
        if error and result is None:
            public = _public_failure("External execution failed. Do not assume the operation succeeded.")
            event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name,
                         outcome="FAILED", reason_code=error, feedback=public)
        else:
            facts = None
            if isinstance(result, tuple) and len(result) == 2:
                result, facts = result
                if not isinstance(facts, dict):
                    raise ValueError("INVALID_RUNTIME_FACTS")
            public = result.wire() if hasattr(result, "wire") else result
            event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name,
                         outcome="EXECUTED", feedback=public)
            if facts:
                event["runtime_facts"] = facts
        resident_fields = feedback_metadata(entry).get("resident_fields", ())
        if resident_fields:
            event["resident_fields"] = list(resident_fields)
        return _record_action(tx, case_id, event, admit_read)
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
