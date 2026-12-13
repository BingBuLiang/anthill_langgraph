"""One asyncio safe-turn scheduler. I/O never holds a domain transaction."""

import asyncio
from time import time
from uuid import uuid4

from anthill.host.resources import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.budget import reserve, settle
from anthill.host.dispatch import (
    complete_external,
    dispatch,
    drain_cleanup,
    lineage,
    start,
    terminate,
)
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import communication_tools, native_actions
from anthill.host.session import load_context


def _quiescence(tx, case_id, owner, limits):
    """Called only after the scheduler drains local tasks; recheck the full snapshot."""
    active = {key: row for key, row in tx.instances(case_id).items() if row["status"] != "DONE"}
    if not active or any(row["status"] != "WAITING" or row["turn"] for row in active.values()):
        return
    for actor in active:
        if tx.pending(case_id, actor):
            tx.change_status(case_id, actor, "WAITING", "RUNNING")
            return
    _, budget = tx.budget(case_id, "execution")
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
        return
    if (budget.available(BudgetResource.LLM_CALL) < 1
            or budget.available(BudgetResource.LLM_TOKEN) < limits["token_bound"]):
        terminate(tx, case_id, owner, "BUDGET_EXHAUSTED")
        return
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] == "quiescence":
            terminate(tx, case_id, owner, "GLOBAL_QUIESCENCE")
            return
        if event["kind"] == "action" and (
            event["outcome"] == "EXECUTED"
            and not (isinstance(event.get("result"), dict)
                     and event["result"].get("status") in {"REJECTED", "FAILED", "READ_FAILED"})
            or event["outcome"] == "ACCEPTED" and event["name"] in {"request", "inform", "handoff"}
        ):
            break
    sequence = tx.record(
        case_id, kind="quiescence", outcome="BLOCKED", reason_code="GLOBAL_QUIESCENCE",
    )
    tx.enqueue(case_id, owner, sequence)


async def _invoke(store, case_id, actor, roles, invoke, authorize, resolve, project, tools, retry):
    turn = uuid4().hex
    with store.transaction() as tx:
        owner, limits = tx.execution(case_id)
        instances = tx.instances(case_id)
        row = instances[actor]
        if row["status"] != "RUNNING" or row["turn"] or lineage(
            owner, instances, tx.relations(case_id), actor
        ) is None:
            return
        if row["deadline"] <= time():
            terminate(tx, case_id, actor, "TIMEOUT")
            return
        definition = roles.get(row["capability"])
        local = row["limits"]
        turn_limit = min(definition.max_turns, local.get("llm_calls", definition.max_turns))
        if tx.model_turn_count(case_id, actor) >= turn_limit:
            terminate(tx, case_id, actor, "TURN_LIMIT_REACHED")
            return
        try:
            context = load_context(tx, case_id, actor, roles, authorize, resolve, project)
        except (ContractViolation, PermissionDenied):
            terminate(tx, case_id, actor, "POLICY_DENIED")
            return
        try:
            reserve(tx, case_id, turn, limits["token_bound"], local.get("reserve_llm_calls", 0))
        except BudgetExceeded:
            reason = "COST_BOUND_UNAVAILABLE" if not limits["token_bound"] else "BUDGET_EXHAUSTED"
            terminate(tx, case_id, actor, reason)
            return
        tx.claim_turn(case_id, actor, turn)
        selected = {item["sequence"] for item in context["events"]}
        tx.record(
            case_id, kind="invoked", actor=actor, turn=turn, selected=sorted(selected),
            visible=[item["instance_handle"] for item in context["active"]],
            basis=context.get("workbench", {}).get("source_revision"),
        )

    tokens = None
    dispatched = True
    confirmed = materials = ()
    error = None
    try:
        async with asyncio.timeout(row["deadline"] - time()):
            message, finish, tokens, confirmed, materials = await invoke(
                definition, context,
                [item for item in communication_tools()
                 if item["function"]["name"] != "finish" or (actor == owner and "propose_result" in tools)]
                + [t[0] for t in tools.values()],
                limits["token_bound"],
            )
        native_actions(message, finish)
    except asyncio.CancelledError:
        error = "CANCELLED"
    except TimeoutError:
        error = "TIMEOUT"
    except ModelCallFailed as exc:
        dispatched = exc.stage != "BEFORE_DISPATCH"
        error = exc.code if not dispatched else "INVALID_MODEL_OUTPUT"
    except Exception:
        error = "PROVIDER_ERROR"

    with store.transaction() as tx:
        owner, _ = tx.execution(case_id)
        if tokens is not None and (
            type(tokens) is not int or not 0 <= tokens <= limits["token_bound"]
        ):
            tx.record(case_id, kind="invalid_usage", turn=turn, reported=tokens)
            tokens = None
            terminate(tx, case_id, owner, "COST_BOUND_EXCEEDED")
        settle(tx, case_id, turn, tokens, dispatched=dispatched)
        instances = tx.instances(case_id)
        if lineage(owner, instances, tx.relations(case_id), actor) is None:
            tx.record(case_id, kind="late_return", turn=turn, actor=actor)
            tx.end_turn(case_id, turn)
            return
        confirmed = confirmed or ()
        if (not isinstance(confirmed, (list, tuple)) or not all(
                type(item) is int and item in selected for item in confirmed)
                or not isinstance(materials, (list, tuple)) or not all(
                    isinstance(ref, str) and ref in context["workbench"].get("material_refs", ())
                    for ref in materials)):
            error = "INVALID_INPUT_CONFIRMATION"
        else:
            receipts = set(confirmed)
            tx.confirm(case_id, actor, turn, receipts)
            if selected:
                references = {
                    str(e["sequence"]): e["message"]["references"] for e in context["events"]
                    if e["sequence"] in receipts and "message" in e
                }
                tx.record(case_id, kind="delivery", turn=turn, actor=actor,
                          confirmed=sorted(receipts), references=references)
            if materials:
                tx.record(case_id, kind="material_delivered", actor=actor, turn=turn,
                          refs=list(materials))
        if error:
            tx.end_turn(case_id, turn)
            if time() >= limits["deadline"]:
                terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
            elif error == "PROVIDER_ERROR" and retry and retry(tx, case_id, actor, error):
                tx.record(case_id, kind="retry", actor=actor, turn=turn, reason_code=error)
            else:
                terminate(tx, case_id, actor, error)
            return
        tx.save_reply(case_id, turn, message)

    return turn


