"""One asyncio safe-turn scheduler. I/O never holds a domain transaction."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from sqlite3 import DatabaseError
from time import time
from uuid import uuid4

from anthill.agents.models import AgentBlueprint
from anthill.communication.tools import close_request, correctable_report
from anthill.context.checkpoint import prepare
from anthill.context.feedback import (
    REPEATED_DENIAL,
    STALL_ROUNDS,
    action_identity,
    rejection_signature,
    repeated_actions,
)
from anthill.context.history import historical_sources
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.projection import load_context, model_input, validate_projection
from anthill.context.working_set_facts import (
    read_attempts,
    read_event,
    request_access,
    request_facts,
)
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.host.budget import BudgetResource, reserve, settle
from anthill.host.coverage import restore_ledger_devices
from anthill.host.dispatch import (
    REPEATED_READ,
    complete_external,
    dispatch,
    drain_cleanup,
    start,
    terminate,
)
from anthill.host.exceptions import BudgetExceeded, ModelCallFailed, ProviderError
from anthill.host.features import retry_features
from anthill.host.history import (
    CANCEL_EVENTS,
    GENERAL,
    SCOPING,
    VERIFIER,
    confirm_delivery,
    delivered_messages,
    delivered_requests,
    replyable_requests,
    record_reply,
    source_revision,
)
from anthill.host.inference import Attempt
from anthill.host.instances import Agent
from anthill.host.pos_wink import evaluate as evaluate_pos_wink
from anthill.host.tools import (
    ACTIONS,
    action_tools,
    enabled_actions,
    native_actions,
    tool_arguments,
)
from anthill.infrastructure.diagnosis_trace import trace_event
from anthill.paper_knowledge.runtime import (
    attach as attach_paper_advice, close as close_paper_knowledge,
    configured as paper_knowledge_configured, strip as strip_paper_advice,
)
from anthill.network.tools import denied_cli_key, new_observation
from anthill.topology.tools import TOPOLOGY_WRITE_EVENTS, structure_changed

PROVIDER_BACKOFF = (1, 2)
HANDOFF_ATTEMPTS = 3
SCOPING_NO_ACTION_LIMIT = 3
SCOPING_CORRECTIONS = 12
READ_BLOCK_ROUNDS = 5
READ_RECOVERY_ROUNDS = 10
NO_PROGRESS_LIMIT = READ_BLOCK_ROUNDS + READ_RECOVERY_ROUNDS


def scoping_handoff(journal, *, actor, observations=(), notice=None):
    """Derive the next initial handoff attempt from committed exchanges, including on restart."""
    by_id = {obs.observation_id: obs for obs in observations}
    seen = set()
    archive_intervals = {}
    pending = None
    idle = 0
    topology_idle = None  # Starts after new Evidence, independently of read progress.
    no_actions = 0
    for event in journal:
        if event.get("actor") != actor:
            continue
        kind = event["kind"]
        if kind == "invoked" and (offer := event.get("handoff")):
            # The caller has checked the owner. Only unsuccessful attempts can still be active.
            pending = offer["reason_code"], offer["attempt"] + 1
        elif kind == "response":
            idle += 1
            if topology_idle is not None:
                topology_idle += 1
            no_actions = no_actions + 1 if event["outcome"] == "NO_ACTION" else 0
            if no_actions >= SCOPING_NO_ACTION_LIMIT and not pending:
                pending = "NO_ACTION", 1
        elif kind == "action":
            name = event["name"]
            if (name == "handoff" and event["outcome"] == "REJECTED"
                    and pending in (None, ("WAIT", 1))):
                pending = "HANDOFF_REJECTED", 2
            if name == "wait" and event["outcome"] == "ACCEPTED" and not pending:
                pending = "WAIT", 1
            result = event.get("result")
            if event["outcome"] != "EXECUTED" or not isinstance(result, dict):
                continue
            new_region = None
            if name in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
                observation = by_id.get(result.get("observation_id"))
                digest = result.get("_archive_digest")
                start, end = result.get("start_byte"), result.get("end_byte")
                if (digest and result.get("observation_id") and type(start) is int and type(end) is int
                        and 0 <= start < end
                        and (not observation or observation.payload.get("cli_status") in {None, "OUTPUT_PRESENT"})):
                    key = (result["observation_id"], result.get("stream"), digest)
                    ranges = archive_intervals.setdefault(key, [])
                    new_region = bool(range_gaps((start, end), ranges))
                    ranges.append((start, end, ""))
            if name in {"read_cli"}:
                if new_observation(result):
                    # A refreshed request can produce the same capture under a new observation ID.
                    request = result.get("request", {})
                    observation = by_id.get(result["observation_id"])
                    digest = result.get("_archive_digest")
                    if not digest and observation:
                        digest = sha256(dumps(observation.payload, sort_keys=True).encode()).hexdigest()
                    key = (name, request.get("device"), request.get("command"), digest or result["observation_id"])
                    if key not in seen:
                        idle = 0
                        seen.add(key)
                if ref := result.get("material_ref"):
                    seen.add(ref)
            elif name in TOPOLOGY_WRITE_EVENTS and structure_changed(result):
                idle = 0
                topology_idle = None
            elif name == "record_evidence":
                if set(result["evidence_refs"]) - seen:
                    idle = 0
                    seen.update(result["evidence_refs"])
                    if topology_idle is None and result.get("status") == "RECORDED":
                        topology_idle = 0
            elif name in OBSERVATION_READ_ACTIONS | {"inspect_evidence", "load_skill"}:
                # Repeated skill loads retain the identity digest without another body.
                ref = result.get("content_digest" if name == "load_skill" else "material_ref")
                observation = by_id.get(result.get("observation_id"))
                if observation and observation.payload.get("cli_status") not in {None, "OUTPUT_PRESENT"}:
                    continue
                if (ref and ref not in seen and new_region is not False and not result.get("reused_result")
                        and not result.get("_redelivered", result.get("reused"))
                        and result.get("raw_delivery") != "ALREADY_VISIBLE"
                        and result.get("status") not in {"ALREADY_VISIBLE", "REUSED", "FAILED"}):
                    idle = 0
                    seen.add(ref)
    if pending:
        return pending
    if idle >= STALL_ROUNDS + SCOPING_CORRECTIONS:
        return "SCOPING_STALLED", 1
    if no_actions and notice is not None:
        notice.update(
            reason_code="NO_ACTION",
            remaining_corrections=min(SCOPING_NO_ACTION_LIMIT - no_actions,
                                      STALL_ROUNDS + SCOPING_CORRECTIONS - idle),
            guidance="Your previous response contained no native tool calls. No tool was executed. "
                     "Use the available native tools to continue authorized physical topology exploration, "
                     "record supported structure, or hand off with relevant topology references. "
                     "Do not invent links.",
        )
    elif idle >= STALL_ROUNDS and notice is not None:
        notice.update(
            reason_code="SCOPING_STALLED", idle_rounds=idle,
            remaining_corrections=STALL_ROUNDS + SCOPING_CORRECTIONS - idle,
            guidance="No new observations or topology changes in recent turns. "
                     "Continue authorized exploration, record supported structure, "
                     "or hand off with relevant topology references. Do not invent links. "
                     "An empty list is allowed only during a required handoff.",
        )
    elif (notice is not None and topology_idle and topology_idle >= STALL_ROUNDS
            and topology_idle % STALL_ROUNDS == 0):
        notice.update(
            reason_code="SCOPING_TOPOLOGY_STALLED", topology_idle_rounds=topology_idle,
            guidance="Evidence has been recorded but the physical topology has not changed. "
                     "Review existing Evidence and incrementally record supported devices, interfaces "
                     "and links. If evidence is insufficient, explore the specific missing physical "
                     "connection. Do not invent links or investigate fault causes before handoff.",
        )
    return None


def repeated_verifier_stall(journal, actor, request_id, history, *, execution):
    """Only matching, whole turns under the same assignment and execution conditions."""
    rounds, actions, previous = 0, set(), None
    calls = None
    for event in reversed(journal):
        if event.get("actor") != actor:
            continue
        if event["kind"] == "action":
            result = event.get("result")
            if (event["name"] in OBSERVATION_SEARCH_ACTIONS and event["outcome"] == "EXECUTED"
                    and isinstance(result, dict) and result.get("status") == "REUSED_QUERY"):
                actions.add(("REPEATED_SEARCH", result["observation_id"], result["archive_revision"],
                             tuple(result["scanned_range"]), result.get("next_cursor")))
            elif event.get("reason_code") == "COMMAND_FAMILY_DENIED":
                if calls is None:
                    calls = {
                        (action["turn"], action["ordinal"]): call
                        for reply, events in history()
                        for call, action in zip(reply.get("tool_calls", ()), events)
                    }
                if not (key := denied_cli_key(event, calls)):
                    return None
                actions.add(("REPEATED_COMMAND_DENIAL", *key))
            else:
                return None
        elif event["kind"] == "invoked":
            basis = (event.get("basis") or {}).get("execution")
            if (not actions or event.get("selected") or event.get("report_opportunity")
                    or event.get("bindings", {}).get("report") != request_id
                    or previous is not None and previous != (actions, basis)
                    or (any(key[0] == "REPEATED_COMMAND_DENIAL" for key in actions)
                        and (basis is None or basis != execution))):
                return None
            rounds += 1
            if rounds == STALL_ROUNDS:
                # Corrections and later searches stay ordinary for this request,
                # including after restart. A new request has its own identity.
                if any(
                    row["kind"] == "invoked" and row.get("report_opportunity")
                    and row["actor"] == actor and row.get("bindings", {}).get("report") == request_id
                    for row in journal
                ):
                    return None
                return ("REPEATED_COMMAND_DENIAL" if any(
                    key[0] == "REPEATED_COMMAND_DENIAL" for key in actions
                ) else "REPEATED_SEARCH")
            previous, actions = (actions, basis), set()
    return None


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
    legacy_reuse = event["name"] in OBSERVATION_READ_ACTIONS and result.get("reused")
    if result.get("_redelivered", legacy_reuse):
        return False
    if event["name"] in {"read_cli"} and (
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


@dataclass(frozen=True)
class _ReadBasis:
    visible: Ranges
    seen: Ranges
    pending: Ranges
    supplement: bool


def _read_inputs(tx, case_id, actor, history):
    """Freeze each action's own input prefix, including the successful retry only."""
    actions = {batch[0]["turn"]: batch for _, batch in history if batch}
    inputs = {}
    seen = pending = requested = Ranges()
    for attempt in read_attempts(tx, case_id, actor):
        if not attempt.completed:
            continue
        # The previous action already got credit for its new ranges. Credit
        # delayed first delivery only once, never a return of historical bytes.
        actual = attempt.actual
        supplement = bool((actual - seen - requested) & pending)
        pending = (pending | requested) - actual
        seen |= actual
        prior = _ReadBasis(actual, seen, pending, supplement)
        inputs[attempt.turn] = prior
        requested = Ranges()
        for action in actions.get(attempt.turn, ()):
            requested |= _available(tx, case_id, action, prior)
    return inputs


