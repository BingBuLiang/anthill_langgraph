"""Bind the decision windows to this instance's confirmed SDK inputs."""

from hashlib import sha256
from json import dumps, loads

from anthill.case.tools import result_feedback
from anthill.context.decision_history import Delivery, Receipt
from anthill.context.decision_projection import DecisionInputs
from anthill.context.recall import turn_refs
from anthill.context.working_set_facts import Indeterminate, read_attempts, read_event
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.host.budget import BudgetResource
from anthill.tools.feedback import action_feedback


def decision_manifest(revision, context, tools):
    """Called only after exact SDK wire and projection validation. No delivery implied."""
    decisions = revision.decisions
    choice = decisions.selection
    coverage = revision.coverage
    turns = {t.turn: t for t in decisions.history.turns}
    history = context["projection"].get("native_history", ())
    positions = [i for i, message in enumerate(history) if message["role"] == "assistant"]
    if len(positions) != len(revision["units"]):
        raise ContractViolation("DECISION_NATIVE_MISMATCH")
    receipts, exits = {}, []
    for (key, _), pos in zip(revision["units"], positions, strict=True):
        turn = turns[key]
        reply = history[pos]
        if turn.ready:
            if (
                turn.message.get("content") != reply.get("content")
                and "<plan>" in (turn.message.get("content") or "")
                and "<plan>" not in (reply.get("content") or "")
            ):
                exits.append(key)
            continue
        # A native index or an acknowledged feedback pointer alone is not a receipt.
        ids = []
        for i, action in enumerate(turn.actions):
            call_id = turn.message["tool_calls"][i]["id"]
            tool = history[pos + i + 1]
            value = loads(tool["content"])
            if (feedback := action_feedback(action)) is not None:
                if tool.get("tool_call_id") != call_id or value != feedback:
                    raise ContractViolation("DECISION_RECEIPT_MISMATCH")
            elif (
                tool.get("tool_call_id") != call_id
                or value.get("name") != action["name"]
                or value.get("outcome") != action["outcome"]
                or value.get("reason_code") != action.get("reason_code")
            ):
                raise ContractViolation("DECISION_RECEIPT_MISMATCH")
            ids.append(call_id)
        receipts[key] = {
            "ids": ids,
            "original": reply.get("content") == turn.message.get("content"),
        }
    read = [t for t in tools if t["function"]["name"] == "read_observation"]
    scope = [context["capability"], context["readable_devices"], read]
    return {
        "turns": len(turns),
        "units": choice.units,
        "h": list(choice.h),
        "protected": list(choice.protected),
        "m": [g.occurrences[0] for g in choice.m],
        "covered": sorted(coverage.covered),
        "independent": sorted(coverage.independent),
        "omitted": list(map(list, decisions.omissions)),
        "plan_exits": exits,
        "receipts": receipts,
        "read_scope": sha256(dumps(scope, sort_keys=True).encode()).hexdigest() if read else None,
    }


def _unchanged_read(case, reply, actions, before, after, scope):
    """Prove both version equality and absence of acquisition or restoration."""
    if not scope or after - before:
        return None
    sources = []
    for call, action in zip(reply["tool_calls"], actions, strict=True):
        if action["name"] != "read_observation":
            return None
        try:
            args = strict_json(call["function"]["arguments"])
        except (ValueError, RecursionError):
            return None
        if not isinstance(args, dict) or not isinstance(args.get("observation"), str):
            return None
        # Bind even denials to an immutable source present at decision time.
        # A matching Observation created later cannot prove an earlier version.
        spans = [
            (s.source.blob_digest, s.start, s.end)
            for s in before.spans
            if s.source.observation_id == args["observation"] and s.source.stream == "stdout"
        ]
        if not spans:
            return None
        sources.append(spans)
        if action["outcome"] == "EXECUTED":
            event = read_event(case, action, before, meaningful=True)
            if not event or event.load or not after.covers(event.ranges):
                return None
    return dumps([scope, sources])