async def _turn(
    store, case_id, actor, row, roles, invoke, authorize, resolve, project, tools, retry,
    validate_report, admit_finish,
):
    """Resume from the committed action prefix, never by issuing a second model request."""
    definition = roles.get(row["capability"])
    available = {tag: tools[tag] for tag in definition.tool_tags}
    if "list_commands" in available:
        with store.transaction(write=False) as tx:
            if not authorize(tx, case_id, actor, "menu", "list_commands"):
                del available["list_commands"]
    turn = row["turn"] or await _invoke(
        store, case_id, actor, roles, invoke, authorize, resolve, project, available, retry,
    )
    if not turn:
        return
    with store.transaction(write=False) as tx:
        _, message, _ = tx.turn(case_id, turn)
    wait = rejected_terminal = False
    for ordinal in range(len(message["tool_calls"])):
        with store.transaction() as tx:
            if tx.instances(case_id)[actor]["status"] == "DONE":
                break
            event = dispatch(
                tx, case_id, turn, ordinal, roles=roles, authorize=authorize, resolve=resolve,
                tools=available, validate_report=validate_report, admit_finish=admit_finish,
            )
            if event is None or tx.instances(case_id)[actor]["status"] == "DONE":
                break
        if isinstance(event, tuple):
            perform, commit = event
            value = error = None
            try:
                async with asyncio.timeout(row["deadline"] - time()):
                    value = await perform()
            except asyncio.CancelledError:
                error = "CANCELLED"
            except TimeoutError:
                error = "TIMEOUT"
            except Exception:
                error = "TOOL_ERROR"
            with store.transaction() as tx:
                event = complete_external(tx, case_id, turn, ordinal, commit, value, error)
            if event is None:
                break
        wait |= event["name"] == "wait" and event["outcome"] == "ACCEPTED"
        rejected_terminal |= (
            event["name"] in {"report", "handoff", "finish"} and event["outcome"] == "REJECTED"
        )
    with store.transaction() as tx:
        tx.end_turn(case_id, turn)
        if wait and not rejected_terminal and not tx.pending(case_id, actor):
            tx.change_status(case_id, actor, "RUNNING", "WAITING")