def _material_action(action):
    result = action.get("result")
    if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
        return False
    name = action["name"]
    return (
        name in OBSERVATION_SEARCH_ACTIONS
        or name in OBSERVATION_READ_ACTIONS and result.get("status") == "OK"
        or (name == "read_cli" and result.get("status") == "SUCCEEDED"
            and not result.get("error_code"))
        or name == "inspect_evidence" and result.get("text") is not None
        or (name == "recall_context" and "_interaction_page" in result
            and result["target"]["ref"].startswith("historical:"))
    )


def _available(tx, case_id, action, prior):
    """Only bytes absent from this input can create a new consumption obligation."""
    if not _material_action(action):
        return Ranges()
    result = action["result"]
    if result.get("status") == "HISTORICAL_ONLY" or action["name"] == "recall_context":
        page = result
        if action["name"] == "recall_context":
            events = tx.actor_events(case_id, action["actor"], kinds=("action",))
            pages = historical_sources([*events, (None, action)])
            page = pages.get((action["turn"], action["ordinal"]))
            if not page:
                return Ranges()
        span = tx.span(case_id, page["evidence_id"])
        source = Source(case_id, span.observation_id, span.blob_digest, span.stream)
        return Ranges([Span(source, *page["byte_range"])]) - prior.visible
    event = read_event(case_id, action, prior.visible,
                       meaningful=result.get("raw_delivery") != "ALREADY_VISIBLE")
    return event.load if event else Ranges()


def _read_progress(action, prior, delta):
    if action["name"] == "query_topology":
        return False
    if _material_action(action):
        if action["name"] == "read_cli" and new_observation(action["result"]):
            return True
        return bool(delta - prior.seen)
    return _recovery_progress(action)


def _batch_progress(tx, case_id, actions, prior):
    return prior.supplement or any(
        _read_progress(a, prior, _available(tx, case_id, a, prior)) for a in actions
    )


def _read_guard(tx, case_id, actor, task_id, basis, *, history=None, inputs=None):
    """Rebuild the no-progress interval from committed exchanges, including after restart."""
    if history is None:
        history = tx.history(case_id, actor)
    if len(history) < STALL_ROUNDS or not basis.get("execution"):
        return [], 0
    journal = tx.diagnosis_events(case_id)
    if inputs is None:
        inputs = _read_inputs(tx, case_id, actor, history)
    invocations = {e["turn"]: e for e in journal
                   if e["kind"] == "invoked" and e.get("actor") == actor}
    interval = []
    blocked = 0
    for reply, actions in reversed(history):
        calls = reply.get("tool_calls", ())
        if not actions or len(calls) != len(actions):
            break
        invocation = invocations.get(actions[0]["turn"])
        if not invocation:
            break
        previous = invocation.get("basis") or {}
        if any(previous.get(k) != basis.get(k) for k in ("execution", "dependencies", "topology")):
            break
        prior = inputs[invocation["turn"]]
        if _batch_progress(tx, case_id, actions, prior):
            break
        # Host denials extend the same episode but are never successful reads.
        pairs = [(c, a) for c, a in zip(calls, actions, strict=True)
                 if a.get("reason_code") != REPEATED_READ]
        if pairs:
            interval.append(({"tool_calls": [c for c, _ in pairs]}, [a for _, a in pairs]))
        # Charge one unsuccessful correction per guarded turn, even when it
        # switched selectors or tools. Only the action receipts count denials.
        if invocation.get("read_guard"):
            blocked += 1
        if invocation.get("selected"):
            break

    guards = []
    for _, call, event, count in repeated_actions(
        interval[::-1], journal=journal, actor=actor, task_id=task_id,
        execution=basis["execution"], read_rounds=True,
    ):
        result = event.get("result") or {}
        if (count < STALL_ROUNDS or event["outcome"] != "EXECUTED" or result.get("status") != "OK"
                or not result.get("_redelivered") or result.get("window_truncated")
                or not result.get("_archive_digest")):
            continue
        _, args = tool_arguments(call, {"read_observation"})
        # A following archive page does not make an exact byte request incomplete.
        if args.get("byte_range"):
            complete = args["byte_range"] == result.get("byte_range")
        elif result.get("continuation"):
            continue
        elif args.get("lines"):
            complete = args["lines"] == result.get("lines_read")
        else:
            size = result["captured_bytes"]
            complete = size <= OBSERVATION_WINDOW_BYTES and result.get("byte_range") == [0, size]
        if complete:
            guards.append({"turn": event["turn"], "ordinal": event["ordinal"], "rounds": count})
    return guards, min(blocked, READ_RECOVERY_ROUNDS)


