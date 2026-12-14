"""One asyncio safe-turn scheduler. I/O never holds a domain transaction."""

import asyncio
from time import time
from uuid import uuid4

from anthill.host.resources import BudgetResource
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.budget import reserve, settle
from anthill.host.dispatch import (
    CLOSING_TOOLS,
    complete_external,
    dispatch,
    drain_cleanup,
    start,
    terminate,
)
from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import communication_tools, native_actions, tool_arguments
from anthill.host.history import (
    CANCEL_EVENTS, STRUCTURED_READ_EVENTS, TOPOLOGY_WRITE_EVENTS,
    HANDOFF_ATTEMPTS, SCOPING, confirm_delivery, delivered_messages, record_reply,
    repeated_verifier_stall, scoping_handoff, structure_changed,
)
from anthill.host.report_authority import GENERAL, VERIFIER
from anthill.evidence.proposals import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.host.session import load_context


def _recovery_progress(event):
    if event["outcome"] == "ACCEPTED":
        return not event.get("reused") and event["name"] in CANCEL_EVENTS | {
            "request", "report", "inform", "handoff",
        }
    if event["outcome"] != "EXECUTED" or event.get("status") == "UNCHANGED":
        return False
    result = event.get("result")
    if event["name"] in TOPOLOGY_WRITE_EVENTS:
        return isinstance(result, dict) and structure_changed(result)
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return False  # A locator is not newly delivered raw material.
    if not isinstance(result, dict):
        return True
    if event["name"] in OBSERVATION_READ_ACTIONS and result.get("reused"):
        return False
    if event["name"] in STRUCTURED_READ_EVENTS | {"read_cli"} and (
        result.get("error_code") or result.get("cli_status") not in {None, "OUTPUT_PRESENT"}
    ):
        return False
    return not (
        result.get("status") in {"REJECTED", "FAILED", "READ_FAILED", "UNCHANGED",
                                 "ALREADY_VISIBLE", "REUSED_QUERY", "ALL_OBSERVATION_TEXT_DELIVERED"}
        or str(result.get("status", "")).startswith(("ARCHIVE_", "TOOL_ERROR"))
        or result.get("raw_delivery") == "ALREADY_VISIBLE"
        or result.get("reused_result")
    )


def _voluntary_handoff(calls):
    """Only pure initial transfers to GDA, including repairable argument errors, are exempt."""
    actions = [c for c in calls if c["function"]["name"] != "wait"]
    if not actions or any(c["function"]["name"] != "handoff" for c in actions):
        return False
    for call in actions:
        try:
            _, args = tool_arguments(call, {"handoff"})
        except ModelCallFailed:
            continue  # Dispatch records the actual argument failure and its location.
        if args.get("receiver", GENERAL) != GENERAL:
            return False
    return True


def _handoff_offer(tx, case_id, owner):
    if owner != SCOPING or tx.handoff_count(case_id):
        return None
    journal = tx.diagnosis_events(case_id)
    pending = scoping_handoff(journal, observations=tx.observations(case_id))
    if pending:
        reason, attempt = pending
    else:
        _, ledger = tx.budget(case_id)
        regular = BudgetResource.LLM_REGULAR_CALL
        if ledger.limits.get(regular) is not None:
            if ledger.available(regular) > 0:
                return None
            reason, attempt = "REGULAR_CALLS_EXHAUSTED", 1
        else:
            # With only a hard Case cap, fund the first ordinary turn before setting
            # aside up to three remaining calls. Never raise the actual ceiling.
            if (ledger.available(BudgetResource.LLM_CALL) > HANDOFF_ATTEMPTS
                    or not any(e["kind"] == "response" and e["actor"] == owner for e in journal)):
                return None
            reason, attempt = "CASE_CALL_RESERVE", 1
    return {"reason_code": reason, "attempt": attempt}


