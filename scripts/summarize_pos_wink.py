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



def _already_visible_without_flag(action):
    result = _result(action)
    return (
        action.get("name") in _READS and action.get("outcome") == "EXECUTED"
        and not result.get("error_code") and not _empty(action)
        and type(result.get("_redelivered")) is not bool
        and result.get("raw_delivery") == "ALREADY_VISIBLE"
    )


def _proven_scope(row, other):
    return bool(
        row["scope"] and other["scope"] and row["execution"] and other["execution"]
        and (row["role"] != "hva" or row["request"]) and _same_scope(row, other)
        and all(
            row[field] is None or other[field] is None or row[field] == other[field]
            for field in ("case_version", "topology_version")
        )
    )


def _completed(row):
    if row["ambiguous_invocation"] or not row["response"]:
        return False
    actions = row["actions"]
    slots = [a.get("ordinal") for a in actions if type(a.get("ordinal")) is int]
    return slots == list(range(len(actions)))


def _raw_key(action):
    key = _read_key(action)
    result = _result(action)
    if key is None or result.get("error_code") or result.get("truncated"):
        return None
    if result.get("window_truncated") or result.get("_selection_end_byte", key[-1]) != key[-1]:
        return None
    if action.get("name") == "read_cli":
        if (result.get("status") != "SUCCEEDED"
                or result.get("cli_status") not in {None, "OUTPUT_PRESENT"}):
            return None
    elif result.get("status") != "OK":
        return None
    return (*key, result.get("_slice_digest"))


def _mixed_key(row):
    """Return an observed batch identity, never an online eligibility judgment."""
    if not _completed(row):
        return None
    tagged = []
    for action in row["actions"]:
        if key := _raw_key(action):
            result = _result(action)
            if result.get("_redelivered") is not True and not _already_visible_without_flag(action):
                return None
            tagged.append(("read", key))
        elif action.get("name") == "load_skill" and action.get("outcome") == "EXECUTED":
            result = _result(action)
            identity = tuple(result.get(k) for k in (
                "skill_id", "section_id", "skill_version", "reference_version", "content_digest",
            ))
            if (result.get("status") != "ALREADY_VISIBLE" or result.get("truncated")
                    or result.get("error_code")
                    or not all(isinstance(identity[i], str) and identity[i] for i in (0, 1, 2, 4))
                    or (identity[3] is not None and not isinstance(identity[3], str))):
                return None
            visible = row["visible_skills"]
            if identity not in visible and list(identity) not in visible:
                return None
            tagged.append(("skill", identity))
        else:
            return None
    return tuple(tagged) if {item[0] for item in tagged} == {"skill", "read"} else None


def _batch_recurrence(row, other, references):
    if not references or not _proven_scope(row, other) or not _completed(other):
        return None
    key = _mixed_key(other)
    if key is None:
        actions = other["actions"]
        if not actions or any(a.get("name") == "load_skill" for a in actions):
            return None
        if not all(map(_read_key, actions)):
            return None
    return key in references


def _score_update(previous, row, seen_score):
    status = row["meta"].get("last_sample")
    if not _proven_scope(row, row):
        return "unknown"
    if not seen_score:
        return "first_score"
    if previous is None or not _completed(previous):
        return "unknown"
    old, new = previous["meta"], row["meta"]
    older_round, next_round = old.get("round"), new.get("round")
    if type(older_round) is int and type(next_round) is int and next_round != older_round + 1:
        return "unknown"
    if type(old.get("valid")) is not int or type(new.get("valid")) is not int:
        return "unknown"
    if status in {"CONFIRMED_IDLE", "CONFIRMED_PROGRESS"}:
        if new["valid"] == old["valid"] + 1:
            return "new_sample"
        if old["valid"] == new["valid"] == 8 and type(next_round) is int:
            return "new_sample"
    if status in {"NEW_MATERIAL", "RESTORED_MATERIAL"} and old["valid"] == new["valid"]:
        return "no_new_sample"
    return "unknown"


def _role_segments(rows):
    previous = {}
    episodes = defaultdict(list)
    for row in rows:
        actor = row["actor"]
        older, serial = previous.get(actor, (None, 0))
        if older is None or not _proven_scope(older, row) or not _completed(older):
            serial += 1
        episodes[actor, serial].append(row)
        previous[actor] = row, serial
    return episodes.values()