def _no_progress_rounds(tx, case_id, actor, task_id, history, basis, menu, inputs):
    """Extend the last invocation's count only for a complete, equivalent no-op batch."""
    if len(history) < 2 or not basis.get("execution"):
        return 0
    reply, actions = history[-1]
    if (not actions or len(actions) != len(reply["tool_calls"])
            or any(a["name"] == "wait" for a in actions)):
        return 0
    turn = actions[0]["turn"]
    invocation = tx.invocation(case_id, turn)
    previous = invocation.get("basis") or {}
    if (invocation["selected"] or set(invocation["menu"]) != set(menu)
            or any(previous.get(k) != basis.get(k)
                   for k in ("case", "execution", "dependencies", "topology"))):
        return 0
    rounds = invocation.get("no_progress_rounds", 0)
    journal = tx.diagnosis_events(case_id)
    if _batch_progress(tx, case_id, actions, inputs[turn]):
        return 0
    # During read recovery even a first failure cannot renew the shared budget.
    if rounds >= NO_PROGRESS_LIMIT:
        return NO_PROGRESS_LIMIT
    if invocation.get("read_guard"):
        return rounds + 1
    if not any(a["outcome"] in {"EXECUTED", "ACCEPTED"} for a in actions):
        return 0
    if _new_batch_result(history, journal, actor, task_id, basis["execution"],
                         include_rejections=True):
        return 0
    return rounds + 1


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
        if args.get("receiver") not in {GENERAL, "GDA"}:
            return False
    return True


def _handoff_offer(tx, case_id, owner, *, notice=None):
    if tx.instances(case_id)[owner]["capability"] != SCOPING or tx.handoff_count(case_id):
        return None
    journal = tx.diagnosis_events(case_id)
    pending = scoping_handoff(journal, actor=owner, observations=tx.observations(case_id), notice=notice)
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
    inputs = {}
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] == "quiescence":
            terminate(tx, case_id, owner, "GLOBAL_QUIESCENCE")
            return
        if event["kind"] != "action":
            continue
        if _material_action(event):
            actor = event["actor"]
            if actor not in inputs:
                inputs[actor] = _read_inputs(tx, case_id, actor, tx.history(case_id, actor))
            prior = inputs[actor].get(event["turn"])
            if prior and _batch_progress(tx, case_id, [event], prior):
                break
        elif _recovery_progress(event):
            break
    sequence = tx.record(
        case_id, kind="quiescence", outcome="BLOCKED", reason_code="GLOBAL_QUIESCENCE",
    )
    tx.enqueue(case_id, owner, sequence)


@dataclass
class PreparedTurn:
    actor: str
    turn: str
    definition: AgentBlueprint
    context: dict
    menu: list
    limits: dict
    initial: bool
    handoff: dict | None
    cost: Callable
    authorize: Callable
    resolve: Callable
    rebuilt: bool = False
    paper_delivery: object | None = None
    wink_current: Callable | None = None


