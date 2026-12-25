"""Replay archived verifier feedback without calling a model or altering the archive."""

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from anthill.context.feedback import action_identity, window_visible
from anthill.context.pos_wink import receipt, score, short_repeat, suppression


def _connect(path):
    # Do not discard committed WAL entries or let SQLite create sidecar files.
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("immutable replay requires a quiescent database with an empty WAL")
    uri = path.resolve().as_uri()
    if path.drive.startswith("\\\\"):
        uri = "file://///" + uri.removeprefix("file://")
    return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)


def load_archive(run_dir):
    """Verify the result and journal refer to the same case before using either."""
    result_path = run_dir / (run_dir.name + ".json")
    with result_path.open(encoding="utf-8") as handle:
        report = json.load(handle)
    with (run_dir / "public_question.json").open(encoding="utf-8") as handle:
        question = json.load(handle)
    case = report["case_id"]
    if not question.get("scenario_id"):
        raise ValueError("public_question.json has no scenario_id")
    with closing(_connect(run_dir / "state.sqlite3")) as conn:
        found = conn.execute("SELECT case_id FROM cases WHERE case_id = ?", (case,)).fetchone()
        if not found:
            raise ValueError("result case is missing from the state database")
        journal = [
            (seq, json.loads(payload))
            for seq, payload in conn.execute(
                "SELECT sequence, payload FROM diagnosis_events "
                "WHERE case_id = ? ORDER BY sequence",
                (case,),
            )
        ]
        replies = {
            turn: json.loads(reply)
            for turn, reply, finished in conn.execute(
                "SELECT turn, reply, finished FROM model_turns WHERE case_id = ?", (case,)
            )
            if reply and finished
        }
        # Only activate the REQUEST when its send and delivery occur in the prefix.
        recipients = dict(conn.execute(
            "SELECT message_id, receiver FROM messages "
            "WHERE case_id = ? AND primitive = 'REQUEST'",
            (case,),
        ))
    if [event for _, event in journal] != report["diagnosis_trace"]:
        raise ValueError("result trace and the ordered SQLite event journal differ")
    init = next(event for _, event in journal if event["kind"] == "initialized")
    runtime = init.get("runtime", {})
    return journal, replies, recipients, {
        "run": sha256(case.encode()).hexdigest()[:16],
        "scenario_id": question["scenario_id"],
        "commit": runtime.get("commit"),
        "package_sha256": runtime.get("package_sha256"),
        "termination": (report.get("termination") or {}).get("reason_code"),
    }


def _sent_scope(journal, recipients):
    """Build request scope from recorded delivery, not the terminal inbox or graph."""
    actors, active, sent, versions = {}, defaultdict(dict), {}, {}
    outbound = defaultdict(set)
    snapshots = {}
    for seq, event in journal:
        kind, actor = event["kind"], event.get("actor")
        if kind in {"started", "agent_created"} and actor:
            actors[actor] = (event.get("task_id"), event.get("hypothesis_id"))
        if kind == "cognition_committed":
            for h in (event.get("payload") or {}).get("hypotheses", ()):
                if isinstance(h, dict):
                    key = h.get("ref") or h.get("hypothesis_id") or h.get("id")
                    version = h.get("version")
                    if key and version is not None:
                        versions[key.split("@")[0]] = version
        if kind == "sent" and event.get("message_id") in recipients:
            request = event["message_id"]
            _, hypothesis = actors.get(recipients[request], (None, None))
            sent[seq] = request, versions.get(hypothesis)
            outbound[actor].add(request)
        if kind == "delivery":
            for ack in event.get("confirmed", ()):
                state = sent.get(ack)
                if state and recipients[state[0]] == actor:
                    request, bound_version = state
                    active[actor][request] = bound_version
                    previous = snapshots.get(event["turn"])
                    if previous is not None:
                        task, hypothesis, version, _, inflight = previous
                        requests = tuple(k for k, v in active[actor].items() if v == version)
                        if len(active[actor]) != 1:
                            requests = ()
                        snapshots[event["turn"]] = task, hypothesis, version, requests, inflight
        if kind == "closed" and event.get("request_id"):
            for requests in active.values():
                requests.pop(event["request_id"], None)
            for requests in outbound.values():
                requests.discard(event["request_id"])
        if kind == "invoked":
            task, hypothesis = actors.get(actor, (None, None))
            version = versions.get(hypothesis)
            requests = tuple(k for k, v in active[actor].items() if v == version)
            if len(active[actor]) != 1:
                requests = ()
            snapshots[event["turn"]] = task, hypothesis, version, requests, bool(outbound[actor])
    return snapshots


