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
    INVESTIGATION_LOOKBACK,
    MIN_WINDOW,
    WINDOW,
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
    suppression,
    task_guidance,
)
from anthill.context.working_set_facts import read_event
from anthill.host.budget import BudgetResource
from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivered_messages, formal_request
from anthill.knowledge.tools import skill_identity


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


def _receipts(tx, case_id, calls, actions, basis, available):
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
        row = receipt(action, identity)
        if row is not None:
            delta = available(tx, case_id, action, basis)
            source = (read_event(case_id, action, Ranges(), meaningful=True)
                      if row.result[0] == "span" else None)
            repeated_span = bool(source and source.load and basis.visible.covers(source.load))
            old_span = bool(source and source.load and basis.seen.covers(source.load))
            restored = bool(delta & basis.pending) or old_span and not repeated_span
            fresh = fresh or bool((source.load if source else delta) - basis.seen)
            refresh = isinstance(args, dict) and bool(
                args.get("refresh_reason") or args.get("refresh")
            )
            payload = action.get("result") or {}
            complete = bool(source and source.load and not payload.get("window_truncated")
                            and payload.get("_selection_end_byte", row.result[4]) == row.result[4])
            row = replace(
                row, blocked=row.blocked or refresh or restored or basis.supplement,
                repeat=row.repeat or repeated_span, seen=old_span, complete=complete,
                restored=restored, refresh=refresh or row.blocked,
            )
        result.append(row)
    return tuple(result), fresh


def _unchanged_evidence(tx, case_id, actions, basis):
    batch = []
    for action in actions:
        result = action.get("result") or {}
        if (action["name"] != "record_evidence" or action["outcome"] != "EXECUTED"
                or not isinstance(result, dict) or result.get("status") != "UNCHANGED"
                or not result.get("observation_id") or not result.get("evidence_refs")):
            return ()
        targets = []
        for pin in result["evidence_refs"]:
            span = tx.span(case_id, pin)
            if not span or span.observation_id != result["observation_id"]:
                return ()
            source = Source(case_id, span.observation_id, span.blob_digest, span.stream)
            if not basis.seen.covers(Ranges([Span(source, span.start_byte, span.end_byte)])):
                return ()
            targets.append((
                pin, span.start_byte, span.end_byte, span.blob_digest, span.slice_digest,
            ))
        batch.append((result["observation_id"], tuple(sorted(targets))))
    return tuple(batch)


def _assessment(reply):
    body = classify(reply.get("content"))
    if body and body.assessment and body.gap:
        return tuple(" ".join(text.split()) for text in (body.assessment, body.gap))
    return None


def _empty_locator(action):
    result = action.get("result") or {}
    if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
        return False
    if action["name"] == "query_topology":
        return (result.get("nodes") == [] and result.get("edges") == []
                and result.get("truncated") is False)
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


def _mixed_investigation(reply, actions, old, scope):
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
        result = action.get("result")
        if (not isinstance(call_id, str) or not call_id or call_id in ids
                or type(action.get("ordinal")) is not int or action["ordinal"] != ordinal
                or action["name"] != identity[0]
                or action["outcome"] != "EXECUTED" or action.get("reason_code")
                or not isinstance(args, dict) or not isinstance(result, dict)
                or args.get("refresh") or args.get("refresh_reason")):
            return None
        ids.add(call_id)
        if action["name"] == "read_cli":
            if not _cli_matches(result, args, *scope):
                return None
            if row is None and _empty_cli(result):
                empty = True
                signature.append((identity, "empty_cli"))
                continue
        elif (action["name"] != "read_observation" or not args.get("observation")
              or args["observation"] != result.get("observation_id")):
            return None
        if (not row or row.result[0] != "span"
                or not all(row.result[-2:])
                or not (row.complete and row.seen and row.repeat)
                or row.blocked or row.refresh or row.restored):
            return None
        signature.append((identity, row.result))
    return tuple(signature) if empty else None