def _prepare_turn(
    store, case_id, actor, roles, authorize, resolve, project, tools, measure, *,
    defer_budget=False, knowledge=None,
):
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
        definition = Agent.load(case_id, row, roles).blueprint
        initial = actor == owner and row["capability"] == SCOPING and not tx.handoff_count(case_id)
        notice = {}
        handoff = _handoff_offer(tx, case_id, owner, notice=notice) if initial else None
        if handoff and handoff["attempt"] > HANDOFF_ATTEMPTS:
            terminate(tx, case_id, actor, "HANDOFF_ATTEMPTS_EXHAUSTED")
            return
        try:
            if project:
                restore_ledger_devices(tx, case_id, row["task_id"])
            context = load_context(tx, case_id, actor, roles, authorize, resolve, project)
        except (ContractViolation, PermissionDenied) as exc:
            if str(exc) in {"CONTEXT_CHECKPOINT_INVALID", "LEDGER_SCOPE_UNVERIFIED"}:
                tx.record(case_id, kind="context_blocked", actor=actor, reason_code=str(exc))
                terminate(tx, case_id, actor, "CONTEXT_BLOCKED")
                return
            terminate(tx, case_id, actor, "POLICY_DENIED")
            return
        try:
            context["remaining_budget"] = reserve(
                tx, case_id, turn, limits["token_bound"], handoff=bool(handoff),
                delivery_cost=context["projection"].get("source_revision", {}).get("delivery_cost"),
            )
        except BudgetExceeded:
            if defer_budget:
                raise
            reason = "COST_BOUND_UNAVAILABLE" if not limits["token_bound"] else "BUDGET_EXHAUSTED"
            tx.record(case_id, kind="budget_blocked", actor=actor, reason_code="BUDGET_BLOCKED",
                      cause=reason)
            if handoff:
                tx.record(case_id, kind="handoff_blocked", actor=actor, reason_code=reason,
                          attempts_left=HANDOFF_ATTEMPTS + 1 - handoff["attempt"])
            terminate(tx, case_id, owner, reason)
            return
        tx.claim_turn(case_id, actor, turn)
        selected = {item["sequence"] for item in context["events"]}
        # Track the sole assignment for stall feedback only, never fill in tool arguments.
        bindings = {}
        if len(context["inbound"]) == 1:
            rid = bindings["report"] = context["inbound"][0]
            hypothesis = tx.message(case_id, rid).get("hypothesis")
            # One ordinary, metered turn. Never choose among requests or displace new input.
            if (row["capability"] == VERIFIER and hypothesis
                    and not context["events"] and not context["outbound"]
                    and hypothesis in dict(delivered_messages(tx, case_id, actor)).get(rid, ())
                    and resolve(tx, case_id, actor, hypothesis) == hypothesis
                    and (reason := repeated_verifier_stall(
                        tx.diagnosis_events(case_id), actor, rid, lambda: tx.history(case_id, actor),
                        execution=context["projection"].get("source_revision", {}).get("execution"),
                    ))):
                prior = ("Repeated searches returned the same pages. " if reason == "REPEATED_SEARCH"
                         else "Repeated commands were denied by the read policy. "
                              "Command unavailability is not network evidence. ")
                context["report_opportunity"] = {
                    "reason_code": reason,
                    "guidance": prior + (
                        "Use report to assess the requested hypothesis independently. PARTIAL coverage, "
                        "counterevidence, REFUTED, PROVISIONAL and UNDETERMINED are valid. "
                        "Do not infer absence or assume SUPPORTED."
                    ),
                }
        hidden = ACTIONS.keys() - enabled_actions(definition.tool_tags)
        if row["capability"] == SCOPING:
            hidden.add("request")
        if row["capability"] in {GENERAL, VERIFIER}:
            hidden.add("handoff")
        if not context["inbound"]:
            hidden.add("report")
        if not context["outbound"]:
            hidden.add("cancel_request")
        if actor != owner:
            hidden.update(("handoff", "save_diagnosis", "finish_diagnosis"))
        guarded, blocked = [], 0
        basis = context["projection"].get("source_revision", {})
        history = tx.history(case_id, actor) if not handoff and not selected and basis else []
        inputs = {}
        if len(history) >= 2 and basis.get("execution"):
            inputs = _read_inputs(tx, case_id, actor, history)
        if history and "read_observation" in tools:
            repeated, blocked = _read_guard(
                tx, case_id, actor, row.get("task_id"), basis, inputs=inputs, history=history,
            )
            guarded = [item for item in repeated if item["rounds"] >= READ_BLOCK_ROUNDS]
            if repeated and not notice:
                notice.update(
                    reason_code="REPEATED_READ",
                    repeated_rounds=max(item["rounds"] for item in repeated),
                    guidance="These reads returned no new material. Use the existing text, inspect "
                             "a different relevant range, or pursue another investigation step.",
                )
                if guarded:
                    notice["remaining_corrections"] = READ_RECOVERY_ROUNDS - blocked
        if handoff:
            context.pop("investigation_feedback", None)
            context["handoff"] = {
                **handoff, "receiver": GENERAL,
                "remaining_corrections": HANDOFF_ATTEMPTS - handoff["attempt"],
                "guidance": "Use handoff now. Select only the minimal relevant physical topology references following your handoff instructions. "
                           ,
            }
        menu = action_tools(row["capability"])
        if handoff:
            menu = [item for item in menu if item["function"]["name"] == "handoff"]
        else:
            menu = [item for item in menu if item["function"]["name"] not in hidden]
            menu.extend(t[0] for name, t in tools.items() if name not in hidden)
        names = [item["function"]["name"] for item in menu]
        rounds = _no_progress_rounds(
            tx, case_id, actor, row.get("task_id"), history, basis, names, inputs,
        )
        if rounds >= STALL_ROUNDS and (not notice or notice["reason_code"] == "REPEATED_READ"):
            remaining = NO_PROGRESS_LIMIT - rounds
            if guarded:
                remaining = min(remaining, READ_RECOVERY_ROUNDS - blocked)
            # A denial and a successful sibling can belong to the same turn.
            denied = any(a.get("reason_code") == REPEATED_READ for a in history[-1][1])
            if not notice or (not denied and rounds > notice["repeated_rounds"]):
                notice = dict(reason_code="REPEATED_NO_PROGRESS", repeated_rounds=rounds,
                              guidance="重复操作未产生新结果，请改用能推进调查的行动。")
            if remaining <= READ_RECOVERY_ROUNDS:
                notice["remaining_corrections"] = max(0, remaining)
        if notice and not handoff:
            context["stall_feedback"] = notice

        advisory = metadata = wink_current = None
        wink_mode = limits.get("pos_wink", "off")
        if wink_mode != "off" and row["capability"] == VERIFIER:
            try:
                metadata, advisory = evaluate_pos_wink(
                    tx, case_id, actor, row["task_id"], context, names, history, inputs, resolve,
                    available=_available, progress=_batch_progress, hard_guard=bool(guarded),
                )
            except (ContractViolation, PermissionDenied):
                metadata = {"suppressed": "UNVERIFIED_REQUEST_VERSION"}
            metadata["mode"] = wink_mode
            if advisory is not None and wink_mode == "shadow":
                metadata["suppressed"] = "SHADOW_ONLY"

        def cost(candidate):
            return measure(definition, model_input(candidate, menu), menu, limits["token_bound"])

        if measure and project:
            try:
                context = prepare(tx, case_id, actor, context, project, cost)
            except (BudgetExceeded, ModelCallFailed, ContractViolation, PermissionDenied) as error:
                if defer_budget and isinstance(error, BudgetExceeded):
                    raise
                settle(tx, case_id, turn, None, dispatched=False)
                tx.end_turn(case_id, turn)
                if isinstance(error, BudgetExceeded):
                    terminate(tx, case_id, owner, "BUDGET_EXHAUSTED")
                    return
                reason = error.code if isinstance(error, ModelCallFailed) else "CONTEXT_BLOCKED"
                if reason == "LLM_CASE_DEADLINE" or time() >= limits["deadline"]:
                    terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
                    return
                if str(error) in {"INPUT_COUNT_UNAVAILABLE", "INVALID_INPUT_COUNT", "NO_INPUT_CAPACITY"}:
                    tx.record(case_id, kind="context_blocked", actor=actor, reason_code=str(error))
                terminate(tx, case_id, actor, reason)
                return
        if advisory is not None and wink_mode == "assist":
            # Preserve the baseline checkpoint and all of its required evidence. If the extra
            # paragraph cannot fit the unchanged input, discard only the paragraph.
            candidate = {**context, "pos_wink": advisory}
            try:
                fits = bool(measure) and not cost(candidate).blocked
            except (BudgetExceeded, ModelCallFailed, ContractViolation, PermissionDenied):
                fits = False
            if fits:
                context = candidate
                metadata["attempted"] = True
                [request_id] = context["inbound"]
                pin = tx.message(case_id, request_id)["hypothesis"]

                def wink_current():
                    try:
                        with store.transaction(write=False) as latest:
                            return (
                                not latest.pending(case_id, actor)
                                and latest.active_request(case_id, actor) == request_id
                                and resolve(latest, case_id, actor, pin) == pin
                                and not any(caller == actor
                                            for caller, _ in latest.relations(case_id).values())
                            )
                    except (ContractViolation, PermissionDenied, KeyError):
                        return False
            else:
                metadata["suppressed"] = "INPUT_CAPACITY"
        tx.record(
            case_id, kind="invoked", actor=actor, turn=turn, selected=sorted(selected),
            menu=names,
            **({"no_progress_rounds": rounds} if rounds else {}),
            **({"read_guard": guarded, "blocked_rounds": blocked} if guarded else {}),
            **({"handoff": handoff} if handoff else {}),
            **({"report_opportunity": "advisory"} if "report_opportunity" in context else {}),
            **({"pos_wink": metadata} if metadata is not None else {}),
            basis=context.get("projection", {}).get("source_revision"),
            **({"bindings": bindings} if bindings else {}),
        )

    # Reserve priority for the existing paper guidance before considering Wink.
    wink_pending = context.pop("pos_wink", None)
    prepared = PreparedTurn(actor, turn, definition, context, menu, limits, initial, handoff,
                            cost, authorize, resolve, wink_current=wink_current)
    attach_paper_advice(store, case_id, prepared, knowledge, measure)
    if wink_pending is not None:
        prepared.context["pos_wink"] = wink_pending
        if prepared.paper_delivery is not None:
            prepared.wink_current = lambda: False
    return prepared


async def _infer(prepared, attempt, invoke):
    """Only the synchronous SDK launch hook may access shared state here."""
    try:
        if prepared.paper_delivery is not None:
            attempt.paper_validate = prepared.paper_delivery.validate
        with attempt.activate():
            async with asyncio.timeout(prepared.limits["deadline"] - time()):
                if ("pos_wink" in prepared.context and prepared.wink_current is not None
                        and not prepared.wink_current()):
                    prepared.context = {
                        k: v for k, v in prepared.context.items() if k != "pos_wink"
                    }
                    attempt.pos_wink_suppression = "PRIORITY_OR_AUTHORITY_CHANGED"
                visible = model_input(prepared.context, prepared.menu)
                attempt.pos_wink_shown = "pos_wink" in prepared.context
                reply = await invoke(prepared.definition, visible, prepared.menu,
                                     prepared.limits["token_bound"])
                message, finish, attempt.tokens, confirmed, materials = reply
                if prepared.paper_delivery is not None and attempt.authorized is True:
                    prepared.paper_delivery.confirmed()
            # Bind only the confirmed list from the final attempt.
            if materials:
                shown = visible["projection"].get("material_refs", ())
                materials = (prepared.context["projection"]["material_refs"]
                             if materials == tuple(shown) or materials == shown else None)
            attempt.reply = message, finish, confirmed, materials
    except (asyncio.CancelledError, Exception) as exc:
        attempt.error = exc
    return attempt


def _audit(tx, case_id, attempt, error):
    if attempt.binding is None:
        return
    if attempt.response is not None:
        event = trace_event("provider_response", attempt.response)
    else:
        stage = (getattr(attempt.error, "stage", "MODEL_DISPATCH")
                 if attempt.authorized is not False else "BEFORE_DISPATCH")
        event = trace_event("provider_failure", {
            **attempt.binding,
            **(attempt.error.audit if isinstance(attempt.error, ProviderError) else {}),
            **({"cause_code": attempt.error.cause_code}
               if isinstance(attempt.error, ModelCallFailed) and attempt.error.cause_code else {}),
            "stage": stage, "reason_code": error, "usage_tokens": attempt.tokens,
        })
    tx.record(case_id, **event)