def _turn_indexes(journal):
    turns, dispatches = defaultdict(lambda: defaultdict(list)), []
    for seq, event in journal:
        kind = event["kind"]
        payload = event.get("payload") if kind.startswith("provider_") else None
        turn = payload.get("turn") if isinstance(payload, dict) else event.get("turn")
        if not turn:
            continue
        turns[turn][kind].append((seq, event))
        if kind == "provider_request":
            dispatches.append((seq, payload))
    return turns, dispatches


def _single(events, kind):
    records = events.get(kind, ())
    return records[0][1] if len(records) == 1 else {}


def _action_batch(events, payload, reply):
    calls = reply.get("tool_calls", ())
    actions = sorted(events.get("action", ()), key=lambda pair: pair[1]["ordinal"])
    valid = (
        _single(events, "response").get("outcome") == "ACTIONS"
        and bool(calls)
        and len(actions) == len(calls)
        and all(
            event.get("actor") == payload["actor"]
            and event["ordinal"] == index
            and event["name"] == call.get("function", {}).get("name")
            for index, ((_, event), call) in enumerate(zip(actions, calls, strict=True))
        )
        and not any(event["name"] == "wait" for _, event in actions)
    )
    if not valid:
        return (), (), None
    return tuple(event for _, event in actions), calls, max(seq for seq, _ in actions)


def _receipts(actions, calls, invocation, delivery):
    resident = invocation.get("basis", {}).get("presentation", {}).get("resident", ())
    confirmed = set(delivery.get("raw_spans", ()))
    rows = []
    for event, call in zip(actions, calls, strict=True):
        identity, _ = action_identity(call)
        item = receipt(event, identity=identity)
        result = event.get("result")
        # "Redelivered" alone is insufficient: a previously evicted range or a
        # first verifier view may be useful. Use this exact input's delivered spans.
        if item and item.result[0] == "span":
            old = result.get("_redelivered") is True
            visible = window_visible(result, resident, confirmed)
            item = replace(item, repeat=old and visible)
        rows.append(item)
    return rows


def replay(journal, replies, recipients, metadata):
    """Evaluate committed batches. Retrospective availability is not actual delivery."""
    assignments = _sent_scope(journal, recipients)
    turns, dispatches = _turn_indexes(journal)
    states, last_scope = {}, {}
    counts, shown = Counter(), defaultdict(list)
    by_actor = defaultdict(list)
    rows = []
    raw_action_counts = Counter(
        event.get("actor") for _, event in journal if event["kind"] == "action"
    )
    for call_no, (seq, payload) in enumerate(dispatches, 1):
        actor, turn = payload["actor"], payload["turn"]
        role = payload.get("role")
        events = turns[turn]
        owner = assignments.get(turn, (None, None, None, (), False))
        invoke = _single(events, "invoked")
        received = _single(events, "material_delivered")
        execution = invoke.get("basis", {}).get("execution")
        task, hypothesis, version, requests, inflight = owner
        scope = (actor, task, hypothesis, version, requests, execution)
        if role == "diagnosis.verifier":
            prior_scope = last_scope.get(actor)
            if prior_scope is not None and prior_scope != scope:
                states.pop(prior_scope, None)
            last_scope[actor] = scope
        result = next(
            (event for _, event in events["provider_response"]
             if event["payload"].get("attempt") == payload.get("attempt")),
            None,
        )
        actions, calls, end = _action_batch(events, payload, replies.get(turn, {})) if result else (
            (), (), None
        )
        complete = end is not None
        previous, previous_end = states.get(scope, ([], None))
        new_input = bool(invoke.get("selected"))
        bound = len(requests) == 1 and bool(
            task and hypothesis and version is not None and execution
        )
        # No complete as-of world snapshot/active proposition export in this archive
        # format. Do not turn an empty projection or final state into a fake score.
        pos = score(())
        eligible = role == "diagnosis.verifier" and complete and bound
        receipts = _receipts(actions, calls, invoke, received) if eligible else []
        known = bool(receipts) and all(item is not None for item in receipts)
        candidate = bool(
            eligible and not new_input and not inflight and known and previous_end is not None
            and previous_end < seq and previous and short_repeat(tuple(previous), tuple(receipts))
        )
        if eligible:
            counts[scope] += 1
            states[scope] = (receipts if known and not new_input and not inflight else [], end)
        elif result and role == "diagnosis.verifier":
            # Do not drop an intervening non-action, partial, waiting or ambiguous turn.
            states.pop(scope, None)
        suppress = suppression(tuple(shown[scope]), counts[scope]) if candidate else None
        if candidate and not suppress:
            shown[scope].append(counts[scope])
        if role != "diagnosis.verifier":
            continue
        row = {
            "run": metadata["run"],
            "actor": actor,
            "role": role,
            "call": call_no,
            "event_sequence": seq,
            "attempt": payload.get("attempt"),
            "input_precedence": "new_message" if new_input else "none_recorded",
            "dispatch_status": "response" if result else "no_committed_response",
            "action_count": len(actions) if complete else None,
            "complete_batch": complete,
            "gap": "assigned_hypothesis" if bound else None,
            "gap_precision": "coarse" if bound else "unknown",
            "material_new": _material(actions, receipts),
            "receipt_counts": _receipt_counts(actions, receipts),
            "diagnosis_changed": _diagnosis_change(actions),
            "pos_coverage": "unknown_no_as_of_world_projection",
            "valid_window": pos.valid,
            "p_e": pos.p_e, "p_a": pos.p_a, "s": pos.s, "r": pos.r, "h": pos.h,
            "lag": pos.lag, "pattern": pos.pattern,
            "mode": "historical_replay",
            "candidate": candidate,
            "trigger_reason": "equivalent_read_only_batch" if candidate else None,
            "suppression_reason": _suppression(
                suppress, new_input, inflight, complete, bound, known
            ),
            "attempted": False,
            "delivered": False,
            "historical_followup": None,
            "eligible_future_call": None,
            "next_3_role_calls": 0,
            "outcome": "unknown_no_intervention",
        }
        rows.append(row)
        by_actor[scope].append((end, row))
    for group in by_actor.values():
        for index, (end, row) in enumerate(group):
            if not row["candidate"]:
                continue
            next_rows = [
                later for _, later in group[index + 1:] if later["event_sequence"] > end
            ]
            if not next_rows:
                row["historical_followup"] = "none_after_candidate"
                continue
            row["historical_followup"] = next_rows[0]["call"]
            if (
                not row["suppression_reason"]
                and next_rows[0]["input_precedence"] == "none_recorded"
            ):
                row["eligible_future_call"] = next_rows[0]["call"]
            row["next_3_role_calls"] = sum(r["complete_batch"] for r in next_rows[:3])
    summary = metadata | {
        "model_calls": len(dispatches),
        "events": len(journal),
        "actions": sum(raw_action_counts.values()),
        "verifier_calls": len(rows),
        "calls_by_verifier": dict(Counter(row["actor"] for row in rows)),
        "actions_by_verifier": {a: raw_action_counts[a] for a in {row["actor"] for row in rows}},
        "full_pos_scored": sum(row["valid_window"] >= 8 for row in rows),
        "coarse_gap_calls": sum(row["gap_precision"] == "coarse" for row in rows),
        "candidates": sum(row["candidate"] for row in rows),
        "candidate_calls": [row["call"] for row in rows if row["candidate"]],
        "historical_next_call": sum(row["eligible_future_call"] is not None for row in rows),
        "attempted": 0,
        "delivered": 0,
        "recovery": None,
    }
    return rows, summary


