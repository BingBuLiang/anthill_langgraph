"""Summarize recorded PoS/Wink behavior across roles, without replaying a model."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

_ROLES = {
    "diagnosis.scoping": "scoping",
    "diagnosis.general": "gda",
    "diagnosis.verifier": "hva",
}
_READS = {"read_cli", "read_observation"}


def _result(action):
    result = action.get("result")
    return result if isinstance(result, dict) else {}


def _unchanged(action):
    return (
        action.get("name") == "record_evidence"
        and action.get("outcome") == "EXECUTED"
        and _result(action).get("status") == "UNCHANGED"
    )


def _recorded(action):
    return (
        action.get("name") == "record_evidence"
        and action.get("outcome") == "EXECUTED"
        and _result(action).get("status") == "RECORDED"
    )


def _read_key(action):
    if action.get("name") not in _READS or action.get("outcome") != "EXECUTED":
        return None
    return _span_key(_result(action), action["name"])


def _span_key(result, name):
    source = (
        result.get("observation_id"), result.get("stream"),
        result.get("_archive_digest") or result.get("archive_revision"),
    )
    start, end = result.get("start_byte"), result.get("end_byte")
    if not all(source) or type(start) is not int or type(end) is not int or not 0 <= start < end:
        return None
    return (name, *source, start, end)



def _empty(action):
    return action.get("name") == "read_cli" and _result(action).get("cli_status") == "EMPTY_OUTPUT"


def _delivery_view(requests, responses, receipts):
    def fingerprint(event):
        attempt, sha = event.get("attempt"), event.get("wire_sha256")
        return (attempt, sha) if type(attempt) is int and isinstance(sha, str) and sha else None

    if len(responses) != 1 or len(receipts) != 1:
        return None
    key = fingerprint(responses[0])
    matches = [r for r in requests if key and fingerprint(r) == key]
    if len(matches) != 1:
        return None
    presentation = matches[0].get("presentation") or {}
    resident, raw = presentation.get("resident"), receipts[0].get("raw_spans")
    if not isinstance(resident, list) or not isinstance(raw, list):
        return None
    if any(not isinstance(pin, str) for pin in raw):
        return None
    origins = defaultdict(set)
    for origin in receipts[0].get("origins", ()):
        if isinstance(origin, (tuple, list)) and len(origin) == 3:
            source_turn, ordinal, pin = origin
            if isinstance(pin, str) and isinstance(source_turn, str) and type(ordinal) is int:
                origins[pin].add((source_turn, ordinal))
    return resident, set(raw), origins


def _visible(action, view, sources, invocation_position):
    key = _read_key(action)
    if key is None or view is None:
        return "missing_action_identity_or_delivery"
    _, obs, stream, version, start, end = key
    resident, raw, origins = view
    clips = []
    for row in resident:
        if not isinstance(row, (tuple, list)) or len(row) != 5:
            return "invalid_resident"
        rid, feed, lo, hi, pin = row
        if rid != obs:
            continue
        if not isinstance(feed, str):
            return "missing_stream"
        if feed != stream:
            continue
        if type(lo) is not int or type(hi) is not int or not 0 <= lo < hi:
            return "invalid_interval"
        if hi <= start or end <= lo:
            continue
        if not isinstance(pin, str) or pin not in raw or len(origins[pin]) != 1:
            return "unconfirmed_span"
        source_turn, ordinal = next(iter(origins[pin]))
        source = sources.get((source_turn, ordinal, pin), ())
        if not source:
            source = sources.get((source_turn, ordinal, None), ())
        if len(source) != 1:
            return "unverified_source_origin"
        position, known = source[0]
        if position >= invocation_position or known[1:4] != (obs, stream, version):
            return "source_conflict_or_future_origin"
        if not (known[-2] <= lo < hi <= known[-1]):
            return "span_outside_source"
        clips.append((max(lo, start), min(hi, end)))
    if not clips:
        return "absent"
    cursor = start
    for lo, hi in sorted(clips):
        if lo > cursor:
            break
        cursor = max(cursor, hi)
    return "full" if cursor == end else "partial"


def _rollup(rows):
    out = dict.fromkeys((
        "calls", "pos_scored", "candidates", "attempted", "delivered", "wink_metadata_missing",
        "score_field_missing", "sample_telemetry_missing", "unchanged_evidence_actions",
        "ambiguous_invocation_rows", "ambiguous_response_rows",
        "unchanged_evidence_batches", "all_unchanged_evidence_batches", "accepted_reports",
    ), 0)
    out["reread"] = dict.fromkeys(
        ("numerator", "denominator", "missing_boolean", "failed", "rejected"), 0
    )
    out["reread_visibility"] = dict.fromkeys(("full", "partial", "absent", "unknown"), 0)
    out["reread_visibility_unknown_reasons"] = Counter()
    out["empty_output_actions"] = out["mixed_empty_output_batches"] = 0
    out["trigger_detail_missing"] = 0
    out["trigger_details"] = {key: Counter() for key in (
        "candidate", "attempted", "prepare_suppressed", "dispatch_suppressed", "delivered",
    )}
    for key in ("windows", "triggers", "prepare_suppressed", "dispatch_suppressed",
                "priority_reasons", "last_samples"):
        out[key] = Counter()
    for row in rows:
        meta, actions, response = row["meta"], row["actions"], row["response"]
        out["calls"] += 1
        out["ambiguous_invocation_rows"] += row["ambiguous_invocation"]
        out["ambiguous_response_rows"] += row["ambiguous_response"]
        out["wink_metadata_missing"] += not bool(meta)
        out["score_field_missing"] += "h" not in meta
        out["sample_telemetry_missing"] += "last_sample" not in meta
        out["pos_scored"] += meta.get("h") is not None
        out["candidates"] += meta.get("candidate") is True
        out["attempted"] += meta.get("attempted") is True
        out["delivered"] += response.get("pos_wink_delivered") is True
        for key, value in (
            ("windows", meta.get("window_kind")), ("triggers", meta.get("trigger")),
            ("prepare_suppressed", meta.get("suppressed")),
            ("dispatch_suppressed", response.get("pos_wink_suppression")),
            ("priority_reasons", meta.get("priority_reason")),
            ("last_samples", meta.get("last_sample")),
        ):
            if isinstance(value, str):
                out[key][value] += 1
        empty = sum(map(_empty, actions))
        out["empty_output_actions"] += empty
        out["mixed_empty_output_batches"] += bool(empty) and any(map(_read_key, actions))
        detail = meta.get("trigger_detail")
        if not isinstance(detail, str):
            out["trigger_detail_missing"] += 1
            detail = "unknown"
        for stage, active in (
            ("candidate", meta.get("candidate") is True),
            ("attempted", meta.get("attempted") is True),
            ("prepare_suppressed", bool(meta.get("suppressed"))),
            ("dispatch_suppressed", bool(response.get("pos_wink_suppression"))),
            ("delivered", response.get("pos_wink_delivered") is True),
        ):
            if active:
                out["trigger_details"][stage][detail] += 1
        for status in row["reread_visibility"]:
            category = status if status in {"full", "partial", "absent"} else "unknown"
            out["reread_visibility"][category] += 1
            if category == "unknown":
                out["reread_visibility_unknown_reasons"][status] += 1
        unchanged = sum(map(_unchanged, actions))
        out["unchanged_evidence_actions"] += unchanged
        out["unchanged_evidence_batches"] += unchanged > 0
        out["all_unchanged_evidence_batches"] += bool(unchanged) and unchanged == len(actions)
        out["accepted_reports"] += sum(
            a.get("name") == "report" and a.get("outcome") == "ACCEPTED" for a in actions
        )
        for action in actions:
            if action.get("name") not in _READS:
                continue
            flag = _result(action).get("_redelivered")
            counts = out["reread"]
            counts["numerator"] += flag is True
            counts["denominator"] += type(flag) is bool
            counts["missing_boolean"] += type(flag) is not bool
            counts["failed"] += action.get("outcome") == "FAILED"
            counts["rejected"] += action.get("outcome") == "REJECTED"
    return out


def _same_scope(first, other):
    return (
        first["task"] == other["task"] and first["role"] == other["role"]
        and first["request"] == other["request"] and first["execution"] == other["execution"]
        and (not first["scope"] or not other["scope"] or first["scope"] == other["scope"])
    )


def _evidence_key(action):
    if not (_unchanged(action) or _recorded(action)):
        return None
    result = _result(action)
    refs = result.get("evidence_refs")
    if not refs or not result.get("observation_id"):
        return None
    return result["observation_id"], tuple(sorted(refs))


def _after_delivery(rows, commits):
    """Inspect the delivered turn plus up to two future turns in the same scope."""
    observations = []
    for i, row in enumerate(rows):
        if row["response"].get("pos_wink_delivered") is not True:
            continue
        mine = [other for other in rows if other["actor"] == row["actor"]]
        older = []
        for other in reversed(mine):
            if other["number"] >= i + 1:
                continue
            if other["ambiguous_invocation"] or not _same_scope(row, other):
                break
            older.append(other)
            if len(older) == 2:
                break
        # Match known receipts from the preceding same-scope batches, not a final graph
        # or reconstructed detector decision.
        references = {value for old in older for a in old["actions"] if (value := _read_key(a))}
        evidence = {value for old in older for a in old["actions"] if (value := _evidence_key(a))}
        window = []
        for other in (item for item in mine if item["number"] >= i + 1):
            if other["ambiguous_invocation"] or not _same_scope(row, other):
                break
            actions = other["actions"]
            reads = [a for a in actions if a.get("name") in _READS]
            flags = [_result(a).get("_redelivered") for a in reads]
            cognition = commits.get(other["turn"], ())
            window.append({
                "global_call": other["number"],
                "response_recorded": bool(other["response"]),
                "matched_reference_reads": sum(_read_key(a) in references for a in reads),
                "empty_output_reads": sum(map(_empty, reads)),
                "unmatchable_reads": sum(_read_key(a) is None for a in reads),
                "first_delivery_read_receipts": sum(flag is False for flag in flags),
                "reads_without_delivery_flag": sum(type(flag) is not bool for flag in flags),
                "recorded_evidence_actions": sum(map(_recorded, actions)),
                "matched_reference_evidence_actions": sum(
                    _evidence_key(a) in evidence for a in actions
                ),
                "cognition_commits": len(cognition),
                "commits_with_hypotheses": sum(
                    bool(event.get("hypotheses")) for event in cognition
                ),
                "accepted_reports": sum(
                    a.get("name") == "report" and a.get("outcome") == "ACCEPTED" for a in actions
                ),
            })
            if not other["response"] or len(window) == 3:
                break
        observations.append({
            "actor": row["actor"], "role": row["role"], "trigger": row["meta"].get("trigger"),
            "reference_reads": len(references), "reference_evidence": len(evidence),
            "scope_metadata_missing": not row["execution"] or row["task"] is None,
            "truncated": len(window) < 3
            or not all(item["response_recorded"] for item in window), "observations": window,
        })
    return observations


def summarize(report):
    """Count only recorded events, keyed by actor and turn; missing fields stay explicit."""
    actors = {}
    responses, actions, commits = (defaultdict(list) for _ in range(3))
    rows = []
    provider_requests, provider_responses, receipts, sources = (defaultdict(list) for _ in range(4))
    for position, event in enumerate(report["diagnosis_trace"]):
        kind, actor, turn = event["kind"], event.get("actor"), event.get("turn")
        if kind in {"agent_created", "started"} and actor:
            actors[actor] = (_ROLES.get(event.get("role"), "unknown"), event.get("task_id"))
        elif kind == "invoked":
            role, task = actors.get(actor, ("unknown", None))
            meta = event.get("pos_wink") or {}
            rows.append({
                "actor": actor, "role": role, "task": task, "turn": turn, "number": len(rows) + 1,
                "meta": meta, "scope": meta.get("scope"), "position": position,
                "request": (event.get("bindings") or {}).get("report"),
                "execution": (event.get("basis") or {}).get("execution"),
            })
        elif kind == "response":
            responses[actor, turn].append(event)
        elif kind == "action":
            actions[actor, turn].append(event)
            if (source := _read_key(event)) and type(event.get("ordinal")) is int:
                sources[turn, event["ordinal"], None].append((position, source))
            elif (event.get("name") == "search_observations"
                    and event.get("outcome") == "EXECUTED" and type(event.get("ordinal")) is int):
                # Search locators alone are not delivered text. Only private raw windows
                # with exact resident pins and their own source versions can corroborate it.
                for window in _result(event).get("_search_windows") or ():
                    if not isinstance(window, dict) or not isinstance(
                        pin := window.get("material_ref"), str
                    ):
                        continue
                    if source := _span_key(window, event["name"]):
                        sources[turn, event["ordinal"], pin].append((position, source))
        elif kind == "material_delivered":
            receipts[actor, turn].append(event)
        elif kind in {"provider_request", "provider_response"}:
            payload = event.get("payload") or {}
            grouped = provider_requests if kind == "provider_request" else provider_responses
            grouped[payload.get("actor"), payload.get("turn")].append(payload)
        elif kind == "cognition_committed" and event.get("changed") is True:
            payload = event.get("payload") or {}
            if invocation := payload.get("invocation"):
                commits[invocation].append(payload)
    by_role, by_actor = defaultdict(list), defaultdict(list)
    invocation_counts = Counter((row["actor"], row["turn"]) for row in rows)
    seen = set()
    for row in rows:
        key = row["actor"], row["turn"]
        ambiguous = invocation_counts[key] > 1
        completed = responses[key]
        batch = actions[key] if key not in seen else []
        seen.add(key)
        view = None if ambiguous else _delivery_view(
            provider_requests[key], provider_responses[key], receipts[key]
        )
        row.update(
            response=completed[0] if len(completed) == 1 and not ambiguous else {},
            actions=batch, ambiguous_invocation=ambiguous, ambiguous_response=len(completed) > 1,
            reread_visibility=[
            _visible(action, view, sources, row["position"])
            for action in batch if action.get("name") in _READS
            and _result(action).get("_redelivered") is True
        ])
        by_role[row["role"]].append(row)
        by_actor[row["actor"] or "unknown"].append(row)
    return {
        "total": _rollup(rows),
        "by_role": {role: _rollup(group) for role, group in by_role.items()},
        "by_actor": {actor: {"role": group[0]["role"], **_rollup(group)}
                     for actor, group in by_actor.items()},
        "after_delivery": _after_delivery(rows, commits),
        "termination": (report.get("termination") or {}).get("reason_code"),
        "case_status": report.get("status"),
        # STOPPED may still carry rendered text; presence is not a completed submission.
        "has_rendered_text": bool(report.get("rendered_answer")),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "reports", nargs="+", type=Path, help="Run directories or main result JSON files"
    )
    summaries = []
    for path in parser.parse_args(argv).reports:
        if path.is_dir():
            path /= path.name + ".json"
        with path.open(encoding="utf-8") as file:
            summary = summarize(json.load(file))
        summaries.append({"run": path.stem, **summary})
    print(json.dumps(summaries, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