def _prepare_retry(store, case_id, prepared, first, project):
    """Only a provider rejection consumes a second reservation."""
    turn, actor = prepared.turn, prepared.actor
    strip_paper_advice(prepared)
    rejected = first.error.stage == "PROVIDER_REJECTED"
    key = f"{turn}:capacity" if rejected else first.reservation
    second = Attempt(turn, first.number + 1, key)
    context = {k: v for k, v in prepared.context.items() if k != "pos_wink"}
    with store.transaction() as tx, second.activate():
        restore_ledger_devices(tx, case_id, tx.instances(case_id)[actor]["task_id"])
        if rejected:
            ledger = tx.budget(case_id)[1]
            context = {**context, "remaining_budget": {
                k: ledger.remaining(k) for k in sorted(ledger.limits)
            }}
        try:
            context = prepare(tx, case_id, actor, context, project, prepared.cost, rejected=True)
        except ModelCallFailed:
            # Retain the blocked candidate diagnostic, without a receipt or a new attempt.
            return None
        if rejected:
            remaining = reserve(
                tx, case_id, key, prepared.limits["token_bound"], handoff=bool(prepared.handoff),
                delivery_cost=context["projection"]["source_revision"].get("delivery_cost"),
            )
            if remaining != context["remaining_budget"]:
                raise ContractViolation("MODEL_INPUT_BUDGET_CHANGED")
            settle(tx, case_id, first.reservation, None)
            tx.record(case_id, kind="retry", actor=actor, turn=turn,
                      reason_code="LLM_INPUT_LIMIT", reservation=key, attempt=second.number)
    prepared.context = context
    return second


def _provider_retry(store, case_id, prepared, failed):
    strip_paper_advice(prepared)
    turn, actor = prepared.turn, prepared.actor
    number = failed.number + 1
    delay = max(PROVIDER_BACKOFF[failed.number - 1], failed.error.retry_after)
    key = f"{turn}:provider:{number}"
    with store.transaction() as tx:
        if time() >= prepared.limits["deadline"]:
            return None
        context = prepared.context
        if (context["capability"] == VERIFIER and context["inbound"]
                and tx.active_request(case_id, actor) not in context["inbound"]):
            return None
        remaining = reserve(
            tx, case_id, key, prepared.limits["token_bound"], handoff=bool(prepared.handoff),
            delivery_cost=context["projection"].get("source_revision", {}).get("delivery_cost"),
        )
        _audit(tx, case_id, failed, "PROVIDER_ERROR")
        settle(tx, case_id, failed.reservation, None)
        tx.record(case_id, kind="retry", actor=actor, turn=turn, reason_code="PROVIDER_ERROR",
                  reservation=key, attempt=number, delay_seconds=delay)
    prepared.context = {**context, "remaining_budget": remaining}
    return Attempt(turn, number, key, backoff=delay)


def _refresh_input(store, case_id, prepared, attempt, project):
    """Revalidate the original batch and selection under the existing reservation."""
    strip_paper_advice(prepared)
    context = {k: v for k, v in prepared.context.items() if k != "pos_wink"}
    actor = prepared.actor
    attempt.backoff = 0
    try:
        with store.transaction() as tx, attempt.activate():
            if (context["capability"] == VERIFIER and context["inbound"]
                    and tx.active_request(case_id, actor) not in context["inbound"]):
                settle(tx, case_id, attempt.reservation, None, dispatched=False)
                tx.end_turn(case_id, prepared.turn)
                return False
            if project:
                owner, _ = tx.execution(case_id)
                view = validate_projection(
                    tx, case_id, actor, owner, model_input(context), prepared.resolve,
                    prepared.authorize, project, refresh=True,
                )
                if view != context["projection"]:
                    context = prepare(tx, case_id, actor, {**context, "projection": view},
                                      project, prepared.cost)
        prepared.context = context
    except (ContractViolation, PermissionDenied) as exc:
        attempt.error = ModelCallFailed.authority_changed(exc)
    except (ModelCallFailed, BudgetExceeded, DatabaseError) as exc:
        attempt.error = exc
    if attempt.error:
        attempt.authorized = False
        attempt.binding = dict(actor=actor, role=context["capability"], turn=attempt.turn,
                               attempt=attempt.number, reservation=attempt.reservation)
    return True


def _fail_verification(tx, case_id, actor, context, reason="PROVIDER_ERROR"):
    # A concurrent cancellation may already have advanced the assignment.
    rid = tx.active_request(case_id, actor)
    if rid and rid in context["inbound"]:
        caller, _ = tx.relations(case_id)[rid]
        close_request(tx, case_id, actor, rid, caller, outcome="FAILED", reason_code=reason)
    if not tx.pending(case_id, actor) and not tx.active_request(case_id, actor):
        tx.change_status(case_id, actor, "RUNNING", "SUSPENDED")


def _commit_model(store, case_id, prepared, outcome, retry, *, audited=False):
    actor, turn, limits = prepared.actor, prepared.turn, prepared.limits
    context, handoff = prepared.context, prepared.handoff
    tokens = outcome.tokens
    message = finish = error = None
    confirmed = materials = ()
    dispatched = outcome.authorized is not False
    try:
        if outcome.error:
            raise outcome.error
        message, finish, confirmed, materials = outcome.reply
        calls = native_actions(message, finish)
        message = {**message, "tool_calls": calls}
    except asyncio.CancelledError:
        error = "CANCELLED"
    except TimeoutError:
        error = "TIMEOUT"
    except BudgetExceeded:
        error = "BUDGET_EXHAUSTED"
    except ModelCallFailed as exc:
        if outcome.authorized is None:
            dispatched = exc.stage != "BEFORE_DISPATCH"
        error = (exc.code if exc.stage in ("BEFORE_DISPATCH", "PROVIDER_REJECTED")
                 or exc.code == "LLM_CASE_DEADLINE" else "INVALID_MODEL_OUTPUT")
    except DatabaseError:
        error = "STORAGE_ERROR"
    except Exception:
        error = "PROVIDER_ERROR"

    with store.transaction() as tx:
        owner, _ = tx.execution(case_id)
        if not audited:
            _audit(tx, case_id, outcome, error)
        if tokens is not None and (
            type(tokens) is not int or not 0 <= tokens <= limits["token_bound"]
        ):
            tx.record(case_id, kind="invalid_usage", turn=turn, reported=tokens)
            tokens = None
            terminate(tx, case_id, owner, "COST_BOUND_EXCEEDED")
        voluntary = prepared.initial and not error and not handoff and _voluntary_handoff(calls)
        settle(tx, case_id, outcome.reservation, tokens, dispatched=dispatched,
               handoff=bool(handoff) or voluntary,
               delivery_cost=context["projection"].get("source_revision", {}).get("delivery_cost"))

    retry_truncated = False
    with store.transaction() as tx:
        owner, _ = tx.execution(case_id)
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
            if error in {"CANCELLED", "STORAGE_ERROR", "BUDGET_EXHAUSTED"}:
                terminate(tx, case_id, owner, error)
            elif error == "LLM_CASE_DEADLINE" or time() >= limits["deadline"]:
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
                    retry_truncated = truncated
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
                retry_truncated = True
            elif (error == "PROVIDER_ERROR" and isinstance(outcome.error, ProviderError)
                  and outcome.error.retryable and context["capability"] == VERIFIER
                  and context["inbound"]):
                _fail_verification(tx, case_id, actor, context)
            elif _stale_input(outcome) and context["capability"] == VERIFIER and context["inbound"]:
                _fail_verification(tx, case_id, actor, context, error)
            elif error == "PROVIDER_ERROR" and retry and retry(tx, case_id, actor, error):
                tx.record(case_id, kind="retry", actor=actor, turn=turn, reason_code=error)
            else:
                terminate(tx, case_id, actor, error)
        else:
            record_reply(
                tx, case_id, actor, turn, message,
                pos_wink_delivered=outcome.pos_wink_shown and outcome.authorized is not False,
                pos_wink_suppression=outcome.pos_wink_suppression,
            )

    if retry_truncated:
        # As on the action path, commit delivery and its backlog before recovery.
        with store.transaction() as tx:
            retry_features(tx, case_id, prepared.authorize, turn=turn)
    if error == "CANCELLED":
        raise asyncio.CancelledError
    return None if error else turn