def _quiescence(tx, case_id, owner, limits):
    """Recheck execution facts atomically before offering the owner a single recovery."""
    active = {key: row for key, row in tx.instances(case_id).items() if row["status"] != "DONE"}
    if not active or any(row["status"] != "SUSPENDED" or row["turn"] for row in active.values()):
        return
    for actor in active:
        if tx.pending(case_id, actor):
            tx.change_status(case_id, actor, "SUSPENDED", "RUNNING")
            return
    _, budget = tx.budget(case_id)
    if time() >= limits["deadline"]:
        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
        return
    if _handoff_offer(tx, case_id, owner):
        tx.change_status(case_id, owner, "SUSPENDED", "RUNNING")
        return
    if (budget.available(BudgetResource.LLM_CALL) < 1
            or budget.available(BudgetResource.LLM_TOKEN) < limits["token_bound"]):
        terminate(tx, case_id, owner, "BUDGET_EXHAUSTED")
        return
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] == "quiescence":
            terminate(tx, case_id, owner, "GLOBAL_QUIESCENCE")
            return
        if event["kind"] == "action" and _recovery_progress(event):
            break
    sequence = tx.record(
        case_id, kind="quiescence", outcome="BLOCKED", reason_code="GLOBAL_QUIESCENCE",
    )
    tx.enqueue(case_id, owner, sequence)


def _closing_lane(tx, case_id, owner):
    """Protect the last two calls for GDA; the preceding call can settle an open review."""
    if owner != GENERAL:
        return None
    _, ledger = tx.budget(case_id)
    calls = ledger.available(BudgetResource.LLM_CALL)
    if BudgetResource.LLM_REGULAR_CALL in ledger.limits:
        calls = min(calls, ledger.available(BudgetResource.LLM_REGULAR_CALL))
    if not 0 < calls <= 3:
        return None
    open_review = any(
        parties == (GENERAL, VERIFIER) and tx.message(case_id, rid).get("targets")
        for rid, parties in tx.relations(case_id).items()
    )
    if not open_review and not any(
        event["outcome"] == "REPORTED"
        and tx.message(case_id, event["request_id"]).get("targets")
        and tx.message(case_id, event["message_id"])["receiver"] == GENERAL
        for _, event in tx.actor_events(case_id, VERIFIER, kinds=("closed",))
    ):
        return None
    return (VERIFIER if calls == 3 and open_review else GENERAL), calls


