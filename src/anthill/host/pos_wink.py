"""Project committed diagnostic history to the advisory PoS/Wink rules."""

from dataclasses import asdict, replace
from hashlib import sha256
from json import dumps
from re import search

from anthill.context.feedback import action_identity, rejection_signature
from anthill.context.material_ranges import Ranges
from anthill.context.pos_wink import (
    EARLY_STAGNATION,
    MIN_WINDOW,
    WINDOW,
    Sample,
    World,
    guidance,
    receipt,
    score,
    short_repeat,
    suppression,
    task_guidance,
)
from anthill.context.working_set_facts import read_event
from anthill.host.history import GENERAL, SCOPING, VERIFIER, delivered_messages, formal_request


def _id(value):
    return sha256(dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _scope(case, actor, task, request, hypothesis, execution):
    return _id((case, actor, task, request, hypothesis, execution))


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
            row = replace(
                row, blocked=row.blocked or refresh or restored or basis.supplement,
                repeat=row.repeat or repeated_span,
            )
        result.append(row)
    return tuple(result), fresh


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
    if verifier and len(context["inbound"]) != 1:
        return {"suppressed": "NO_SOLE_REQUEST"}, None
    if (context["events"] or context.get("backlog") or context.get("outbound")
            or context.get("handoff")):
        return {"suppressed": "PRIORITY_INPUT"}, None
    rid = hypothesis = None
    if verifier:
        [rid] = context["inbound"]
        if tx.active_request(case_id, actor) != rid:
            return {"suppressed": "PRIORITY_INPUT"}, None
        hypothesis = formal_request(tx, case_id, rid)
        if (not hypothesis
                or hypothesis not in dict(delivered_messages(tx, case_id, actor)).get(rid, ())
                or resolve(tx, case_id, actor, hypothesis) != hypothesis):
            return {"suppressed": "UNVERIFIED_REQUEST_VERSION"}, None
    elif role == SCOPING and context["owner"] != actor:
        if len(context["inbound"]) != 1:
            return {"suppressed": "NO_SOLE_REQUEST"}, None
        [rid] = context["inbound"]
        if rid not in dict(delivered_messages(tx, case_id, actor)):
            return {"suppressed": "PRIORITY_INPUT"}, None
    elif role not in {SCOPING, GENERAL} or context["owner"] != actor or context["inbound"]:
        return {"suppressed": "PRIORITY_INPUT"}, None
    execution = context["projection"].get("source_revision", {}).get("execution")
    if not execution:
        return {"suppressed": "UNPROVEN_EXECUTION"}, None

    scope = _scope(case_id, actor, task, rid or role, hypothesis, execution)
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
    batches = {actions[0]["turn"]: (reply.get("tool_calls", ()), actions)
               for reply, actions in history if actions}
    # Keep the contiguous assignment/execution suffix. Another request or authority version
    # is a hard boundary, even if a later action has the same bytes as a prior assignment.
    eligible = []
    for turn, invocation in reversed(rounds.items()):
        if (invocation.get("bindings", {}).get("report") != rid
                or (not verifier and invocation.get("pos_wink", {}).get("scope") != scope)
                or (invocation.get("basis") or {}).get("execution") != execution):
            break
        eligible.append((turn, invocation))

    commits = {}
    for event in tx.cognition_events(case_id, task) if verifier else ():
        if event["kind"] == "cognition_committed":
            payload = event["payload"]
            commits.setdefault(payload["invocation"], []).append(payload)

    samples, recent, nudged = [], [], []
    targets = []
    step = 0
    for index in reversed(range(len(eligible))):
        turn, invocation = eligible[index]
        calls, actions = batches.get(turn, ((), ()))
        prior = inputs.get(turn)
        counted = turn in delivered and invocation.get("pos_wink", {}).get("scope") == scope
        if (not calls or len(actions) != len(calls) or prior is None
                or any(a["name"] in {"wait", "report", "inform", "request"} for a in actions)
                or any(a["outcome"] == "FAILED" for a in actions)
                or any(a.get("outcome") == "REJECTED" and a.get("reason_code") in {
                    "PROVIDER_ERROR", "TIMEOUT", "AUTHORITY_CHANGED",
                } for a in actions)):
            if counted:
                # A delivered reminder counts even if the response cannot score.
                nudged.append(step)
            recent.clear()  # Missing/partial/irrelevant rounds never manufacture adjacency.
            targets.clear()
            continue
        step += 1
        if counted:
            nudged.append(step)
        old, fresh = _receipts(tx, case_id, calls, actions, prior, available)
        material = prior.supplement or fresh
        new_input = bool(invocation.get("selected"))
        progressed = progress(tx, case_id, actions, prior)
        known_idle = (not material and not progressed and bool(old)
                      and all(row is not None and not row.blocked and (row.repeat or row.denied)
                              for row in old))
        # A newly read byte is not sufficient. Learn changes only from committed, linked facts.
        before = invocation.get("pos_wink", {}).get("snapshot")
        if verifier:
            sample = _post_sample(before, commits.get(turn, ()), hypothesis, rid,
                                  known_idle, new_input)
        else:
            after = (eligible[index - 1][1]["pos_wink"].get("snapshot")
                     if index else current_snapshot)
            sample = _task_sample(before, after, old, progressed, known_idle and not new_input)
            if before != after:
                recent.clear()
                targets.clear()
        # A new selector may cover already visible bytes. During early scoring, wait
        # for a return to a previous target rather than interrupting that first check.
        targets.append({_id((r.identity, r.result)) for r in old if r and not r.blocked})
        if sample is not None:
            samples.append(sample)
        u = sample.progress if sample is not None else None
        recent = [*recent[-1:], (old, material, u == 1, progressed, new_input, u)]

    result = score(samples, minimum=MIN_WINDOW)
    metadata = {
        "scope": scope, "round": step,
        "precision": "hypothesis_version" if verifier else (
            "topology" if role == SCOPING else "diagnostic_task"
        ),
        **asdict(result), "candidate": False, "attempted": False, "delivered": None,
    }
    if current_snapshot is not None:
        metadata["snapshot"] = current_snapshot
    if result.valid < MIN_WINDOW:
        metadata["unscoreable"] = "INSUFFICIENT_PROVEN_WORLD"
    else:
        metadata["window_kind"] = "full" if result.valid == WINDOW else "early"
    if len(recent) != 2:
        return {**metadata, "suppressed": "INSUFFICIENT_ADJACENT_ROUNDS"}, None
    first, last = recent
    metadata.update(material_new=last[1], diagnosis_changed=last[2],
                    material_only=last[1] and not last[2])
    pattern = None
    if not any(last[1:5]) and not first[4] and short_repeat(first[0], last[0]):
        pattern = "short_repeat"
    elif result.pattern and all(row[-1] == 0 and not any(row[1:5]) for row in recent):
        if result.valid < WINDOW:
            if result.s is None or result.s < EARLY_STAGNATION:
                return {**metadata, "suppressed": "RECENT_PROGRESS"}, None
            if not targets[-1].issubset(set().union(*targets[-WINDOW:-1])):
                return {**metadata, "suppressed": "NEW_READ_TARGET"}, None
        pattern = result.pattern
    if not pattern:
        return {**metadata, "suppressed": "NO_REPEATED_OR_STALLED_BATCH"}, None
    boundary = _id([turn for turn, _ in eligible if turn in batches][:2])
    metadata.update(candidate=True, trigger=pattern, boundary=boundary)
    if any(
        turn not in responded and invocation.get("pos_wink", {}).get("attempted")
        and invocation["pos_wink"].get("boundary") == boundary for turn, invocation in eligible
    ):
        return {**metadata, "suppressed": "UNCONFIRMED_PRIOR_ATTEMPT"}, None
    if prior := suppression(tuple(nudged), step):
        return {**metadata, "suppressed": prior}, None
    if (hard_guard or context.get("report_opportunity") or context.get("stall_feedback")
            or (not verifier and context.get("investigation_feedback"))):
        return {**metadata, "suppressed": "EXISTING_GUIDANCE"}, None
    current = tx.get(case_id)
    instruction = tx.message(case_id, rid).get("instruction") if rid else None
    chinese = bool(search(r"[\u3400-\u9fff]", instruction or current.task.question))
    if verifier:
        text = guidance(pattern, last[0], report="report" in menu, chinese=chinese)
    else:
        text = task_guidance(scoping=role == SCOPING, delegated=bool(rid), chinese=chinese,
                             denied=any(r and r.denied for r in last[0]))
    return metadata, {"guidance": text}