async def _invoke(
    store, case_id, actor, roles, invoke, authorize, resolve, project, tools, retry, measure,
    knowledge=None,
):
    """Serial Host orchestration for one fresh turn, including at most one capacity retry."""
    prepared = _prepare_turn(store, case_id, actor, roles, authorize, resolve, project, tools, measure,
                             knowledge=knowledge)
    if not prepared:
        return
    result = Attempt(prepared.turn, 1, prepared.turn)
    while isinstance(result, Attempt):
        if result.backoff:
            try:
                async with asyncio.timeout(prepared.limits["deadline"] - time()):
                    await asyncio.sleep(result.backoff)
            except (asyncio.CancelledError, TimeoutError) as exc:
                result.authorized, result.error = False, exc
            else:
                if not _refresh_input(store, case_id, prepared, result, project):
                    return
        outcome = result if result.error else await _infer(prepared, result, invoke)
        result = _handle_outcome(store, case_id, prepared, outcome, retry, project, measure)
    return result


def _stale_input(attempt):
    error = attempt.error
    return (attempt.authorized is False and isinstance(error, ModelCallFailed)
            and error.stage == "BEFORE_DISPATCH" and error.code == "MODEL_WIRE_AUTHORITY_CHANGED"
            and error.retryable and error.cause_code in {
                  "MODEL_INPUT_LEDGER_CHANGED", "MODEL_INPUT_PAPER_ADVICE_CHANGED",
              })


def _handle_outcome(store, case_id, prepared, first, retry, project, measure):
    """Return the saved turn, a reserved retry in the same slot, or no action batch."""
    exc = first.error
    if _stale_input(first) and not prepared.rebuilt and project and measure:
        prepared.rebuilt = True
        with store.transaction() as tx:
            _audit(tx, case_id, first, exc.code)
            tx.record(case_id, kind="retry", actor=prepared.actor, turn=first.turn,
                      reason_code=exc.cause_code, reservation=first.reservation,
                      attempt=first.number)
        again = Attempt(first.turn, first.number, first.reservation)
        if not _refresh_input(store, case_id, prepared, again, project):
            return None
        if again.error:
            return _commit_model(store, case_id, prepared, again, retry)
        return again
    if (isinstance(exc, ProviderError) and exc.retryable and first.authorized is True
            and first.tokens is None and first.number <= len(PROVIDER_BACKOFF)):
        try:
            attempt = _provider_retry(store, case_id, prepared, first)
        except BudgetExceeded as error:
            with store.transaction() as tx:
                _audit(tx, case_id, first, "PROVIDER_ERROR")
            first.error = error
            return _commit_model(store, case_id, prepared, first, retry, audited=True)
        if attempt:
            return attempt
    capacity_available = first.number == 1 or first.reservation == f"{first.turn}:provider:2"
    if not (capacity_available and measure and project and isinstance(exc, ModelCallFailed)
            and exc.code == "LLM_INPUT_LIMIT" and first.tokens is None
            and (exc.stage == "PROVIDER_REJECTED"
                 or exc.stage == "BEFORE_DISPATCH" and first.authorized is not True)):
        return _commit_model(store, case_id, prepared, first, retry)

    # No known usage on capacity rejection. Keep failure ahead of checkpoint events.
    with store.transaction() as tx:
        _audit(tx, case_id, first, exc.code)
    try:
        second = _prepare_retry(store, case_id, prepared, first, project)
    except (ContractViolation, PermissionDenied):
        second = None
    except BudgetExceeded as error:
        first.error = error
        second = None
    if not second:
        return _commit_model(store, case_id, prepared, first, retry, audited=True)
    return second


def _available_tools(store, case_id, actor, row, roles, tools, authorize, select_tools):
    definition = Agent.load(case_id, row, roles).blueprint
    available = {tag: tools[tag] for tag in definition.tool_tags if tag not in ACTIONS}
    if available:
        with store.transaction(write=False) as tx:
            available = {tag: tool for tag, tool in available.items()
                         if authorize(tx, case_id, actor, "menu", tag)}
            if select_tools:
                available = select_tools(tx, case_id, actor, available)
    return available


async def _turn(
    store, case_id, actor, row, roles, invoke, authorize, resolve, project, tools, retry,
    validate_report, admit_finish, select_tools=None, measure=None, knowledge=None,
):
    """Resume from the committed action prefix, never by issuing a second model request."""
    available = _available_tools(store, case_id, actor, row, roles, tools, authorize, select_tools)
    turn = row["turn"] or await _invoke(
        store, case_id, actor, roles, invoke, authorize, resolve, project, available, retry, measure,
        knowledge=knowledge,
    )
    if not turn:
        return
    await _commit_actions(store, case_id, actor, row, turn, roles, authorize, resolve, available,
                          validate_report, admit_finish)


def _denial_guard(history, journal, actor, task_id, execution):
    """Only stable, observed rejections qualify for finite recovery."""
    denials = {}
    for key, _, event, count in repeated_actions(
        history, journal=journal, actor=actor, task_id=task_id,
        execution=execution, rejection_rounds=True,
    ):
        if count < READ_BLOCK_ROUNDS or event["outcome"] != "REJECTED":
            continue
        if correctable_report(event) or event.get("reason_code") in {
            "ARCHIVE_SOURCE_UNAVAILABLE", "EVIDENCE_UNAVAILABLE", "COMMAND_FAMILY_DENIED",
            "DEVICE_OUTSIDE_SCOPE", "INVALID_ACTION", "json_invalid", "duplicate_json_key",
            "UNSAFE_SYNTAX", "INVALID_COMMAND", "EMPTY_COMMAND", "COMMAND_TOO_LONG",
            "MODE_SWITCH_OR_WRITE_DENIED", "SENSITIVE_COMMAND_DENIED", "FINISH_PROPOSAL_REQUIRED",
        }:
            denials.setdefault(key, []).append((event, count))
    return denials


def _new_batch_result(history, journal, actor, task_id, execution, *, include_rejections=False):
    """Allow a new outcome to be consumed. Existing denial guards count only successes."""
    actions = history[-1][1]
    unseen = {e["ordinal"] for e in actions if e["name"] != "wait" and (
        e["outcome"] in {"EXECUTED", "ACCEPTED"}
        or (include_rejections and e.get("reason_code") not in {REPEATED_READ, REPEATED_DENIAL})
    )}
    # First receipts still get the existing denial repair opportunity. A new
    # selector, search term or Evidence alias cannot renew the generic interval.
    if include_rejections:
        unseen.difference_update(e["ordinal"] for e in actions if _material_action(e))
    if not unseen:
        return False
    occurrences = {}
    for key, _, _, _ in repeated_actions(
        history, journal=journal, actor=actor, task_id=task_id, execution=execution,
        occurrences=occurrences,
    ):
        matches = occurrences[key]
        if any(t != actions[0]["turn"] for t, _ in matches):
            unseen.difference_update(i for t, i in matches if t == actions[0]["turn"])
    return bool(unseen)