async def _invoke(store, case_id, actor, roles, invoke, authorize, resolve, project, tools, retry,
                  *, closing_calls=None):
    turn = uuid4().hex
    with store.transaction() as tx:
        owner, limits = tx.execution(case_id)
        instances = tx.instances(case_id)
        row = instances[actor]
        if row["status"] != "RUNNING" or row["turn"] or instances[owner]["status"] == "DONE":
            return
        if limits["deadline"] <= time():
            terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
            return
        definition = roles.get(row["capability"])
        initial = actor == owner == SCOPING and not tx.handoff_count(case_id)
        handoff = _handoff_offer(tx, case_id, owner) if initial else None
        if handoff and handoff["attempt"] > HANDOFF_ATTEMPTS:
            terminate(tx, case_id, actor, "HANDOFF_ATTEMPTS_EXHAUSTED")
            return
        try:
            context = load_context(tx, case_id, actor, roles, authorize, resolve, project,
                                   closing=closing_calls is not None)
        except (ContractViolation, PermissionDenied):
            terminate(tx, case_id, actor, "POLICY_DENIED")
            return
        try:
            reserve(tx, case_id, turn, limits["token_bound"], handoff=bool(handoff))
        except BudgetExceeded:
            reason = "COST_BOUND_UNAVAILABLE" if not limits["token_bound"] else "BUDGET_EXHAUSTED"
            if handoff:
                tx.record(case_id, kind="handoff_blocked", actor=actor, reason_code=reason,
                          attempts_left=HANDOFF_ATTEMPTS + 1 - handoff["attempt"])
            terminate(tx, case_id, owner, reason)
            return
        tx.claim_turn(case_id, actor, turn)
        selected = {item["sequence"] for item in context["events"]}
        # Freeze unambiguous IDs on the model turn, before earlier calls can alter
        # the open set. Dispatch still checks recipients, delivery and versions.
        bindings = {}
        for name, direction in (("report", "inbound"), ("cancel_request", "outbound")):
            if len(context[direction]) == 1:
                bindings[name] = context[direction][0]
        assigned = {rid: tx.message(case_id, rid).get("targets", ()) for rid in context["inbound"]}
        report_opportunity = actor == VERIFIER and closing_calls is not None
        report_only = report_opportunity
        if report_opportunity:
            context["report_opportunity"] = {
                "reason_code": "CASE_CLOSING_RESERVE",
                "guidance": "Use report for the open verification. Preserve partial support, "
                            "counterevidence and unknowns. This is the last review turn.",
            }
        closing = actor == GENERAL and closing_calls is not None
        if closing:
            context["closing_budget"] = {
                "calls_remaining": closing_calls,
                "guidance": "Review the delivered reports and current evidence. Save a supported "
                            "Result and use finish to select an accepted Result. Neither action is automatic.",
            }
        if "report" in bindings:
            rid = bindings["report"]
            targets = assigned[rid]
            if len(targets) == 1 and resolve(tx, case_id, actor, targets[0]) == targets[0]:
                bindings["target"] = targets[0]
            # One ordinary, metered turn. Never choose among requests or displace new input.
            if (not report_opportunity and actor == VERIFIER and targets
                    and not context["events"] and not context["outbound"]
                    and set(targets).issubset(dict(delivered_messages(tx, case_id, actor)).get(rid, ()))
                    and all(resolve(tx, case_id, actor, pin) == pin for pin in targets)
                    and (reason := repeated_verifier_stall(
                        tx.diagnosis_events(case_id), actor, rid, lambda: tx.history(case_id, actor),
                        execution=context["workbench"].get("source_revision", {}).get("execution"),
                    ))):
                report_opportunity = True
                report_only = reason == "REPEATED_SEARCH"
                prior = ("Repeated searches returned the same pages. " if reason == "REPEATED_SEARCH"
                         else "Repeated commands were denied by the read policy. "
                              "Command unavailability is not network evidence. ")
                context["report_opportunity"] = {
                    "reason_code": reason,
                    "guidance": prior + (
                        "Use report to review each target independently. PARTIAL coverage, "
                        "counterevidence, REFUTED, PROVISIONAL and UNDETERMINED are valid. "
                        "Do not infer absence or assume SUPPORTED."
                    ),
                }
        hidden = set()
        if not context["inbound"]:
            hidden.add("report")
        if not context["outbound"]:
            hidden.add("cancel_request")
        if actor != owner:
            hidden.update(("handoff", "save_diagnosis", "finish"))
        elif "save_diagnosis" not in tools:
            hidden.add("finish")
        if handoff:
            context.pop("investigation_feedback", None)
            context["handoff"] = {
                **handoff, "receiver": GENERAL,
                "remaining_corrections": HANDOFF_ATTEMPTS - handoff["attempt"],
                "guidance": "Use handoff now. Share the supported context and references, "
                            "including any unresolved questions. Partial findings are welcome.",
            }
        tx.record(
            case_id, kind="invoked", actor=actor, turn=turn, selected=sorted(selected),
            **({"handoff": handoff} if handoff else {}),
            **({"report_opportunity": True if report_only else "advisory"}
               if report_opportunity else {}),
            **({"closing": True} if closing else {}),
            basis=context.get("workbench", {}).get("source_revision"),
            **({"bindings": bindings} if bindings else {}),
        )

    message = tokens = finish = None
    dispatched = True
    confirmed = materials = ()
    error = None
    try:
        menu = communication_tools(
            capability=context["capability"], bindings=bindings,
            report_assignments={rid: bool(targets) for rid, targets in assigned.items()},
        )
        if handoff or report_only:
            only = "handoff" if handoff else "report"
            menu = [item for item in menu if item["function"]["name"] == only]
        else:
            menu = [item for item in menu if item["function"]["name"] not in hidden]
            menu.extend(t[0] for name, t in tools.items() if name not in hidden)
            if closing:
                menu = [item for item in menu if item["function"]["name"] in CLOSING_TOOLS]
        async with asyncio.timeout(limits["deadline"] - time()):
            message, finish, tokens, confirmed, materials = await invoke(
                definition, context, menu, limits["token_bound"],
            )
        calls = native_actions(message, finish)
        message = {**message, "tool_calls": calls}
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
        voluntary = initial and not error and not handoff and _voluntary_handoff(calls)
        settle(tx, case_id, turn, tokens, dispatched=dispatched, handoff=bool(handoff) or voluntary)
        instances = tx.instances(case_id)
        if instances[owner]["status"] == "DONE" or instances[actor]["status"] == "DONE":
            tx.record(case_id, kind="late_return", turn=turn, actor=actor)
            tx.end_turn(case_id, turn)
            return
        # Ordinary truncation retries and handoff corrections have separate bounds.
        truncated = finish == "length"
        correcting = truncated and any(
            item.get("system", {}).get("kind") == "retry"
            and item["system"]["reason_code"] == "OUTPUT_TRUNCATED"
            for item in context["events"]
        )
        if not confirm_delivery(
            tx, case_id, actor, turn, context, confirmed if confirmed is not None else (), materials,
        ):
            error = "INVALID_INPUT_CONFIRMATION"
        if error:
            tx.record(case_id, kind="model_failure", actor=actor, turn=turn, reason_code=error,
                      **({"finish_reason": "length"} if truncated else {}))
            tx.end_turn(case_id, turn)
            if error == "CANCELLED":
                terminate(tx, case_id, owner, error)
            elif time() >= limits["deadline"]:
                terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
            elif handoff and error == "INVALID_MODEL_OUTPUT" and tokens is not None:
                if handoff["attempt"] >= HANDOFF_ATTEMPTS:
                    terminate(tx, case_id, actor, "HANDOFF_ATTEMPTS_EXHAUSTED")
                else:
                    sequence = tx.record(
                        case_id, kind="retry", actor=actor, turn=turn,
                        reason_code="OUTPUT_TRUNCATED" if truncated else error,
                        guidance="Retry one complete, concise handoff.",
                    )
                    tx.enqueue(case_id, actor, sequence)
            elif not handoff and truncated and error == "INVALID_MODEL_OUTPUT" and not correcting:
                sequence = tx.record(
                    case_id, kind="retry", actor=actor, turn=turn, reason_code="OUTPUT_TRUNCATED",
                    guidance=(
                        "Your previous response reached the output limit without completing "
                        "an actionable response.\n\n"
                        "Use the available evidence to select a concise next action. Preserve unresolved "
                        "questions instead of repeating the entire analysis."
                    ),
                )
                tx.enqueue(case_id, actor, sequence)
            elif error == "PROVIDER_ERROR" and retry and retry(tx, case_id, actor, error):
                tx.record(case_id, kind="retry", actor=actor, turn=turn, reason_code=error)
            else:
                terminate(tx, case_id, actor, error)
        else:
            record_reply(tx, case_id, actor, turn, message)

    if error == "CANCELLED":
        raise asyncio.CancelledError
    return None if error else turn


