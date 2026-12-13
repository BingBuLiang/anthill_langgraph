"""Atomic execution and task ownership. No model or external I/O in these transactions."""

from re import fullmatch
from secrets import token_urlsafe
from time import time

from pydantic import ValidationError

from anthill.communication.messages import PARAMETERS, resolve_receiver
from anthill.case.records import CaseStatus
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.host.budget import BudgetLedger
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import native_action
from anthill.host.validation import validation_detail


def _create(tx, case_id, definition, limits, *, initial=False):
    handle = "i:" + token_urlsafe(9)
    bounds = definition.initial_limits if initial else definition.delegated_limits
    seconds = min(definition.max_seconds, bounds.get("seconds", definition.max_seconds))
    if limits.get("instance_seconds") is not None:
        seconds = min(seconds, limits["instance_seconds"])
    tx.add_instance(
        case_id, handle, definition.definition_id, min(time() + seconds, limits["deadline"]),
        limits=bounds, fingerprint=definition.configuration_fingerprint,
    )
    return handle


def start(tx, case_id, root, roles, authorize, limits, quotas, *, budget=None):
    """Bind the existing Case and its authorized execution ledger once."""
    case = tx.get(case_id)
    owner, _ = tx.execution(case_id)
    if owner:
        return owner
    definition = roles.get(root)
    if case.status != CaseStatus.CREATED or not authorize(tx, case_id, None, "start", root):
        raise ContractViolation("INVALID_ROOT")
    if type(limits.get("max_handoffs")) is not int or limits["max_handoffs"] < 0:
        raise ContractViolation("INVALID_HANDOFF_LIMIT")
    if limits["capacity"] < 1 or limits["depth"] < 0 or (
        "inbox_capacity" in limits and limits["inbox_capacity"] < 1
    ):
        raise ContractViolation("INVALID_LIMITS")
    actor = _create(tx, case_id, definition, limits, initial=True)
    tx.replace(case.advance(CaseStatus.RUNNING), case.revision)
    tx.initialize_execution(case_id, actor, limits)
    tx.create_budget(case_id, "execution", budget if budget is not None else BudgetLedger(quotas))
    tx.record(case_id, kind="started", actor=actor)
    return actor


def lineage(owner, instances, relations, actor):
    """A closed ancestor seals the whole subtree even before cleanup is drained."""
    parents = {callee: (ref, caller) for ref, (caller, callee) in relations.items()}
    path = []
    while actor in instances and instances[actor]["status"] != "DONE":
        if actor == owner:
            return path
        if actor not in parents or len(path) >= len(relations):
            break
        ref, actor = parents[actor]
        path.append(ref)
    return None


def _close(tx, case_id, actor, request, caller, **outcome):
    tx.close_request(case_id, request, actor)
    seq = tx.record(case_id, kind="closed", actor=actor, request_id=request, **outcome)
    tx.enqueue(case_id, caller, seq)


def terminate(tx, case_id, actor, reason):
    """A failed execution has a system outcome, never an Agent report."""
    row = tx.instances(case_id)[actor]
    if row["status"] == "DONE":
        return
    tx.change_status(case_id, actor, row["status"], "DONE")
    outcome = {"CANCELLED": "CANCELLED", "TIMEOUT": "TIMEOUT"}.get(reason, "FAILED")
    owner, _ = tx.execution(case_id)
    if actor == owner:
        case = tx.get(case_id)
        tx.replace(case.advance(CaseStatus.STOPPED), case.revision)
        tx.record(case_id, kind="stopped", actor=actor, outcome=outcome, reason_code=reason)
    else:
        for ref, (caller, callee) in tx.relations(case_id).items():
            if callee == actor:
                _close(tx, case_id, actor, ref, caller, outcome=outcome, reason_code=reason)
                break
        else:
            raise ContractViolation("MISSING_INBOUND_REQUEST")


def drain_cleanup(tx, case_id):
    """A DONE caller with open requests is itself the durable cleanup obligation."""
    children = {}
    for caller, callee in tx.relations(case_id).values():
        children.setdefault(caller, []).append(callee)
    done = [key for key, row in tx.instances(case_id).items() if row["status"] == "DONE"]
    while done:
        for child in children.get(done.pop(), ()):
            terminate(tx, case_id, child, "CANCELLED")
            done.append(child)