def _recover(tx, case_id, roles, recover_context):
    """Drain sealed branches first. An unacknowledged I/O is not safe to repeat."""
    drain_cleanup(tx, case_id)
    owner, _ = tx.execution(case_id)
    rows = tx.instances(case_id)
    if rows[owner]["status"] != "DONE":
        for row in rows.values():
            if row["status"] == "DONE":
                continue
            cap = row["capability"]
            if (cap not in roles.ids()
                    or row["fingerprint"] != roles.get(cap).configuration_fingerprint):
                raise ContractViolation("RECOVERY_ROLE_CHANGED")
        if recover_context is not None:
            recover_context(tx, case_id)
    for actor, row in rows.items():
        turn = row["turn"]
        if not turn:
            continue
        _, reply, _ = tx.turn(case_id, turn)
        if row["status"] == "DONE":
            tx.end_turn(case_id, turn)
        elif reply is None:
            settle(tx, case_id, turn, None)
            tx.end_turn(case_id, turn)
            terminate(tx, case_id, actor, "PROVIDER_INTERRUPTED")
        elif tx.external_started(case_id, turn, len(tx.actions(case_id, turn))):
            tx.end_turn(case_id, turn)
            terminate(tx, case_id, actor, "TOOL_INTERRUPTED")
    drain_cleanup(tx, case_id)


def recover_terminal(store, case_id):
    """Finish durable post-terminal cleanup without acquiring a model or network."""
    with store.exclusive_execution(case_id), store.transaction() as tx:
        owner, _ = tx.execution(case_id)
        if (not owner or tx.instances(case_id)[owner]["status"] != "DONE"
                or not any(e["kind"] in {"stopped", "finished"}
                           for e in tx.diagnosis_events(case_id))):
            raise ContractViolation("CASE_NOT_TERMINAL")
        _recover(tx, case_id, None, None)


async def run_case(
    store, case_id, *, root, roles, invoke, authorize, resolve, project, limits, quotas,
    tools=None, retry=None, validate_report=None, admit_finish=None, budget=None,
    recover=False, recover_context=None,
):
    """Run one Case; an explicit restart safely continues its durable execution."""
    for role in roles.ids():
        if missing := set(roles.get(role).tool_tags) - set(tools or {}):
            raise ContractViolation(f"MISSING_REQUIRED_TOOLS {role}: {', '.join(sorted(missing))}")
    with store.exclusive_execution(case_id):
        with store.transaction() as tx:
            if recover:
                if not tx.execution(case_id)[0]:
                    raise ContractViolation("EXECUTION_NOT_STARTED")
                _recover(tx, case_id, roles, recover_context)
            else:
                start(tx, case_id, root, roles, authorize, limits, quotas, budget=budget)
                if any(row["turn"] for row in tx.instances(case_id).values()):
                    raise ContractViolation("RECOVERY_REQUIRED")
        tasks = {}
        try:
            while True:
                with store.transaction() as tx:
                    owner, bounds = tx.execution(case_id)
                    if time() >= bounds["deadline"]:
                        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
                    drain_cleanup(tx, case_id)
                    instances = tx.instances(case_id)
                    for actor, row in instances.items():
                        if row["status"] != "DONE" and time() >= row["deadline"]:
                            terminate(tx, case_id, actor, "TIMEOUT")
                    drain_cleanup(tx, case_id)
                    instances = tx.instances(case_id)
                    active = {key: row for key, row in instances.items() if row["status"] != "DONE"}
                    if not active:
                        return next(e for e in tx.diagnosis_events(case_id)
                                    if e["kind"] in {"stopped", "finished"})

                for actor, task in tasks.items():
                    if actor not in active:
                        task.cancel()
                start_failed = False
                for actor, row in active.items():
                    if actor in tasks or row["status"] != "RUNNING":
                        continue
                    coro = _turn(
                        store, case_id, actor, row, roles, invoke, authorize, resolve, project,
                        tools or {}, retry, validate_report, admit_finish,
                    )
                    try:
                        tasks[actor] = asyncio.create_task(coro)
                    except Exception:
                        coro.close()
                        with store.transaction() as tx:
                            terminate(tx, case_id, actor, "START_FAILED")
                        start_failed = True
                if start_failed:
                    continue
                if not tasks:
                    with store.transaction() as tx:
                        _quiescence(tx, case_id, owner, bounds)
                    continue
                deadline = min(row["deadline"] for row in active.values())
                await asyncio.wait(
                    tasks.values(), timeout=max(0, deadline - time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for actor in tuple(tasks):
                    if tasks[actor].done():
                        task = tasks.pop(actor)
                        if not task.cancelled():
                            task.result()
        except asyncio.CancelledError:
            with store.transaction() as tx:
                terminate(tx, case_id, tx.execution(case_id)[0], "CANCELLED")
                drain_cleanup(tx, case_id)
            raise
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