async def _turn(
    store, case_id, actor, row, roles, invoke, authorize, resolve, project, tools, retry,
    validate_report, admit_finish, select_tools=None, *, closing_calls=None,
):
    """Resume from the committed action prefix, never by issuing a second model request."""
    definition = roles.get(row["capability"])
    available = {tag: tools[tag] for tag in definition.tool_tags}
    if available:
        with store.transaction(write=False) as tx:
            available = {tag: tool for tag, tool in available.items()
                         if authorize(tx, case_id, actor, "menu", tag)}
            if select_tools:
                available = select_tools(tx, case_id, actor, available)
    turn = row["turn"] or await _invoke(
        store, case_id, actor, roles, invoke, authorize, resolve, project, available, retry,
        closing_calls=closing_calls,
    )
    if not turn:
        return
    with store.transaction(write=False) as tx:
        _, message, _ = tx.turn(case_id, turn)
        _, limits = tx.execution(case_id)
        wait = not message["tool_calls"]
        if (wait and actor == VERIFIER
                and tx.invocation(case_id, turn).get("report_opportunity") is True):
            wait = False  # Silence on a restricted offer is not a voluntary wait.
    handed_off = reported = False
    finish_rejected = False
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
                async with asyncio.timeout(limits["deadline"] - time()):
                    value = await perform()
            except asyncio.CancelledError:
                error = "CANCELLED"
            except TimeoutError:
                error = "TIMEOUT"
            except Exception:
                error = "TOOL_ERROR"
            with store.transaction() as tx:
                event = complete_external(tx, case_id, turn, ordinal, commit, value, error)
            if error == "CANCELLED":
                with store.transaction() as tx:
                    tx.end_turn(case_id, turn)
                raise asyncio.CancelledError
            if event is None:
                break
        wait |= event["name"] == "wait" and event["outcome"] == "ACCEPTED"
        handed_off |= event["name"] == "handoff" and event["outcome"] == "ACCEPTED"
        reported |= event["name"] == "report" and event["outcome"] == "ACCEPTED"
        finish_rejected |= event["name"] == "finish" and event["outcome"] == "REJECTED"
    with store.transaction() as tx:
        if (handed_off or (actor == VERIFIER and reported)) and not any(
            actor in pair for pair in tx.relations(case_id).values()
        ):
            wait = True
        if wait and not finish_rejected and not tx.pending(case_id, actor):
            owner, _ = tx.execution(case_id)
            if actor != owner or not _handoff_offer(tx, case_id, owner):
                tx.change_status(case_id, actor, "RUNNING", "SUSPENDED")
        tx.end_turn(case_id, turn)