def _transfer(tx, case_id, actor, target, inbound, relations, authorize):
    """Recheck every necessary responsibility before changing any current owner."""
    if not authorize(tx, case_id, target, "accept_handoff", actor) or not authorize(
        tx, case_id, target, "invoke", tx.instances(case_id)[target]["capability"]
    ):
        raise ValueError("POLICY_DENIED")
    for ref, (caller, callee) in relations.items():
        if actor not in (caller, callee):
            continue
        role, peer = ("caller", callee) if caller == actor else ("callee", caller)
        if not authorize(tx, case_id, target, "inherit_request", (ref, role, peer)):
            raise ValueError("POLICY_DENIED")
    for sequence, event in tx.pending(case_id, actor):
        if not authorize(tx, case_id, target, "inherit_event", sequence):
            raise ValueError("POLICY_DENIED")
        if "message_id" in event:
            sender = tx.message(case_id, event["message_id"])["sender"]
            if not authorize(tx, case_id, target, "receive", sender):
                raise ValueError("POLICY_DENIED")
    tx.transfer_task(case_id, actor, target, inbound)
    tx.change_status(case_id, actor, "RUNNING", "DONE")


def _cancel(tx, case_id, actor, ref, authorize):
    endpoints = tx.relations(case_id).get(ref)
    if endpoints is None:
        raise ValueError("REQUEST_CLOSED")
    caller, callee = endpoints
    if caller != actor or not authorize(tx, case_id, actor, "cancel", ref):
        raise ValueError("POLICY_DENIED")
    terminate(tx, case_id, callee, "CANCELLED")
    return {"request_id": ref}


def _pins(tx, case_id, actor, args, resolve):
    pins = []
    for ref in args.get("references", ()):
        pin = resolve(tx, case_id, actor, ref)
        if not isinstance(pin, str) or not pin:
            raise ValueError("REFERENCE_DENIED")
        pins.append(pin)
    return pins


def _finish(tx, case_id, actor, args, identity, admit_finish, authorize, resolve):
    """A single BEGIN IMMEDIATE snapshot covers admission and finalization."""
    owner, limits = tx.execution(case_id)
    if owner != actor or admit_finish is None or not authorize(tx, case_id, actor, "finish", actor):
        raise ValueError("POLICY_DENIED")
    pins = _pins(tx, case_id, actor, args, resolve)
    basis = tx.changes
    result = admit_finish(tx, case_id, actor, args["content"], pins, identity)
    if tx.changes != basis or tx.execution(case_id)[0] != actor:
        raise ContractViolation("ADMISSION_CHANGED")
    if result is None:
        raise ContractViolation("ADMISSION_REJECTED")
    if time() >= min(limits["deadline"], tx.instances(case_id)[actor]["deadline"]):
        raise ContractViolation("DEADLINE_REACHED")
    tx.complete(case_id, actor, result, identity)
    if not tx.change_status(case_id, actor, "RUNNING", "DONE"):
        raise ContractViolation("INACTIVE_TURN")
    return {}