async def _commit_actions(store, case_id, actor, row, turn, roles, authorize, resolve, available,
                          validate_report, admit_finish):
    with store.transaction(write=False) as tx:
        _, message, _ = tx.turn(case_id, turn)
        _, limits = tx.execution(case_id)
        wait = not message["tool_calls"]
        history = tx.history(case_id, actor)
        invocation = tx.invocation(case_id, turn)
        execution = (invocation.get("basis") or {}).get("execution")
        task_id = row.get("task_id")
        denials = {}
        if len(history) >= READ_BLOCK_ROUNDS and any(
            e["outcome"] == "REJECTED" for e in history[-1][1]
        ):
            denials = _denial_guard(history, tx.diagnosis_events(case_id), actor, task_id, execution)
        guarded = bool(invocation.get("read_guard"))
        rounds = invocation.get("no_progress_rounds", 0)
        final = (rounds >= NO_PROGRESS_LIMIT
                 or invocation.get("blocked_rounds", 0) >= READ_RECOVERY_ROUNDS)
        last_correction = rounds + 1 >= NO_PROGRESS_LIMIT
        checking = guarded or last_correction or denials
        inputs = _read_inputs(tx, case_id, actor, history) if execution and checking else {}
        prior = inputs.get(turn)
    handed_off = reported = False
    finish_rejected = False
    corrections = set()
    progressed = bool(prior and prior.supplement)
    available_delta = Ranges()

    def admit_read(tx, event):
        # Once corrections are spent, consume the last restoration without
        # accepting a further historical-only load that cannot be delivered.
        assert prior is not None
        delta = _available(tx, case_id, event, prior)
        return not delta or bool(delta - prior.seen)

    def account_read(tx, event):
        nonlocal available_delta, progressed
        if prior:
            delta = _available(tx, case_id, event, prior)
            available_delta |= delta
            if guarded or final:
                progressed |= _read_progress(event, prior, delta)

    exhausted_denial = False
    for ordinal, call in enumerate(message["tool_calls"]):
        candidates = denials.get(action_identity(call)[0], ()) if denials else ()
        # A malformed sibling must not hide the domain rejection from dispatch.
        previous = next((e for e, _ in candidates if e["reason_code"] != "INVALID_ACTION"), None)
        with store.transaction() as tx:
            if tx.instances(case_id)[actor]["status"] == "DONE":
                break
            event = dispatch(
                tx, case_id, turn, ordinal, roles=roles, authorize=authorize, resolve=resolve,
                tools=available, validate_report=validate_report, admit_finish=admit_finish,
                progressed=progressed or bool(available_delta), previous_denial=previous,
                admit_read=admit_read if final and not progressed else None,
            )
            if event is None or tx.instances(case_id)[actor]["status"] == "DONE":
                break
            if not isinstance(event, tuple):
                account_read(tx, event)
        if isinstance(event, tuple):
            perform, commit = event
            value = error = None
            try:
                async with asyncio.timeout(limits["deadline"] - time()):
                    value = await perform()
            except asyncio.CancelledError:
                error = "CANCELLED"
            except TimeoutError:
                logging.exception("External timeout in %s/%s", turn, ordinal)
                error = "TIMEOUT"
            except DatabaseError:
                logging.exception("External storage failure in %s/%s", turn, ordinal)
                error = "STORAGE_ERROR"
            except Exception:
                logging.exception("External execution failed in %s/%s", turn, ordinal)
                error = "TOOL_ERROR"
            with store.transaction() as tx:
                event = complete_external(
                    tx, case_id, turn, ordinal, commit, value, error,
                    admit_read=admit_read if final and not progressed else None,
                )
                if event is not None:
                    account_read(tx, event)
            if error == "CANCELLED":
                with store.transaction() as tx:
                    tx.end_turn(case_id, turn)
                raise asyncio.CancelledError
            if event is None:
                break
        # After five original denials and one intervention, this is the correction turn.
        if candidates and event["outcome"] == "REJECTED":
            original = previous if event.get("reason_code") == REPEATED_DENIAL else event
            exhausted_denial |= any(
                rounds > READ_BLOCK_ROUNDS and rejection_signature(prior) == rejection_signature(original)
                for prior, rounds in candidates
            )
        if correctable_report(event):
            # Recompute from the durable call even when replaying a committed prefix.
            try:
                _, args = tool_arguments(message["tool_calls"][ordinal], {"report"})
            except ModelCallFailed:
                args = {}
            rid = args.get("request_id")
            corrections.add(rid if isinstance(rid, str) and rid.strip() else None)
        wait |= event["name"] == "wait" and event["outcome"] == "ACCEPTED"
        handed_off |= event["name"] == "handoff" and event["outcome"] == "ACCEPTED"
        reported |= event["name"] == "report" and event["outcome"] == "ACCEPTED"
        finish_rejected |= event["name"] == "finish_diagnosis" and event["outcome"] == "REJECTED"
    with store.transaction() as tx:
        retry_features(tx, case_id, authorize, turn=turn)
        if (handed_off or (row["capability"] == VERIFIER and reported)) and not any(
            actor in pair for pair in tx.relations(case_id).values()
        ):
            wait = True
        if wait and corrections:
            # Another report in this batch may already have closed the same request.
            delivered = delivered_requests(tx, case_id, actor)
            inbound = replyable_requests(tx, case_id, actor, delivered)
            # A delivered ID no longer open is terminal. Unknown IDs may be corrected
            # only when this actor actually has a replyable assignment.
            if inbound and (corrections - delivered or corrections.intersection(inbound)):
                wait = False
        if wait and not finish_rejected and not tx.pending(case_id, actor):
            owner, _ = tx.execution(case_id)
            notice = {}
            offer = _handoff_offer(tx, case_id, owner, notice=notice) if actor == owner else None
            # Only initial Scoping may retry a prose-only turn without a wakeup.
            correction = (
                actor == owner and row["capability"] == SCOPING and not invocation.get("handoff")
                and not message["tool_calls"] and notice.get("reason_code") == "NO_ACTION"
            )
            if not offer and not correction:
                tx.change_status(case_id, actor, "RUNNING", "SUSPENDED")
        # FINISH and REPORT corrections may have cancelled the requested wait.
        exhausted_read = (guarded and not progressed
                          and invocation["blocked_rounds"] + 1 >= READ_RECOVERY_ROUNDS)
        if ((exhausted_read or exhausted_denial or last_correction)
                and tx.instances(case_id)[actor]["status"] == "RUNNING"
                and not tx.pending(case_id, actor)):
            actions = tx.actions(case_id, turn)
            batch = [*history, (message, actions)]
            # A first receipt can reset the generic count without advancing the investigation.
            complete = len(actions) == len(message["tool_calls"])
            stalled = complete and exhausted_read
            if complete and exhausted_denial and not progressed and not stalled:
                stalled = not _new_batch_result(
                    batch, tx.diagnosis_events(case_id), actor, task_id, execution,
                )
            if last_correction and not stalled:
                basis = invocation["basis"] | source_revision(tx, case_id)
                stalled = _no_progress_rounds(
                    tx, case_id, actor, task_id, batch, basis, invocation["menu"], inputs,
                ) >= NO_PROGRESS_LIMIT
            if final and complete:
                stalled = not progressed
            if stalled and not available_delta and prior and prior.pending:
                # Only an outstanding, still deliverable read can prolong consumption.
                facts = request_facts(tx, case_id, actor, ())
                access = request_access(tx, facts, roles, authorize)
                stalled = not any(
                    remaining & prior.pending & access.recoverable
                    for _, remaining in facts.pending
                )
            if stalled and not available_delta:
                if any(caller == actor for caller, _ in tx.relations(case_id).values()):
                    tx.change_status(case_id, actor, "RUNNING", "SUSPENDED")
                else:
                    tx.end_turn(case_id, turn)
                    terminate(tx, case_id, actor, "EXECUTION_LOOP_STALLED")
                    return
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
            Agent.load(case_id, row, roles)
        if recover_context is not None:
            recover_context(tx, case_id)
    # Resolve owner interruption first, even if a worker precedes it in ready order.
    live = [actor for actor, row in rows.items() if row["turn"]]
    for actor in sorted(live, key=lambda key: key != owner):
        current = tx.instances(case_id)
        row = current[actor]
        turn = row["turn"]
        _, reply, _ = tx.turn(case_id, turn)
        pending = tx.budget(case_id)[1].reservations
        keys = {key for key in pending if key in (turn, f"{turn}:capacity")
                or key.startswith(f"{turn}:provider:")}
        if keys:
            uncertain = {event["turn"] for event in tx.diagnosis_events(case_id)
                         if event["kind"] == "usage_uncertain"}
            for key in sorted(keys - uncertain):
                settle(tx, case_id, key, None)
        if row["status"] == "DONE" or current[owner]["status"] == "DONE":
            tx.end_turn(case_id, turn)
        elif reply is None:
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