def _visible_skill_read_batch(reply, actions, old, invocation_basis, prior, scope):
    """Prove a whole mixed batch without making skills into scoring receipts."""
    calls = reply.get("tool_calls", ())
    if not calls or not len(calls) == len(actions) == len(old) or prior.supplement:
        return None
    visible_skills = invocation_basis.get("visible_skills") or ()
    signature, ids = [], set()
    has_skill = has_span = False
    for ordinal, (call, action, row) in enumerate(zip(calls, actions, old, strict=True)):
        identity, args = action_identity(call)
        call_id, result = call.get("id"), action.get("result")
        name = action["name"]
        if (not isinstance(call_id, str) or not call_id or call_id in ids
                or type(action.get("ordinal")) is not int or action["ordinal"] != ordinal
                or name != identity[0] or action["outcome"] != "EXECUTED"
                or action.get("reason_code") or not isinstance(args, dict)
                or not isinstance(result, dict) or result.get("error_code")
                or args.get("refresh") or args.get("refresh_reason")):
            return None
        ids.add(call_id)
        if name == "load_skill":
            section = args.get("section")
            if (result.get("status") != "ALREADY_VISIBLE" or result.get("truncated")
                    or args.get("query") is not None or set(args) - {"skill_id", "section", "query"}
                    or args.get("skill_id") != result.get("skill_id")
                    or (section if section is not None else "SKILL") != result.get("section_id")
                    or any(not isinstance(result.get(key), str) or not result[key]
                           for key in ("skill_id", "section_id", "skill_version", "content_digest"))
                    or (result.get("reference_version") is not None
                        and not isinstance(result["reference_version"], str))
                    or (result["section_id"] != "SKILL" and not result.get("reference_version"))):
                return None
            key = skill_identity(result)
            if key not in visible_skills and list(key) not in visible_skills:
                return None
            signature.append((name, key))
            has_skill = True
            continue
        if name == "read_cli":
            if (not _cli_matches(result, args, *scope) or result.get("status") != "SUCCEEDED"
                    or result.get("cli_status") not in (None, "OUTPUT_PRESENT")):
                return None
        elif (name != "read_observation" or not args.get("observation")
              or args["observation"] != result.get("observation_id")
              or result.get("status") != "OK"):
            return None
        if (not row or row.result[0] != "span" or row.blocked or row.restored or row.refresh
                or not result.get("_archive_digest") or not result.get("_slice_digest")):
            return None
        if result.get("raw_delivery") == "ALREADY_VISIBLE" and not result.get("text"):
            # The Host omitted redundant bytes. The input's exact archive range,
            # not the label alone, proves visibility for this branch.
            _, obs, stream, start, end, version, _ = row.result
            covered = Ranges([Span(Source(scope[0], obs, version, stream), start, end)])
            if (result.get("window_truncated")
                    or result.get("_selection_end_byte", end) != end
                    or not prior.visible.covers(covered) or not prior.seen.covers(covered)
                    or covered & prior.pending):
                return None
        elif not (row.complete and row.seen and row.repeat):
            return None
        signature.append((identity, row.result))
        has_span = True
    return tuple(signature) if has_skill and has_span else None