def _suppression(policy, new_input, inflight, complete, bound, known):
    if policy:
        return policy
    if new_input:
        return "new_message"
    if inflight:
        return "outbound_request"
    if not complete:
        return "incomplete_batch"
    if not bound:
        return "assignment_or_version_unknown"
    if not known:
        return "receipt_or_visibility_unknown"
    return None


def _receipt_counts(actions, receipts):
    count = Counter()
    # Ineligible batches have no projected receipts.
    for action, item in zip(actions, receipts, strict=False):
        if item is None:
            count["unknown"] += 1
        elif item.denied:
            count["deterministic_denial"] += 1
        elif item.result[0] == "span":
            flag = (action.get("result") or {}).get("_redelivered")
            count["first_archive_window" if flag is False
                  else "verified_visible_repetition" if item.repeat
                  else "prior_archive_window_not_confirmed_visible" if flag is True
                  else "unknown"] += 1
    return dict(count)


def _material(actions, receipts):
    flags = [
        e["result"].get("_redelivered")
        for e in actions
        if isinstance(e.get("result"), dict) and e["result"].get("observation_id")
        and e["name"] in {"read_cli", "read_observation"} and e["outcome"] == "EXECUTED"
    ]
    if False in flags:
        return True
    if flags and receipts and all(item and (item.repeat or item.denied) for item in receipts):
        return False
    return None


def _diagnosis_change(actions):
    if not actions:
        return None
    if all(a["name"] in {"read_cli", "read_observation", "inspect_evidence"} for a in actions):
        return False
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.out.resolve().is_relative_to(args.run_dir.resolve()):
        parser.error("--out must not be inside the archive")
    if args.out.exists():
        parser.error("--out must be a new directory")
    rows, summary = replay(*load_archive(args.run_dir))
    args.out.mkdir()
    with (args.out / "rounds.jsonl").open("x", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
    with (args.out / "summary.json").open("x", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
        handle.write("\n")


if __name__ == "__main__":
    main()