@dataclass
class InflightTurn:
    prepared: PreparedTurn
    tools: dict
    attempt: Attempt
    task: asyncio.Task

    def outcome(self):
        if self.task.cancelled() or self.attempt.backoff:
            # Cancellation before _infer's first instruction cannot have sent a request.
            self.attempt.authorized = False
            self.attempt.error = asyncio.CancelledError()
            return self.attempt
        return self.task.result()


async def _launch(inflight, prepared, tools, attempt, invoke):
    """Hold the single writer until the actual hook returns or inference exits."""
    attempt.launched = asyncio.get_running_loop().create_future()
    if attempt.backoff:
        # Keep the slot, but let the writer service other actors before the next launch gate.
        timer = asyncio.create_task(asyncio.sleep(attempt.backoff))
        inflight[prepared.actor] = InflightTurn(prepared, tools, attempt, timer)
        return
    task = asyncio.create_task(_infer(prepared, attempt, invoke))
    inflight[prepared.actor] = InflightTurn(prepared, tools, attempt, task)

    def completed(_):
        if not attempt.launched.done():
            attempt.launched.set_result(None)

    task.add_done_callback(completed)
    try:
        async with asyncio.timeout(prepared.limits["deadline"] - time()):
            # Direct await revokes the gate immediately on Host cancellation.
            await attempt.launched
    except TimeoutError:
        # The scheduler checks the same absolute deadline before any further dispatch.
        return


async def _reap(inflight):
    """Revoke unopened gates and join even on repeated cancellation, outside SQLite."""
    for entry in inflight.values():
        entry.attempt.launched.cancel()
        entry.task.cancel()
    pending = {entry.task for entry in inflight.values()}
    cancelled = False
    while pending:
        try:
            _, pending = await asyncio.wait(pending)
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


def _finish_terminal(store, case_id, inflight):
    # The owner is already DONE. Only late accounting is legal, never a capacity retry.
    for entry in inflight.values():
        _commit_model(store, case_id, entry.prepared, entry.outcome(), None)
    inflight.clear()
    with store.transaction() as tx:
        drain_cleanup(tx, case_id)
        if any(row["turn"] for row in tx.instances(case_id).values()):
            _recover(tx, case_id, None, None)
        return next(e for e in tx.diagnosis_events(case_id)
                    if e["kind"] in {"stopped", "finished"})


async def run_case(
    store, case_id, *, root, roles, invoke, authorize, resolve, project, limits, quotas,
    tools=None, retry=None, validate_report=None, admit_finish=None, budget=None,
    recover=False, recover_context=None, select_tools=None, measure=None,
    max_concurrent_model_calls: int = 1, knowledge=None,
):
    """Run one Case; an explicit restart safely continues its durable execution."""
    if type(max_concurrent_model_calls) is not int or max_concurrent_model_calls < 1:
        raise ContractViolation("max_concurrent_model_calls must be a positive integer")
    for role in roles.ids():
        if missing := set(roles.get(role).tool_tags) - ACTIONS.keys() - set(tools or {}):
            raise ContractViolation(f"MISSING_REQUIRED_TOOLS {role}: {', '.join(sorted(missing))}")
    knowledge = paper_knowledge_configured() if knowledge is None else knowledge
    with store.exclusive_execution(case_id):
        with store.transaction() as tx:
            if recover:
                if not tx.execution(case_id)[0]:
                    raise ContractViolation("EXECUTION_NOT_STARTED")
                _recover(tx, case_id, roles, recover_context)
                retry_features(tx, case_id, authorize)
            else:
                start(tx, case_id, root, roles, authorize, limits, quotas, budget=budget)
                if any(row["turn"] for row in tx.instances(case_id).values()):
                    raise ContractViolation("RECOVERY_REQUIRED")
        inflight: dict[str, InflightTurn] = {}
        cancelled = False
        try:
            while True:
                with store.transaction() as tx:
                    owner, bounds = tx.execution(case_id)
                    if time() >= bounds["deadline"]:
                        terminate(tx, case_id, owner, "CASE_DEADLINE_REACHED")
                    if not inflight:
                        drain_cleanup(tx, case_id)
                    rows = tx.instances(case_id)
                    if rows[owner]["status"] == "DONE":
                        break
                    ready = [key for key, row in rows.items()
                             if row["status"] == "RUNNING" and key not in inflight]
                    active = next((key for key in ready if rows[key]["turn"]), None)
                    if not ready and not inflight:
                        _quiescence(tx, case_id, owner, bounds)
                        continue

                # Resume durable prefixes first. Keep the original inline path for K=1.
                if active or max_concurrent_model_calls == 1:
                    actor = active or ready[0]
                    await _turn(
                        store, case_id, actor, rows[actor], roles, invoke, authorize, resolve, project,
                        tools or {}, retry, validate_report, admit_finish, select_tools, measure, knowledge,
                    )
                    continue

                completed = next((e for e in inflight.values() if e.task.done()), None)
                if completed:
                    prepared = completed.prepared
                    actor = prepared.actor
                    if completed.attempt.backoff:
                        attempt = completed.attempt
                        if not _refresh_input(store, case_id, prepared, attempt, project):
                            del inflight[actor]
                            continue
                        if attempt.error:
                            _commit_model(store, case_id, prepared, attempt, retry)
                        else:
                            await _launch(inflight, prepared, completed.tools, attempt, invoke)
                            continue
                        del inflight[actor]
                        continue
                    try:
                        result = _handle_outcome(
                            store, case_id, prepared, completed.outcome(), retry, project, measure,
                        )
                        if isinstance(result, Attempt):
                            await _launch(inflight, prepared, completed.tools, result, invoke)
                        elif result:
                            await _commit_actions(
                                store, case_id, actor, rows[actor], result, roles, authorize, resolve,
                                completed.tools, validate_report, admit_finish,
                            )
                    finally:
                        # The model is accounted for. A storage failure must leave the prefix live.
                        if inflight[actor] is completed:
                            del inflight[actor]
                    continue

                if ready and len(inflight) < max_concurrent_model_calls:
                    actor = ready[0]
                    available = _available_tools(
                        store, case_id, actor, rows[actor], roles, tools or {}, authorize, select_tools,
                    )
                    try:
                        prepared = _prepare_turn(
                            store, case_id, actor, roles, authorize, resolve, project, available,
                            measure, defer_budget=bool(inflight), knowledge=knowledge,
                        )
                    except BudgetExceeded:
                        # The speculative transaction rolled back. Retry after an occupied slot moves.
                        if not inflight:
                            raise
                    else:
                        if prepared:
                            attempt = Attempt(prepared.turn, 1, prepared.turn)
                            await _launch(inflight, prepared, available, attempt, invoke)
                        continue

                await asyncio.wait(
                    [entry.task for entry in inflight.values()],
                    timeout=max(0, bounds["deadline"] - time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
        except asyncio.CancelledError:
            cancelled = True
            with store.transaction() as tx:
                terminate(tx, case_id, tx.execution(case_id)[0], "CANCELLED")
        finally:
            # Unexpected exits only join in-memory work. Never finalize a recoverable prefix.
            cancelled |= await _reap(inflight)
            cancelled |= await close_paper_knowledge(knowledge, case_id)
        result = _finish_terminal(store, case_id, inflight)
        if cancelled:
            raise asyncio.CancelledError
        return result