def _offline_observations(rows):
    mixed, mixed_gaps, restorations, candidates, deliveries, scores = [], [], [], [], [], []
    for episode in _role_segments(rows):
        actor = episode[0]["actor"]
        label = {"actor": actor, "role": episode[0]["role"], "scope_start": episode[0]["number"]}
        found_candidate = found_delivery = seen_score = False
        previous = None
        last_key, segment = None, None
        recovered = defaultdict(list)
        for row in episode:
            number, meta = row["number"], row["meta"]
            info = {**label, "global_call": number,
                    "trigger_detail": meta.get("trigger_detail") or "unknown"}
            if (not found_candidate and meta.get("candidate") is True
                    and not row["ambiguous_invocation"]):
                candidates.append(info)
                found_candidate = True
            if not found_delivery and row["response"].get("pos_wink_delivered") is True:
                deliveries.append(info)
                found_delivery = True
            if meta.get("h") is not None:
                scores.append({
                    **label, "global_call": number, "last_sample": meta.get("last_sample"),
                    "valid": meta.get("valid"), "update": _score_update(previous, row, seen_score),
                })
                seen_score = True
            previous = row
            proven_scope = _proven_scope(row, row)
            key = _mixed_key(row) if proven_scope else None
            if key is None and any(
                a.get("name") == "load_skill" and _result(a).get("status") == "ALREADY_VISIBLE"
                for a in row["actions"]
            ) and any(
                a.get("name") in _READS and (_result(a).get("_redelivered") is True
                                            or _already_visible_without_flag(a))
                for a in row["actions"]
            ):
                mixed_gaps.append({
                    **label, "global_call": number,
                    "reason": "unknown_scope" if not proven_scope else "unconfirmed_batch",
                })
            if not proven_scope:
                last_key, segment = None, None
                continue
            if key is None:
                last_key, segment = None, None
            elif key != last_key:
                last_key = key
                segment = {**label, "calls": [], "start": number, "end": number, "length": 0,
                           "full": 0, "full_without_flag": 0, "already_visible_without_flag": 0,
                           "unknown": 0}
                mixed.append(segment)
            if segment is not None:
                segment["calls"].append(number)
                segment["end"] = number
                segment["length"] += 1
                segment["full"] += sum(v == "full" for v in row["reread_visibility"])
                segment["full_without_flag"] += sum(
                    v == "full" for v in row["unflagged_visibility"]
                )
                segment["already_visible_without_flag"] += sum(
                    v is not None for v in row["unflagged_visibility"]
                )
                segment["unknown"] += sum(
                    v not in {None, "full", "partial", "absent"}
                    for v in [*row["reread_visibility"], *row["unflagged_visibility"]]
                )
            if _completed(row):
                for action, status in row["observed_rereads"]:
                    if status == "absent" and (window := _raw_key(action)):
                        recovered[window].append(number)
        for visits in recovered.values():
            calls = sorted(set(visits))
            if len(calls) > 1:
                restorations.append({**label, "calls": calls,
                    "gaps_global_calls": [b - a for a, b in zip(calls, calls[1:], strict=False)]})
    return {
        "first_candidates": candidates, "first_deliveries": deliveries,
        "mixed_skill_read_segments": mixed, "mixed_skill_read_unverified_calls": mixed_gaps,
        "repeated_restorations": restorations,
        "score_updates": {"counts": Counter(row["update"] for row in scores), "calls": scores},
    }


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
    out["already_visible_without_flag"] = 0
    out["already_visible_without_flag_visibility"] = dict.fromkeys(
        ("full", "partial", "absent", "unknown"), 0
    )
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
        for status in row["unflagged_visibility"]:
            if status is not None:
                out["already_visible_without_flag"] += 1
                key = status if status in {"full", "partial", "absent"} else "unknown"
                out["already_visible_without_flag_visibility"][key] += 1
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
        combinations = {key for old in older
                        if _proven_scope(row, old) and (key := _mixed_key(old))}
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
                "mixed_skill_read_batch_recurrence": _batch_recurrence(row, other, combinations),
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
                "case_version": (event.get("basis") or {}).get("case"),
                "topology_version": (event.get("basis") or {}).get("topology"),
                "visible_skills": (event.get("basis") or {}).get("visible_skills") or (),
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
        observed = [
            (action, _visible(action, view, sources, row["position"]))
            for action in batch if action.get("name") in _READS
            and _result(action).get("_redelivered") is True
        ]
        row.update(
            response=completed[0] if len(completed) == 1 and not ambiguous else {},
            actions=batch, ambiguous_invocation=ambiguous, ambiguous_response=len(completed) > 1,
            reread_visibility=[value for _, value in observed], observed_rereads=observed,
            unflagged_visibility=[
                _visible(action, view, sources, row["position"])
                for action in batch if _already_visible_without_flag(action)
            ],
        )
        by_role[row["role"]].append(row)
        by_actor[row["actor"] or "unknown"].append(row)
    return {
        "total": _rollup(rows),
        "by_role": {role: _rollup(group) for role, group in by_role.items()},
        "by_actor": {actor: {"role": group[0]["role"], **_rollup(group)}
                     for actor, group in by_actor.items()},
        "after_delivery": _after_delivery(rows, commits),
        "offline_observations": _offline_observations(rows),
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