def _send(tx, case_id, actor, name, args, roles, authorize, resolve, turn, validate_report):
    owner, limits = tx.execution(case_id)
    instances, relations = tx.instances(case_id), tx.relations(case_id)
    path = lineage(owner, instances, relations, actor)
    if path is None:
        raise ValueError("REQUEST_CLOSED")
    inbound = path[0] if path else None
    target = resolve_receiver(
        name, args.get("receiver"), capabilities=roles.ids(), actor=actor,
        inbound=inbound, relations=relations, visible=tx.invocation(case_id, turn)["visible"],
    )
    if name == "inform" and lineage(owner, instances, relations, target) is None:
        raise ValueError("INVALID_TARGET")
    if not authorize(tx, case_id, actor, name, target):
        raise ValueError("POLICY_DENIED")
    pins = _pins(tx, case_id, actor, args, resolve)
    if not all(authorize(tx, case_id, actor, "disclose", (target, pin)) for pin in pins):
        raise ValueError("REFERENCE_DENIED")
    if name == "report" and validate_report is not None:
        validate_report(tx, case_id, actor, inbound, pins)

    if name == "request":
        if len(path) >= limits["depth"]:
            raise ValueError("DEPTH_LIMIT_REACHED")
        if sum(row["status"] != "DONE" for row in instances.values()) >= limits["capacity"]:
            raise ValueError("CAPACITY_LIMIT")
        target = _create(tx, case_id, roles.get(target), limits)
    elif name == "handoff":
        if tx.handoff_count(case_id) >= limits["max_handoffs"]:
            raise ValueError("HANDOFF_LIMIT_REACHED")
        target = _create(tx, case_id, roles.get(target), limits)
        _transfer(tx, case_id, actor, target, inbound, relations, authorize)

    if not authorize(tx, case_id, target, "receive", actor):
        raise ValueError("POLICY_DENIED")
    identity = ("r:" if name == "request" else "m:") + token_urlsafe(9)
    tx.add_message(
        case_id, identity, name.upper(), actor, target, args["content"], pins,
        inbound if name == "report" else None,
    )
    if name != "report":
        if name == "request":
            tx.open_request(case_id, identity, actor, target)
        seq = tx.record(case_id, kind="sent", message_id=identity)
        tx.enqueue(case_id, target, seq)
        if name == "request":
            return {"request_id": identity, "instance_handle": target}
        return {"message_id": identity}
    _close(tx, case_id, actor, inbound, target, outcome="REPORTED", message_id=identity)
    tx.change_status(case_id, actor, "RUNNING", "DONE")
    return {"message_id": identity, "request_id": inbound}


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
    if instances[actor]["turn"] != turn or lineage(
        owner, instances, tx.relations(case_id), actor
    ) is None:
        raise ContractViolation("INACTIVE_TURN")
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
        return None
    if time() >= instances[actor]["deadline"]:
        terminate(tx, case_id, actor, "TIMEOUT")
        return None

    if tx.external_started(case_id, turn, ordinal):
        raise ContractViolation("EXTERNAL_ALREADY_STARTED")
    call = reply["tool_calls"][ordinal]
    name = call["function"]["name"]
    tools = tools or {}
    try:
        if not authorize(tx, case_id, actor, "dispatch", name):
            raise ValueError("POLICY_DENIED")
        name, args = native_action(call, tools)
        with tx.savepoint():
            if name in PARAMETERS:
                if name == "wait":
                    result = {}
                elif name == "cancel":
                    result = _cancel(tx, case_id, actor, args["request_id"], authorize)
                elif name == "finish":
                    result = _finish(
                        tx, case_id, actor, args, (turn, call["id"]),
                        admit_finish, authorize, resolve,
                    )
                else:
                    result = _send(
                        tx, case_id, actor, name, args, roles, authorize, resolve,
                        turn, validate_report,
                    )
                feedback = {"outcome": "ACCEPTED", **result}
            else:
                tool = tools[name]
                value = tool[1](tx, case_id, actor, args)
                if tool[2:] == ("external",):
                    tx.record(case_id, kind="external_started", actor=actor, turn=turn,
                              ordinal=ordinal, name=name)
                    return value
                feedback = {"outcome": "EXECUTED", "result": value}
    except ValidationError as error:
        schema = tools[name][0]["function"]["parameters"] if name in tools else None
        feedback = {
            "outcome": "REJECTED", "reason_code": "INVALID_ACTION",
            "detail": validation_detail(error, schema, redact_unknown=True),
        }
    except ModelCallFailed:
        feedback = {"outcome": "REJECTED", "reason_code": "INVALID_ACTION"}
    except PermissionDenied:
        feedback = {"outcome": "REJECTED", "reason_code": "POLICY_DENIED"}
    except BudgetExceeded:
        feedback = {"outcome": "REJECTED", "reason_code": "BUDGET_EXHAUSTED"}
    except ContractViolation as error:
        code = getattr(error, "code", str(error).partition(":")[0])
        feedback = {"outcome": "REJECTED", "reason_code": (
            code if isinstance(code, str) and fullmatch("[A-Z][A-Z0-9_]{1,95}", code)
            else "CONTRACT_DENIED"
        )}
    except (DomainError, RuntimeError):
        if name in PARAMETERS:
            raise
        feedback = {"outcome": "FAILED", "reason_code": "TOOL_ERROR"}
    except ValueError as error:
        code = str(error)
        if code not in {
            "INVALID_ACTION", "INVALID_TARGET", "REQUEST_CLOSED", "POLICY_DENIED",
            "REFERENCE_DENIED", "DEPTH_LIMIT_REACHED", "CAPACITY_LIMIT", "HANDOFF_LIMIT_REACHED",
        }:
            code = "INVALID_ACTION"
        feedback = {"outcome": "REJECTED", "reason_code": code}
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name, **feedback)
    tx.record(case_id, **event)
    return event


def complete_external(tx, case_id, turn, ordinal, commit, value, error):
    """Settle an authorized external read without reviving an ended instance."""
    actor, reply, ended = tx.turn(case_id, turn)
    if ended or not tx.external_started(case_id, turn, ordinal):
        raise ContractViolation("INACTIVE_TURN")
    owner, limits = tx.execution(case_id)
    rows = tx.instances(case_id)
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
    elif time() >= rows[actor]["deadline"]:
        terminate(tx, case_id, actor, "TIMEOUT")
    late = lineage(owner, tx.instances(case_id), tx.relations(case_id), actor) is None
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