def decision_inputs(tx, case, actor, *, allow_absent_content=False):
    """Rebuild proofs from committed attempts, never from a candidate or SDK files."""
    try:
        attempts = {a.turn: a for a in read_attempts(tx, case, actor, require_protection=True)}
    except Indeterminate as exc:
        raise ContractViolation("CONTEXT_CHECKPOINT_INVALID") from exc
    # Private replies are scoped by Case and instance. Material, message and
    # assignment access are rechecked independently in projection and recall.
    authorized = frozenset(turn_refs(tx, case, actor))
    ledger = tx.budget(case)[1]
    # Without a proof that all pages fit a finite quota, decline SCP-only folds.
    recoverable = (
        authorized if ledger.remaining(BudgetResource.EVIDENCE_ACCESS) is None else frozenset()
    )
    journal = tx.diagnosis_events(case)
    _, pending = result_feedback(journal, actor)
    saves, actions, revised = {}, {}, set()
    for seq, action in tx.actor_events(case, actor, kinds=("action",)):
        actions[action["turn"], action["ordinal"]] = seq, action
        if action["name"] == "save_diagnosis" and action["outcome"] == "EXECUTED":
            saves[action["result"]] = action["turn"]
        if action["name"] == "update_hypothesis" and action["outcome"] == "EXECUTED":
            result = action_feedback(action) or {}
            if any(row.get("outcome") == "REVISED" for row in result.get("hypotheses", ())):
                revised.add(action["turn"])
    forced = frozenset(saves[r["ref"]] for r in pending if r["ref"] in saves)

    # Only the first subsequent decision sees a new version boundary.
    boundaries = set()
    previous = None
    execution = None
    for event in journal:
        if event["kind"] != "invoked" or event.get("actor") != actor:
            continue
        key = event["turn"]
        if key not in authorized:
            continue
        current = (event.get("basis") or {}).get("execution")
        if previous in revised or (previous is not None and current != execution):
            boundaries.add(key)
        previous, execution = key, current

    requests, proven, revisions = {}, {}, {}
    deliveries = []
    for event in journal:
        if event["kind"] not in ("provider_request", "provider_response"):
            continue
        row = event["payload"]
        if row.get("actor") != actor or row.get("turn") not in attempts:
            continue
        turn = row["turn"]
        key = turn, row["attempt"], row["wire_sha256"]
        if event["kind"] == "provider_request":
            requests[key] = row["presentation"].get("decision")
            continue
        manifest = requests.get(key)
        if not manifest or not attempts[turn].completed:
            continue
        proven[turn] = manifest
        for origin, proof in manifest["receipts"].items():
            if origin not in authorized or origin not in attempts:
                raise ContractViolation("DECISION_RECEIPT_MISMATCH")
            _, reply, _ = tx.turn(case, origin)
            if proof["ids"] != [c["id"] for c in reply.get("tool_calls", ())]:
                raise ContractViolation("DECISION_RECEIPT_MISMATCH")
            batch = [actions[origin, i] for i in range(len(proof["ids"]))]
            receipts = tuple(Receipt(i, call, batch[i][0]) for i, call in enumerate(proof["ids"]))
            revision = _unchanged_read(
                case,
                reply,
                [a for _, a in batch],
                attempts[origin].actual,
                attempts[turn].actual,
                proven.get(origin, {}).get("read_scope"),
            )
            if revision:
                revisions[origin] = revision
            deliveries.append(
                Delivery(
                    (case, actor),
                    origin,
                    dumps(key),
                    receipts,
                    reply.get("content") if proof["original"] else None,
                    "unchanged" if revision else None,
                )
            )
    return DecisionInputs(
        authorized,
        recoverable,
        tuple(deliveries),
        revisions,
        boundaries=frozenset(boundaries),
        forced=forced,
        allow_absent_content=allow_absent_content,
    )