def _investigation_row(reply, actions, old, unchanged, *, mixed_scope=None):
    windows = frozenset(r.result for r in old if r and r.complete and not r.refresh)
    permitted = all(
        row and row.complete and not row.refresh or _empty_locator(action)
        for row, action in zip(old, actions, strict=True)
    )
    judgment = _assessment(reply) if unchanged and windows and (permitted or mixed_scope) else None
    if judgment and not permitted:
        signature = (
            _mixed_investigation(reply, actions, old, mixed_scope) if all(judgment) else None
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
        ledger = projection.get("diagnostic_ledger", {})
        pending = {_id((key, entry.get("feature")))
                   for key, group in ledger.items()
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


def _task_sample(before, after, receipts, progressed, idle):
    """Use the next authorized pre-turn view as the previous turn's committed post-state."""
    if not before or not after:
        return None
    changed = before != after
    full = _world(after["full"])
    pending = frozenset(after["pending"])
    # A resident observation can be the only known focus before the first topology write.
    sources = frozenset(_id(r.result[1]) for r in receipts
                        if r and r.result[0] in {"span", "search"})
    actions = sources or frozenset(_id(r.identity) for r in receipts if r)
    spans = frozenset(_id(r.result) for r in receipts if r and not r.denied)
    focus = World(sources, pending, spans) if sources or pending else full
    return Sample(full, focus, pending, actions,
                  1 if progressed and changed else 0 if idle and not changed else None)


def _post_sample(record, events, hypothesis, rid, idle, new_input):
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
                  1 if new else 0 if idle and not new_input else None)


def evaluate(tx, case_id, actor, task, context, menu, history, inputs, resolve, *,
             available, progress, hard_guard=False):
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
    rounds = {}
    responded = set()
    delivered = set()
    for _, event in tx.actor_events(case_id, actor, kinds=("invoked", "response")):
        if event["kind"] == "invoked":
            rounds[event["turn"]] = event
        else:
            responded.add(event["turn"])
            if event.get("pos_wink_delivered"):
                delivered.add(event["turn"])
    batches = {actions[0]["turn"]: (reply, actions) for reply, actions in history if actions}
    # Reminder limits belong to the task, not to a run of adjacent reads or a
    # particular configuration of outstanding requests.
    cadence = [turn for turn, row in rounds.items()
               if row.get("pos_wink", {}).get("scope") == scope and turn in responded]
    nudged = tuple(i for i, turn in enumerate(cadence, 1) if turn in delivered)
    eligible = []
    scope_boundary = False
    for turn, invocation in reversed(rounds.items()):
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

    samples, recent, targets = [], [], []
    sample_status = deque(maxlen=WINDOW)
    investigations = deque(maxlen=INVESTIGATION_LOOKBACK)
    skill_ready = set()
    episode = []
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
        if not blocked and any(
            a["name"] in {"wait", "report", "inform", "request"} for a in actions
        ):
            blocked = "COMMUNICATION_BATCH"
        if blocked:
            sample_status.append(blocked)
            recent.clear()
            targets.clear()
            if blocked in {"HANDOFF", "BACKLOG", "NEW_EVENT", "OUTBOUND_ASSIGNMENT"}:
                samples.clear()
            investigations.clear()
            episode.clear()
            continue
        step += 1
        old, fresh = _receipts(tx, case_id, calls, actions, prior, available)
        material = prior.supplement or fresh
        progressed = progress(tx, case_id, actions, prior)
        known_idle = (not material and not progressed and bool(old)
                      and all(row is not None and not row.blocked and (row.repeat or row.denied)
                              for row in old))
        before = invocation.get("pos_wink", {}).get("snapshot")
        after = (eligible[index - 1][1]["pos_wink"].get("snapshot") if index else current_snapshot)
        if verifier:
            sample = _post_sample(before, commits.get(turn, ()), hypothesis, rid,
                                  known_idle, False)
            prior_basis = invocation.get("basis") or {}
            next_basis = (
                (eligible[index - 1][1].get("basis") or {}) if index
                else context["projection"]["source_revision"]
            )
            mixed_scope = (case_id, rid) if all(
                prior_basis.get(key) is not None and prior_basis[key] == next_basis.get(key)
                for key in ("case", "topology")
            ) else None
            unchanged = (
                not material and not progressed and bool(before)
                and before == after and not commits.get(turn)
            )
            if mixed_scope and unchanged and turn in responded:
                skill_ready.add(turn)
            investigations.append(_investigation_row(
                reply, actions, old, unchanged, mixed_scope=mixed_scope,
            ))
        else:
            sample = _task_sample(before, after, old, progressed, known_idle)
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
        evidence = (_unchanged_evidence(tx, case_id, actions, prior)
                    if not material and not progressed and before and before == after else ())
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
        return {**metadata, "suppressed": "PRIORITY_INPUT"}, None
    if len(recent) != 2:
        return {**metadata, "suppressed": "INSUFFICIENT_ADJACENT_ROUNDS"}, None

    first, last = recent
    metadata.update(material_new=last[1], diagnosis_changed=last[2],
                    material_only=last[1] and not last[2])
    pattern = suppressed = None
    mixed_repeat = False
    ordinary_repeat = not any(last[1:5]) and short_repeat(first[0], last[0])
    paired = episode[-2:]
    if verifier and not ordinary_repeat and set(paired) <= skill_ready:
        prior_batch, latest_batch = (
            _visible_skill_read_batch(*batches[turn], row[0], rounds[turn]["basis"],
                                      inputs[turn], (case_id, rid))
            for turn, row in zip(paired, recent, strict=True)
        )
        mixed_repeat = bool(prior_batch and prior_batch == latest_batch)
    if ordinary_repeat or mixed_repeat:
        pattern = "short_repeat"
        if mixed_repeat:
            metadata["trigger_detail"] = "mixed_visible_skill_read"
    elif repeated_unchanged_evidence(first[-1], last[-1]):
        previous, evidence_turn = episode[-2:]
        current_input = inputs[evidence_turn]
        previous_actions = batches[previous][1]
        if all(f"feedback:{previous}:{row['ordinal']}" in current_input.confirmed_feedback
               for row in previous_actions):
            pattern = "repeated_unchanged_evidence"
        else:
            suppressed = "MISSING_EVIDENCE_FEEDBACK"
    elif result.pattern and all(row[5] == 0 and not any(row[1:5]) for row in recent):
        if result.valid < WINDOW and (result.s is None or result.s < EARLY_STAGNATION):
            suppressed = "RECENT_PROGRESS"
        elif result.valid < WINDOW and not targets[-1].issubset(set().union(*targets[-WINDOW:-1])):
            suppressed = "NEW_READ_TARGET"
        else:
            pattern = result.pattern
    if (pattern is None and not suppressed and verifier
            and stalled_investigation(list(investigations))):
        pattern = "stalled_investigation"
        if len(investigations[-1][0]) == 3:
            metadata["trigger_detail"] = "mixed_empty_cli"
    if not pattern:
        return {**metadata, "suppressed": suppressed or "NO_REPEATED_OR_STALLED_BATCH"}, None
    boundary = _id(episode[-2:])
    metadata.update(candidate=True, trigger=pattern, boundary=boundary)
    if any(
        turn not in responded and invocation.get("pos_wink", {}).get("attempted")
        and invocation["pos_wink"].get("boundary") == boundary for turn, invocation in eligible
    ):
        return {**metadata, "suppressed": "UNCONFIRMED_PRIOR_ATTEMPT"}, None
    if prior := suppression(nudged, len(cadence)):
        return {**metadata, "suppressed": prior}, None
    if (hard_guard or context.get("report_opportunity") or context.get("stall_feedback")
            or (not verifier and context.get("investigation_feedback"))):
        return {**metadata, "suppressed": "EXISTING_GUIDANCE"}, None
    current = tx.get(case_id)
    instruction = tx.message(case_id, rid).get("instruction") if rid else None
    chinese = bool(search(r"[\u3400-\u9fff]", instruction or current.task.question))
    if pattern == "repeated_unchanged_evidence":
        text = evidence_guidance(chinese=chinese)
    elif pattern == "stalled_investigation":
        remaining = context.get("remaining_budget", {}).get(BudgetResource.LLM_CALL)
        text = stalled_guidance(report="report" in menu, low_budget=(
            type(remaining) is int and 0 < remaining <= 5
        ), chinese=chinese)
    elif verifier:
        text = guidance(pattern, last[0], report="report" in menu, chinese=chinese)
    else:
        text = task_guidance(scoping=role == SCOPING, delegated=bool(rid), chinese=chinese,
                             denied=any(r and r.denied for r in last[0]))
    advisory = {"guidance": text}
    if pattern == "repeated_unchanged_evidence":
        advisory["_unchanged_feedback"] = tuple(
            (evidence_turn, row["ordinal"]) for row in batches[evidence_turn][1]
        )
    return metadata, advisory
