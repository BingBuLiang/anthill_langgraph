"""Project committed diagnostic history to the advisory PoS/Wink rules."""

from collections import Counter, deque
from dataclasses import asdict, replace
from hashlib import sha256
from json import dumps
from re import search

from anthill.context.decision_selection import classify
from anthill.context.feedback import action_identity, rejection_signature
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.pos_wink import (
    EARLY_STAGNATION,
    HEALTH,
    INVESTIGATION_LOOKBACK,
    MIN_WINDOW,
    WINDOW,
    Receipt,
    Sample,
    World,
    evidence_guidance,
    guidance,
    receipt,
    repeated_unchanged_evidence,
    score,
    short_repeat,
    stalled_guidance,
    stalled_investigation,
    task_guidance,
)
from anthill.context.working_set_facts import feedback_material, read_event
from anthill.evidence.sources import evidence_coordinates
from anthill.host.budget import BudgetResource
from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivered_messages, formal_request
from anthill.host.legacy_contract import canonical_material, diagnostic_progress, lookup_key
from anthill.host.tools import ACTIONS
from anthill.tools.feedback import action_result


def _id(value):
    return sha256(dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _scope(case, actor, task, request, hypothesis, execution):
    return _id((case, actor, task, request, hypothesis, execution))


def outbound_signature(tx, case_id, actor, links=None):
    """Identify open assignments, not their order or instruction text."""
    if links is None:
        links = tx.relations(case_id)
    return _id(sorted(
        (rid, target, tx.message(case_id, rid).get("hypothesis"))
        for rid, (caller, target) in links.items() if caller == actor
    ))


def _priority(context):
    if context.get("handoff"):
        return "HANDOFF"
    if context.get("backlog"):
        return "BACKLOG"
    if context["events"]:
        return "NEW_EVENT"
    return None


def _receipts(tx, case_id, calls, actions, basis, available, by_id):
    if basis is None:
        return (), False
    result = []
    fresh = False
    for call, action in zip(calls, actions, strict=True):
        identity, args = action_identity(call)
        if action["outcome"] == "REJECTED":
            # Keep only the stable reason already normalized by the Host.
            _, reason, _, _ = rejection_signature(action)
            action = {**action, "reason_code": reason}
        facts = action.get("runtime_facts") or {}
        payload = action_result(action) or {}
        if action["name"] == "bash" and (key := lookup_key(call, action)):
            fingerprint = key[1].hex()
            result.append(Receipt(fingerprint, ("bash", fingerprint), repeat=key in basis.known_lookups))
            continue
        changed = diagnostic_progress(action)
        if changed is not None:
            target = _id(identity)
            if not changed and action["name"] == "record_evidence":
                selection = _unchanged_evidence(tx, case_id, payload, basis)
                if not selection:
                    result.append(None)
                    continue
                target = _id(selection)
            result.append(Receipt(target, ("write", action["name"], target, changed),
                                  repeat=not changed))
            continue
        reuse = facts.get("reuse_ranges", ())
        if "feedback" in action and action["name"] in {
            "read_cli", "read_observation", "read_evidence",
        }:
            if payload.get("status") == "UNCHANGED" and len(reuse) == 1:
                payload = {**payload, **reuse[0]}
            elif len(parts := list(feedback_material(action))) == 1:
                payload = {**payload, **parts[0][0], "text": parts[0][1]}
        row = receipt({**action, "result": payload}, identity)
        if row is not None:
            delta = available(tx, case_id, action, basis)
            source = (read_event(case_id, action, Ranges(), meaningful=True)
                      if row.result[0] == "span" else None)
            load = source.load if source else Ranges()
            if row.result[0] == "span" and reuse:
                _, oid, stream, start, end, digest, _ = row.result
                load = Ranges([Span(Source(case_id, oid, digest, stream), start, end)])
                if not basis.visible.covers(load):
                    result.append(None)
                    continue
            visible, seen, pending = basis.visible, basis.seen, basis.pending
            if load and action["name"] == "read_cli" and "feedback" in action:
                # Compare identical output across independent acquisitions as well as reuse.
                load, visible, seen, delta, pending = (
                    canonical_material(ranges, by_id)
                    for ranges in (load, visible, seen, delta, pending)
                )
                origin = load.spans[0].source.observation_id
                row = replace(row, result=("span", origin, *row.result[2:]))
            if row.result[0] == "search" and not row.repeat and "feedback" in action:
                key = lookup_key(call, action)
                if key and key in basis.known_lookups:
                    row = replace(row, repeat=True)
            repeated_span = bool(load and visible.covers(load))
            old_span = bool(load and seen.covers(load))
            restored = bool(delta & pending) or old_span and not repeated_span
            fresh = fresh or bool((load or delta) - seen)
            refresh = isinstance(args, dict) and bool(
                args.get("refresh_reason") or args.get("refresh")
            )
            complete = bool(load and not payload.get("window_truncated")
                            and payload.get("_selection_end_byte", row.result[4]) == row.result[4])
            row = replace(
                row, blocked=row.blocked or refresh or restored or basis.supplement,
                repeat=row.repeat or repeated_span, seen=old_span, complete=complete,
                restored=restored, refresh=refresh or row.blocked,
            )
        result.append(row)
    return tuple(result), fresh


def _unchanged_evidence(tx, case_id, result, basis):
    if not result.get("evidence_refs"):
        return ()
    targets = []
    oid = result.get("observation_id")
    for item in result["evidence_refs"]:
        pin = item["ref"] if isinstance(item, dict) else item
        if not tx.span(case_id, pin):
            return ()
        _, span, raw, start, end = evidence_coordinates(tx, case_id, pin)
        if oid and span.observation_id != oid:
            return ()
        oid = span.observation_id
        source = Source(case_id, oid, raw.digest, span.stream)
        if not basis.seen.covers(Ranges([Span(source, start, end)])):
            return ()
        targets.append((pin, start, end, raw.digest))
    return oid, tuple(sorted(targets))


def _assessment(reply):
    body = classify(reply.get("content"))
    if body and body.assessment and body.gap:
        return tuple(" ".join(text.split()) for text in (body.assessment, body.gap))
    return None


def _empty_locator(action):
    result = action_result(action) or {}
    if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
        return False
    if action["name"] == "query_topology":
        return (result.get("nodes") == [] and result.get("edges") == []
                and result.get("truncated") is False)
    if action["name"] == "search_observations" and "feedback" in action:
        facts = action.get("runtime_facts", {})
        verified = (
            result.get("status") == "SUCCEEDED" and len(facts.get("search_sources", ())) == 1
            or result.get("status") == "UNCHANGED" and facts.get("reuse_ranges") == []
        )
        return (verified and result.get("matches") == [] and not result.get("truncated")
                and result.get("next_page") is None)
    return (action["name"] == "search_observations"
            and result.get("status") in {"OK", "REUSED_QUERY"}
            and result.get("page") == 1
            and bool(result.get("archive_revision")) and result.get("has_more") is False
            and result.get("match_locations") == [] and not result.get("truncated")
            and not result.get("_other_sources"))


def _cli_matches(result, args, case_id, rid):
    request = result.get("request")
    return (
        isinstance(request, dict)
        and request.get("case_id") == case_id and request.get("task_ref") == rid
        and isinstance(request.get("request_id"), str) and bool(request["request_id"])
        and all(isinstance(args.get(key), str) and args[key].strip()
                and request.get(key) == args[key] for key in ("device", "command"))
    )


def _empty_cli(result):
    return (
        result.get("status") == "SUCCEEDED"
        and result.get("cli_status") == result.get("error_code") == "EMPTY_OUTPUT"
        and result.get("truncated") is False
        and result.get("raw_delivery") in {None, "ARCHIVE_SOURCE_UNAVAILABLE"}
        and isinstance(result.get("observation_id"), str) and bool(result["observation_id"])
        and all(result.get(key) in (None, "") for key in ("text", "archived_stdout", "stdout"))
        and not any(result.get(key) for key in (
            "material_ref", "stream", "end_byte", "_archive_digest", "window_truncated",
            "_capture_incomplete", "usage_uncertain",
        ))
    )


def _mixed_investigation(reply, actions, old, scope, observations=None):
    """Compare an entire proven batch in memory; an empty read never becomes a receipt."""
    if len(reply.get("tool_calls", ())) != len(actions):
        return None
    signature = []
    empty = False
    ids = set()
    for ordinal, (call, action, row) in enumerate(zip(
        reply["tool_calls"], actions, old, strict=True,
    )):
        identity, args = action_identity(call)
        call_id = call.get("id")
        result = action_result(action)
        if (not isinstance(call_id, str) or not call_id or call_id in ids
                or type(action.get("ordinal")) is not int or action["ordinal"] != ordinal
                or action["name"] != identity[0]
                or action["outcome"] != "EXECUTED" or action.get("reason_code")
                or not isinstance(args, dict) or not isinstance(result, dict)
                or args.get("refresh") or args.get("refresh_reason")):
            return None
        ids.add(call_id)
        if action["name"] == "read_cli":
            if "feedback" in action:
                # A static repeat can reference the original committed capture.
                obs = observations.get(result.get("observation_id")) if observations else None
                if (not obs or obs.case_id != scope[0] or obs.device != args.get("device")
                        or obs.command != args.get("command")
                        or result.get("status") not in {"SUCCEEDED", "UNCHANGED"}):
                    return None
                no_output = (result["status"] == "SUCCEEDED" and obs.error == "EMPTY_OUTPUT"
                             and not result.get("text")
                             and result.get("truncated") is False
                             and all(not raw.captured_bytes for raw in obs.outputs))
            else:
                if not _cli_matches(result, args, *scope):
                    return None
                no_output = _empty_cli(result)
            if row is None and no_output:
                empty = True
                signature.append((identity, "empty_cli"))
                continue
        elif (action["name"] != "read_observation" or not result.get("observation_id")
              or args.get("observation_id", args.get("observation")) != result["observation_id"]):
            return None
        reuse = action.get("runtime_facts", {}).get("reuse_ranges")
        if (not row or row.result[0] != "span"
                or not (row.result[-2] and (row.result[-1] or reuse))
                or not (row.complete and row.seen and row.repeat)
                or row.blocked or row.refresh or row.restored):
            return None
        signature.append((identity, row.result))
    return tuple(signature) if empty else None


def _investigation_row(reply, actions, old, unchanged, *, mixed_scope=None, observations=None):
    windows = frozenset(r.result for r in old if r and r.complete and not r.refresh)
    permitted = all(
        row and row.complete and not row.refresh or _empty_locator(action)
        for row, action in zip(old, actions, strict=True)
    )
    judgment = _assessment(reply) if unchanged and windows and (permitted or mixed_scope) else None
    if judgment and not permitted:
        signature = (
            _mixed_investigation(reply, actions, old, mixed_scope, observations)
            if all(judgment) else None
        )
        judgment = ("mixed_empty_cli", judgment, signature) if signature else None
    return judgment, windows, frozenset(r.result for r in old if r and r.complete and r.seen
                                        and not r.refresh)


def _sample_status(sample, old, actions, *, fresh, supplement, progressed):
    if sample and sample.progress is not None and sample.focus and sample.focus.known:
        return "CONFIRMED_PROGRESS" if sample.progress else "CONFIRMED_IDLE"
    if any(r and r.refresh for r in old):
        return "ACTIVE_REFRESH"
    if fresh:
        return "NEW_MATERIAL"
    if supplement or any(r and r.restored for r in old):
        return "RESTORED_MATERIAL"
    if any(r is None for r in old):
        if any(r is not None for r in old):
            return "MIXED_BATCH"
        if all(a["name"] in {"read_cli", "read_observation", "inspect_evidence"} for a in actions):
            return "MISSING_RECEIPT"
    return "UNKNOWN_DIAGNOSTIC_PROGRESS" if progressed or sample else "UNKNOWN"


def _pin(ref):
    value = ref.get("ref")
    version = ref.get("version")
    return f"{value}@{version}" if version is not None and value != version else value


def _relation(rel):
    return (_pin(rel["source"]), rel["relation"], _pin(rel["target"]))


def _snapshot(context, hypothesis):
    """Fingerprint stable facts in this invocation's authorized view, not presentation text."""
    projection = context["projection"]
    cognition = projection.get("cognition", {})
    nodes = cognition.get("nodes", ())
    target = next((node for node in nodes if node["version_ref"] == hypothesis), None)
    devices = (
        set(target.get("fault_targets", ())) & set(context["readable_devices"]) if target else set()
    )
    if hypothesis and not devices:
        return None
    edges = {_relation(row) for row in cognition.get("relations", ())}
    topology = projection.get("topology") or {}
    paths = {(row["source"], row["relation"], row["target"])
             for row in topology.get("edges", ()) if {"source", "relation", "target"} <= row.keys()}
    full = {
        "entities": sorted(_id(value) for value in devices | {
            row["id"] for row in topology.get("nodes", ()) if "id" in row
        }),
        "states": sorted(_id(row["version_ref"]) for row in nodes),
        "relations": sorted(_id(row) for row in edges | paths),
    }
    if not hypothesis:
        # Scoping has no diagnostic task graph. GDA can have several active hypotheses.
        # Only use facts from the authorized projection, never notes or raw CLI text.
        ledger = projection.get("diagnostic_ledger", ())
        pending = {_id(entry.get("item_id") or (group["device"], entry.get("feature")))
                   for group in ledger
                   for entry in (group, *group.get("features", ()))
                   if entry["status"] == "PENDING"}
        pending.update(_id(item["version_ref"])
                       for item in projection.get("diagnostic_hypotheses", ())
                       if not any(r["applicable"] for r in item.get("reports", ())))
        return {"full": full, "pending": sorted(pending)}
    focused_edges = {row for row in edges if row[2] == hypothesis}
    scope_nodes = {hypothesis} | {edge[0] for edge in focused_edges}
    focused_paths = {row for row in paths if {row[0], row[2]} & devices}
    focus = {
        "entities": sorted(_id(value) for value in devices),
        "states": sorted(_id(value) for value in scope_nodes),
        "relations": sorted(_id(row) for row in focused_edges | focused_paths),
    }
    return {"full": full, "focus": focus}


def _world(snapshot):
    return World(*(frozenset(snapshot[key]) for key in ("entities", "states", "relations")))


def _task_sample(before, after, receipts, progressed, idle, written):
    """Use the next authorized pre-turn view as the previous turn's committed post-state."""
    if not before or not after:
        return None
    changed = before != after
    full = _world(after["full"])
    pending = frozenset(after["pending"])
    # A resident observation can be the only known focus before the first topology write.
    sources = frozenset(_id(r.result[1]) for r in receipts
                        if r and r.result[0] in {"span", "search"})
    writes = frozenset(r.identity for r in receipts if r and r.result[0] == "write")
    actions = sources | writes or frozenset(_id(r.identity) for r in receipts if r)
    spans = frozenset(_id(r.result) for r in receipts if r and not r.denied)
    focus = World(sources, pending, spans) if sources or pending or writes else full
    return Sample(full, focus, pending, actions,
                  1 if written or progressed and changed
                  else 0 if idle and not changed else None)


def _post_sample(record, events, hypothesis, rid, idle, written):
    if record is None:
        return None
    full, focus = (_world(record[k]) for k in ("full", "focus"))
    # This prefix can incorporate only the current actor's committed writes from this turn.
    # Unknown/retracted extensions are excluded from scoring, not treated as stagnation.
    relevant = set()
    states = set()
    relations = set()
    for event in events:
        states.update(_id(f"{row['ref']}@{row['version']}") for row in event.get("claims", ()))
        for row in event.get("relations", ()):
            key = _relation(row)
            relations.add(_id(key))
            if key[2] == hypothesis and key[1] in {"SUPPORTS", "REFUTES", "GROUNDS"}:
                relevant.add(key)
    new = {_id(key) for key in relevant} - focus.relations
    full = replace(full, states=full.states | states, relations=full.relations | relations)
    focus = replace(focus, states=focus.states | {_id(key[0]) for key in relevant},
                    relations=focus.relations | {_id(key) for key in relevant})
    return Sample(full, focus, frozenset({hypothesis}), frozenset({rid}),
                  1 if new or written else 0 if idle else None)


def evaluate(tx, case_id, actor, task, context, menu, history, inputs, resolve, *,
             available, progress, no_progress_rounds, host_triggered, hard_guard=False):
    """Read only committed turns and return one optional, non-authoritative suggestion."""
    role = context["capability"]
    verifier = role == VERIFIER
    priority = _priority(context)
    rid = hypothesis = None
    if verifier:
        if len(context["inbound"]) != 1:
            return {"suppressed": "NO_SOLE_REQUEST", "priority_reason": priority}, None
        [rid] = context["inbound"]
        if tx.active_request(case_id, actor) != rid:
            return {"suppressed": "PRIORITY_INPUT", "priority_reason": "ASSIGNMENT_CHANGED"}, None
        hypothesis = formal_request(tx, case_id, rid)
        if (not hypothesis
                or hypothesis not in dict(delivered_messages(tx, case_id, actor)).get(rid, ())
                or resolve(tx, case_id, actor, hypothesis) != hypothesis):
            return {"suppressed": "UNVERIFIED_REQUEST_VERSION", "priority_reason": priority}, None
    elif role == SCOPING and context["owner"] != actor:
        if len(context["inbound"]) != 1:
            return {"suppressed": "NO_SOLE_REQUEST", "priority_reason": priority}, None
        [rid] = context["inbound"]
        if rid not in dict(delivered_messages(tx, case_id, actor)):
            return {
                "suppressed": "PRIORITY_INPUT", "priority_reason": "UNDELIVERED_ASSIGNMENT",
            }, None
    elif role not in {SCOPING, GENERAL} or context["owner"] != actor or context["inbound"]:
        return {"suppressed": "PRIORITY_INPUT", "priority_reason": "AUTHORITY_CHANGED"}, None
    if role != GENERAL and context.get("outbound"):
        priority = priority or "OUTBOUND_ASSIGNMENT"
    execution = context["projection"].get("source_revision", {}).get("execution")
    if not execution:
        return {"suppressed": "UNPROVEN_EXECUTION", "priority_reason": priority}, None

    scope = _scope(case_id, actor, task, rid or role, hypothesis, execution)
    outbound = outbound_signature(tx, case_id, actor) if role == GENERAL else None
    current_snapshot = _snapshot(context, hypothesis)
    rounds = [event for _, event in tx.actor_events(case_id, actor, kinds=("invoked",))]
    batches = {actions[0]["turn"]: (reply, actions) for reply, actions in history if actions}
    eligible = []
    scope_boundary = False
    for invocation in reversed(rounds):
        turn = invocation["turn"]
        mark = invocation.get("pos_wink", {})
        if (invocation.get("bindings", {}).get("report") != rid
                or mark.get("scope") != scope
                or (invocation.get("basis") or {}).get("execution") != execution
                or role == GENERAL and mark.get("outbound_fingerprint", _id([])) != outbound):
            scope_boundary = True
            break
        eligible.append((turn, invocation))

    commits = {}
    for event in tx.cognition_events(case_id, task) if verifier else ():
        if event["kind"] == "cognition_committed":
            payload = event["payload"]
            commits.setdefault(payload["invocation"], []).append(payload)

    observations = {o.observation_id: o for o in tx.observations(case_id)}
    samples, recent, targets = [], [], []
    sample_status = deque(maxlen=WINDOW)
    investigations = deque(maxlen=INVESTIGATION_LOOKBACK)
    episode = []
    # Keep only a reference to the committed trigger, never an old prompt or delivery count.
    previous_mark = eligible[0][1]["pos_wink"] if eligible else {}
    active = previous_mark.get("active")
    active_rows = ()
    step = 0
    for index in reversed(range(len(eligible))):
        turn, invocation = eligible[index]
        reply, actions = batches.get(turn, ({}, ()))
        calls = reply.get("tool_calls", ())
        prior = inputs.get(turn)
        blocked = invocation.get("pos_wink", {}).get("priority_reason")
        blocked = blocked or ("NEW_EVENT" if invocation.get("selected") else None)
        if not blocked and (not calls or len(actions) != len(calls) or prior is None):
            blocked = "MISSING_RECEIPT"
        if not blocked and any(
            a["outcome"] == "FAILED" or a.get("reason_code") in {
                "PROVIDER_ERROR", "TIMEOUT", "AUTHORITY_CHANGED",
            } for a in actions
        ):
            blocked = "FAILED_ACTION"
        if not blocked and any(a["name"] in ACTIONS for a in actions):
            blocked = "COMMUNICATION_BATCH"
        if blocked:
            if (not index and active and prior and actions
                    and progress(tx, case_id, actions, prior)):
                active = None
            sample_status.append(blocked)
            recent.clear()
            targets.clear()
            if blocked in {"HANDOFF", "BACKLOG", "NEW_EVENT", "OUTBOUND_ASSIGNMENT"}:
                samples.clear()
            investigations.clear()
            episode.clear()
            continue
        step += 1
        old, fresh = _receipts(tx, case_id, calls, actions, prior, available, observations)
        material = prior.supplement or fresh
        progressed = progress(tx, case_id, actions, prior)
        known_idle = (not material and not progressed and bool(old)
                      and all(row is not None and not row.blocked and (row.repeat or row.denied)
                              for row in old))
        written = any(r and r.result[0] == "write" and not r.repeat for r in old)
        before = invocation.get("pos_wink", {}).get("snapshot")
        after = (eligible[index - 1][1]["pos_wink"].get("snapshot") if index else current_snapshot)
        if verifier:
            sample = _post_sample(before, commits.get(turn, ()), hypothesis, rid,
                                  known_idle and before == after, written)
            prior_basis = invocation.get("basis") or {}
            next_basis = (
                (eligible[index - 1][1].get("basis") or {}) if index
                else context["projection"]["source_revision"]
            )
            mixed_scope = (case_id, rid) if all(
                prior_basis.get(key) is not None and prior_basis[key] == next_basis.get(key)
                for key in ("case", "topology")
            ) else None
            investigations.append(_investigation_row(
                reply, actions, old, not material and not progressed and bool(before)
                and before == after and not commits.get(turn),
                mixed_scope=mixed_scope, observations=observations,
            ))
        else:
            sample = _task_sample(before, after, old, progressed, known_idle, written)
            if before != after:
                recent.clear()
                targets.clear()
                episode.clear()
        targets.append({_id((r.identity, r.result)) for r in old if r and not r.blocked})
        episode.append(turn)
        if sample is not None:
            samples.append(sample)
        sample_status.append(_sample_status(
            sample, old, actions, fresh=fresh, supplement=prior.supplement, progressed=progressed,
        ))
        u = sample.progress if sample is not None else None
        if active and active["turn"] == turn:
            active_rows = old
        if not index and (u == 1 or material or progressed):
            active = None
        evidence = (tuple(r.identity for r in old)
                    if u == 0 and all(a["name"] == "record_evidence" for a in actions) else ())
        recent = [*recent[-1:], (old, material, u == 1, progressed, False, u, evidence)]

    result = score(samples, minimum=MIN_WINDOW)
    metadata = {
        "scope": scope, "round": step,
        "precision": "hypothesis_version" if verifier else (
            "topology" if role == SCOPING else "diagnostic_task"
        ),
        **asdict(result), "candidate": False, "attempted": False, "delivered": None,
        "priority_reason": priority,
        "last_sample": (sample_status[-1] if sample_status else
                        "SCOPE_CHANGED" if scope_boundary else "UNKNOWN"),
        "excluded_counts": dict(Counter(
            reason for reason in sample_status
            if reason not in {"CONFIRMED_PROGRESS", "CONFIRMED_IDLE"}
        )),
    }
    if outbound is not None:
        metadata["outbound_fingerprint"] = outbound
    if current_snapshot is not None:
        metadata["snapshot"] = current_snapshot
    if result.valid < MIN_WINDOW:
        metadata["unscoreable"] = "INSUFFICIENT_PROVEN_WORLD"
    else:
        metadata["window_kind"] = "full" if result.valid == WINDOW else "early"
    if priority:
        reason = "PRIORITY_INPUT"
    elif len(recent) != 2:
        reason = "INSUFFICIENT_ADJACENT_ROUNDS"
    else:
        pattern, reason = _detect(recent, result, targets, episode, inputs, batches,
                                  verifier, investigations, metadata)
        if pattern:
            metadata.update(candidate=True, trigger=pattern, boundary=_id(episode[-2:]))
            active = {"trigger": pattern, "turn": episode[-1]}
            active_rows = recent[-1][0]
        elif (not reason and metadata["last_sample"] == "CONFIRMED_IDLE"
              and result.h is not None and result.h > HEALTH):
            # A healthy score must include this turn. Unknown receipts can leave an old
            # score unchanged, and insufficient samples cannot establish recovery.
            active = None
    # Only PoS carries a pattern between turns. Recompute the Host source from
    # the same counter used for the stop decision, even when PoS has recovered.
    if active:
        metadata["active"] = active
    if host_triggered:
        metadata["host_triggered"] = True
    if not active and not host_triggered:
        return {**metadata, "suppressed": reason or "NO_REPEATED_OR_STALLED_BATCH"}, None
    if priority or hard_guard:
        return {**metadata, "suppressed": "PRIORITY_INPUT" if priority else "HARD_GUARD"}, None
    if active and not active_rows and not host_triggered:
        return {**metadata, "suppressed": "MISSING_RECEIPT"}, None
    if not metadata["candidate"]:
        metadata["no_trigger"] = reason or "NO_REPEATED_OR_STALLED_BATCH"
    pattern = active["trigger"] if active and active_rows else None
    current = tx.get(case_id)
    instruction = tx.message(case_id, rid).get("instruction") if rid else None
    chinese = bool(search(r"[\u3400-\u9fff]", instruction or current.task.question))
    if not pattern:
        text = ("请重新评估尚未解决的问题，换一种调查策略。" if chinese else
                "Reassess the unresolved gap and choose a different investigation strategy.")
    elif pattern == "repeated_unchanged_evidence":
        text = evidence_guidance(chinese=chinese)
    elif pattern == "stalled_investigation":
        remaining = context.get("remaining_budget", {}).get(BudgetResource.LLM_CALL)
        text = stalled_guidance(report="report" in menu, low_budget=(
            type(remaining) is int and 0 < remaining <= 5
        ), chinese=chinese)
    elif verifier:
        text = guidance(pattern, active_rows, report="report" in menu, chinese=chinese)
    else:
        text = task_guidance(scoping=role == SCOPING, delegated=bool(rid), chinese=chinese,
                             denied=any(r and r.denied for r in active_rows))
    advisory = {"no_progress_rounds": no_progress_rounds, "guidance": text}
    if pattern:
        advisory["pattern"] = pattern
    latest = batches.get(eligible[0][0], (None, ()))[1] if eligible else ()
    if latest and all(
        a["name"] in {"search_observations", "search_evidence"} and a["outcome"] == "EXECUTED"
        and (action_result(a) or {}).get("status") == "UNCHANGED" for a in latest
    ):
        advisory["facts"] = ["上轮搜索结果均未变化。" if chinese else
                             "All searches in the last round returned unchanged results."]
    elif no_progress_rounds:
        advisory["facts"] = ["尚未确认新的调查进展。" if chinese else
                             "No new investigation progress has been confirmed."]
    if any(r and r.result[0] == "write" for r in active_rows):
        write_turn = active["turn"]
        # A carried Wink can rely on a previously confirmed receipt even after it
        # leaves the current feedback list. A new write still needs visible proof.
        advisory["_unchanged_feedback"] = tuple(
            (write_turn, row["ordinal"])
            for row, r in zip(batches[write_turn][1], active_rows, strict=True)
            if r and r.result[0] == "write" and not any(
                f"feedback:{write_turn}:{row['ordinal']}" in prior.confirmed_feedback
                for prior in inputs.values()
            )
        )
    return metadata, advisory


def _detect(recent, result, targets, episode, inputs, batches, verifier, investigations, metadata):
    first, last = recent
    metadata.update(material_new=last[1], diagnosis_changed=last[2],
                    material_only=last[1] and not last[2])
    pattern = suppressed = None
    writes = any(r and r.result[0] == "write" for r in last[0])
    if repeated_unchanged_evidence(first[-1], last[-1]):
        pattern = "repeated_unchanged_evidence"
    elif (not any(last[1:5]) and short_repeat(first[0], last[0])
          and (not writes or first[5] == last[5] == 0)):
        pattern = "short_repeat"
    elif result.pattern and all(row[5] == 0 and not any(row[1:5]) for row in recent):
        if result.valid < WINDOW and (result.s is None or result.s < EARLY_STAGNATION):
            suppressed = "RECENT_PROGRESS"
        elif result.valid < WINDOW and not targets[-1].issubset(set().union(*targets[-WINDOW:-1])):
            suppressed = "NEW_READ_TARGET"
        else:
            pattern = result.pattern
    if writes and pattern:
        previous, write_turn = episode[-2:]
        current_input = inputs[write_turn]
        previous_actions = batches[previous][1]
        if not all(f"feedback:{previous}:{row['ordinal']}" in current_input.confirmed_feedback
                   for row in previous_actions):
            suppressed = ("MISSING_EVIDENCE_FEEDBACK" if pattern == "repeated_unchanged_evidence"
                          else "MISSING_WRITE_FEEDBACK")
            pattern = None
    if (pattern is None and not suppressed and verifier
            and stalled_investigation(list(investigations))):
        pattern = "stalled_investigation"
        if len(investigations[-1][0]) == 3:
            metadata["trigger_detail"] = "mixed_empty_cli"
    return pattern, suppressed