def _recover(tx, case_id, roles, recover_context):
    """Drain terminal cleanup first. An unacknowledged I/O is not safe to repeat."""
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
    recover=False, recover_context=None, select_tools=None,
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
        try:
            while True:
                with store.transaction() as tx:
                    owner, bounds = tx.execution(case_id)
                    if time() >= bounds["deadline"]:
                        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
                    drain_cleanup(tx, case_id)
                    rows = tx.instances(case_id)
                    if rows[owner]["status"] == "DONE":
                        return next(e for e in tx.diagnosis_events(case_id)
                                    if e["kind"] in {"stopped", "finished"})
                    active = next((key for key, row in rows.items()
                                   if row["status"] == "RUNNING" and row["turn"]), None)
                    closing = None if active else _closing_lane(tx, case_id, owner)
                    if closing:
                        actor, closing_calls = closing
                        if rows[actor]["status"] == "SUSPENDED":
                            tx.change_status(case_id, actor, "SUSPENDED", "RUNNING")
                            rows = tx.instances(case_id)
                    else:
                        closing_calls = None
                        actor = active or next(
                            (key for key, row in rows.items() if row["status"] == "RUNNING"), None,
                        )
                    if actor is None:
                        _quiescence(tx, case_id, owner, bounds)
                        continue
                await _turn(
                    store, case_id, actor, rows[actor], roles, invoke, authorize, resolve, project,
                    tools or {}, retry, validate_report, admit_finish, select_tools,
                    closing_calls=closing_calls,
                )
        except asyncio.CancelledError:
            with store.transaction() as tx:
                terminate(tx, case_id, tx.execution(case_id)[0], "CANCELLED")
                drain_cleanup(tx, case_id)
            raise
