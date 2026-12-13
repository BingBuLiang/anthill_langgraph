"""Atomic execution and task ownership. No model or external I/O in these transactions."""

from secrets import token_urlsafe
from time import time

from anthill.communication.messages import PARAMETERS, resolve_receiver
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.host.budget import BudgetLedger
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import native_action


def _create(tx, case_id, capability, limits):
    handle = "i:" + token_urlsafe(9)
    deadline = limits["deadline"]
    if limits.get("instance_seconds") is not None:
        deadline = min(deadline, time() + limits["instance_seconds"])
    tx.add_instance(case_id, handle, capability, deadline)
    return handle


def start(tx, case_id, root, roles, authorize, limits, quotas):
    """Bind the existing Case and its authorized execution ledger once."""
    case = tx.get(case_id)
    owner, _ = tx.execution(case_id)
    if owner:
        return owner
    roles.get(root)
    if case.status != CaseStatus.CREATED or not authorize(tx, case_id, None, "start", root):
        raise ContractViolation("INVALID_ROOT")
    if limits["capacity"] < 1 or limits["depth"] < 0 or (
        "inbox_capacity" in limits and limits["inbox_capacity"] < 1
    ):
        raise ContractViolation("INVALID_LIMITS")
    actor = _create(tx, case_id, root, limits)
    tx.replace(case.advance(CaseStatus.RUNNING), case.revision)
    tx.initialize_execution(case_id, actor, limits)
    tx.create_budget(case_id, "execution", BudgetLedger(quotas))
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


def _send(tx, case_id, actor, name, args, roles, authorize, resolve, turn):
    owner, limits = tx.execution(case_id)
    instances, relations = tx.instances(case_id), tx.relations(case_id)
    path = lineage(owner, instances, relations, actor)
    if path is None:
        raise ValueError("REQUEST_CLOSED")
    inbound = path[0] if path else None
    target = resolve_receiver(
        name, args.get("receiver"), capabilities=roles.ids(), actor=actor,
        inbound=inbound, relations=relations, visible=tx.visible_handles(case_id, turn),
    )
    if name == "inform" and lineage(owner, instances, relations, target) is None:
        raise ValueError("INVALID_TARGET")
    if not authorize(tx, case_id, actor, name, target):
        raise ValueError("POLICY_DENIED")
    pins = []
    for ref in args.get("references", ()):
        pin = resolve(tx, case_id, actor, ref)
        if not isinstance(pin, str) or not pin or not authorize(
            tx, case_id, actor, "disclose", (target, pin)
        ):
            raise ValueError("REFERENCE_DENIED")
        pins.append(pin)

    if name == "request":
        if len(path) >= limits["depth"]:
            raise ValueError("DEPTH_LIMIT_REACHED")
        if sum(row["status"] != "DONE" for row in instances.values()) >= limits["capacity"]:
            raise ValueError("CAPACITY_LIMIT")
        target = _create(tx, case_id, target, limits)

    identity = ("r:" if name == "request" else "m:") + token_urlsafe(9)
    tx.add_message(
        case_id, identity, name.upper(), actor, target, args["content"], pins,
        inbound if name == "report" else None,
    )
    if name == "inform":
        seq = tx.record(case_id, kind="sent", message_id=identity)
        tx.enqueue(case_id, target, seq)
        return {"message_id": identity}
    if name == "request":
        tx.open_request(case_id, identity, actor, target)
        seq = tx.record(case_id, kind="sent", message_id=identity)
        tx.enqueue(case_id, target, seq)
        return {"request_id": identity, "instance_handle": target}
    _close(tx, case_id, actor, inbound, target, outcome="REPORTED", message_id=identity)
    tx.change_status(case_id, actor, "RUNNING", "DONE")
    return {"message_id": identity, "request_id": inbound}


def dispatch(tx, case_id, turn, ordinal, *, roles, authorize, resolve, tools=None):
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

    call = reply["tool_calls"][ordinal]
    name = call["function"]["name"]
    tools = tools or {}
    try:
        if not authorize(tx, case_id, actor, "dispatch", name):
            raise ValueError("POLICY_DENIED")
        name, args = native_action(call, tools)
        if name in PARAMETERS:
            with tx.savepoint():
                result = {} if name == "wait" else _send(
                    tx, case_id, actor, name, args, roles, authorize, resolve, turn,
                )
            feedback = {"outcome": "ACCEPTED", **result}
        else:
            # The supplied local capability runs in this transaction, never external I/O.
            try:
                with tx.savepoint():
                    value = tools[name][1](tx, case_id, actor, args)
                feedback = {"outcome": "EXECUTED", "result": value}
            except (ContractViolation, ValueError, RuntimeError):
                feedback = {"outcome": "FAILED", "reason_code": "TOOL_ERROR"}
    except ModelCallFailed:
        feedback = {"outcome": "REJECTED", "reason_code": "INVALID_ACTION"}
    except ValueError as error:
        feedback = {"outcome": "REJECTED", "reason_code": str(error)}
    event = dict(kind="action", actor=actor, turn=turn, ordinal=ordinal, name=name, **feedback)
    tx.record(case_id, **event)
    return event
