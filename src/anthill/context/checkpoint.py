"""Presentation boundaries. Only IDs, sequence numbers and ranges survive a restart."""

from dataclasses import asdict
from hashlib import sha256
from json import dumps, loads

from anthill.context.history import (
    acquisition,
    historical_item,
    historical_sources,
    historical_views,
)
from anthill.context.ledger import compact_ledger
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES, RawOutputError
from anthill.evidence.sources import outstanding_ranges
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import (
    covered_spans,
    material_delivered,
    projected_results,
    raw_spans,
    source_only_refs,
)
from anthill.topology.versions import topology_version

# Externalize only known, paired results. A new tool stays native until its
# recovery and required fields have been reviewed.
_FOLDABLE = {
    "read_cli",
    "read_observation",
    "search_observations",
    "search_evidence",
    "inspect_evidence",
    "record_evidence",
    "query_topology",
    "record_topology",
    "correct_topology",
    "record_hypotheses",
    "revise_hypothesis",
    "record_claims",
    "update_ledger",
    "list_commands",
    "request",
    "cancel_request",
    "report",
    "handoff",
    "inform",
    "wait",
    "save_diagnosis",
    "finish_diagnosis",
    "load_skill",
    "recall_context",
}


def _digest(case_id, actor, state):
    return sha256(dumps([case_id, actor, state], sort_keys=True).encode()).hexdigest()


def _read_identity(reply, actions):
    """Compare original executions independently of which bodies are resident today."""
    calls = reply.get("tool_calls", ())
    if not calls or len(calls) != len(actions):
        return None
    identity = []
    for i, (call, action) in enumerate(zip(calls, actions, strict=True)):
        result = action.get("result")
        if (action["ordinal"] != i or action["name"] != "read_observation"
                or call["function"]["name"] != action["name"] or action["outcome"] != "EXECUTED"
                or not isinstance(result, dict) or result.get("status") != "OK"
                or not result.get("_redelivered") or not result.get("_archive_digest")
                or result.get("window_truncated") or result.get("continuation")):
            return None
        args = strict_json(call["function"]["arguments"])
        if not (args.get("lines") or args.get("byte_range")):
            return None
        identity.append(({k: v for k, v in args.items() if v is not None},
                         {k: v for k, v in result.items() if k != "reused"}))
    return reply.get("content"), dumps(identity, sort_keys=True)


def _valid_boundary(tx, case_id, actor, events, state, units):
    boundary = state.get("boundary")
    if type(boundary) is not int or boundary < 0:
        return False
    if not all(isinstance(state.get(k), list) for k in ("folded", "compact", "exits", "deferred")):
        return False
    if not isinstance(state.get("segments"), dict) or not isinstance(state.get("pending"), dict):
        return False
    if not all(isinstance(p, str) for p in state["folded"] + state["compact"] + state["exits"]):
        return False
    if not set(state["compact"]) <= set(state["folded"]):
        return False
    sources = state.get("repeated_content_sources", {})
    if (
        not isinstance(sources, dict)
        or (state.get("version") == 3) != bool(sources)
        or not all(isinstance(v, str) for v in sources.values())
        or not sources.keys() <= set(state["folded"])
        or set(sources.values()).intersection(state["folded"])
    ):
        return False
    protected = set(sources.values())
    originals = {}
    turns, ranges, recorded = set(), {}, []
    first_bytes = {}
    last = 0
    for sequence, event in events:
        if event["kind"] in {"response", "action", "delivery"}:
            last = sequence
        if event["kind"] == "delivery":
            if event.get("turn") in protected or event.get("turn") in sources:
                return False
            originals.clear()
        if event["kind"] == "response":
            turn = event["turn"]
            owner, reply, finished = tx.turn(case_id, turn)
            if owner != actor:
                return False
            if finished and reply and (reply.get("content") or reply.get("tool_calls")):
                recorded.append([turn, sequence])
            if turn not in state["folded"] and turn not in protected:
                continue
            if not finished or not reply:
                return False
            actions = tx.actions(case_id, turn)
            if turn in protected or turn in sources:
                if not reply.get("content"):
                    return False
                identity = _read_identity(reply, actions)
                if identity is None:
                    return False
                if turn in protected:
                    originals[turn] = identity
                elif originals.get(sources[turn]) != identity:
                    return False
            if turn in protected:
                continue
            if reply.get("content") and turn not in sources:
                return False
            calls = reply.get("tool_calls", ())
            if (
                not calls
                or len(calls) != len(actions)
                or any(
                    a["ordinal"] != i
                    or a["name"] != calls[i]["function"]["name"]
                    or a["name"] not in _FOLDABLE
                    for i, a in enumerate(actions)
                )
            ):
                return False
            turns.add(turn)
        if event["kind"] == "action" and isinstance(result := event.get("result"), dict):
            if "text" in result and (pin := result.get("material_ref")):
                ranges[pin] = len(result["text"].encode())
                first_bytes[pin] = len(result["text"][:1].encode())
            if result.get("status") == "HISTORICAL_ONLY":
                ranges["historical:" + result["evidence_id"]] = len(result["text"].encode())
    for key, row in historical_sources(events).items():
        ranges[acquisition(*key)] = len(row["text"].encode())
        first_bytes[acquisition(*key)] = len(row["text"][:1].encode())
    if sources and (not recorded or recorded[-1][0] in sources):
        return False
    if units is not None and units != recorded:
        return False
    if boundary != last or turns != set(state["folded"]) or len(turns) != len(state["folded"]):
        return False
    for pin in set(state["exits"]) | state["segments"].keys() | state["pending"].keys():
        if not isinstance(pin, str):
            return False
        if pin.startswith("E") and (span := tx.span(case_id, pin)):
            ranges[pin] = span.end_byte - span.start_byte
        if pin not in ranges:
            return False
        if pin in state["segments"]:
            size = state["segments"][pin]
            if type(size) is not int or not first_bytes.get(pin, 1) <= size < ranges[pin]:
                return False
    for entry in state["deferred"]:
        if type(entry) is int:  # Earlier snapshots deferred a whole message.
            continue
        if not (
            isinstance(entry, list)
            and len(entry) == 2
            and type(entry[0]) is int
            and isinstance(entry[1], str)
            and tx.span(case_id, entry[1])
        ):
            return False
    return type(state.get("light")) is bool


def checkpoint(tx, case_id, actor):
    """A later explicit read/selection opens a new instance at the same coordinates."""
    state = {
        "version": 2,
        "folded": [],
        "compact": [],
        "exits": [],
        "segments": {},
        "light": False,
        "deferred": [],
        "pending": {},
    }
    state["checkpoint_ref"] = _digest(case_id, actor, state)[:24]
    events = list(
        tx.actor_events(
            case_id,
            actor,
            kinds=(
                "context_checkpoint",
                "response",
                "action",
                "material_delivered",
                "delivery",
            ),
        )
    )
    cursor = 0
    invalid = False
    for index in range(len(events) - 1, -1, -1):
        _, row = events[index]
        if row["kind"] != "context_checkpoint":
            continue
        saved = row.get("state")
        invalid = True
        manifest, units = saved, None
        if "before_tokens" in row:
            source = row.get("source_boundary")
            if not isinstance(source, dict) or not isinstance(source.get("units"), list):
                continue
            manifest, units = [saved, source, row.get("input_digest")], source["units"]
        if (
            not isinstance(saved, dict)
            or saved.get("version") not in (2, 3)
            or (saved["version"] == 3 and (
                "before_tokens" not in row or "checkpoint_ref" not in saved
            ))
            or row.get("digest") != _digest(case_id, actor, manifest)
        ):
            continue
        if "checkpoint_ref" in saved and "before_tokens" in row:
            boundary_state = {k: v for k, v in saved.items() if k != "checkpoint_ref"}
            if saved["checkpoint_ref"] != _digest(case_id, actor, boundary_state)[:24]:
                continue
            if not isinstance(saved.get("deferred"), list) or not isinstance(
                source.get("dependencies"), list
            ):
                continue
            if any(
                pair not in source["dependencies"]
                for pair in saved["deferred"]
                if isinstance(pair, list)
            ):
                continue
        saved = {"compact": [], "pending": {}, **saved}
        if _valid_boundary(tx, case_id, actor, events[:index], saved, units):
            state, cursor = saved, index + 1
            break
    else:
        if invalid:
            raise ContractViolation("CONTEXT_CHECKPOINT_INVALID")
    # Translate pre-instance checkpoints once at the read boundary.
    for key, item in reversed(historical_sources(events[:cursor]).items()):
        if "turn" in item:
            continue
        old = "historical:" + item["evidence_id"]
        if old in state["segments"]:
            state["segments"][acquisition(*key)] = state["segments"].pop(old)
        if item["evidence_id"] in state["exits"]:
            state["exits"].remove(item["evidence_id"])
            state["exits"].append(acquisition(*key))
    for _, row in events[cursor:]:
        if row["kind"] == "delivery":
            state["deferred"] = [
                p
                for p in state["deferred"]
                if (p if type(p) is int else p[0]) not in row["confirmed"]
            ]
            for pin, reason in row.get("outstanding", {}).items():
                state["pending"][pin] = reason
        elif row["kind"] == "material_delivered":
            for pin in row.get("raw_spans", ()):
                state["pending"].pop(pin, None)
            restored = set(row.get("resident_evidence", ())) | set(
                row.get("evidence_prefixes", {}).values()
            )
            state["exits"] = [p for p in state["exits"] if p not in restored]
        elif (
            row["kind"] == "action"
            and (state["exits"] or state["segments"])
            and row["outcome"] == "EXECUTED"
        ):
            result = row.get("result")
            if isinstance(result, dict):
                restored = set(result.get("evidence_refs", ()))
                if "text" in result and result.get("material_ref"):
                    restored.add(result["material_ref"])
                if restored:
                    state["exits"] = [p for p in state["exits"] if p not in restored]
                    for pin in restored:
                        state["segments"].pop(pin, None)
    return state


def _compact(record, index=()):
    """Only externalize fields with an exact replay path. Keep all failed proposals."""
    actions = []
    for action in record["actions"]:
        value = action.get("result")
        name = action["name"]
        if action["outcome"] == "EXECUTED" and isinstance(value, dict):
            if name in {"query_topology", "search_observations", "search_evidence"}:
                # Only exact, still visible results of the same tool may be shared.
                origin = next(
                    (
                        [prior["sequence"], i]
                        for prior in index
                        if prior["sequence"] < record["sequence"]
                        for i, item in enumerate(prior["actions"])
                        if item["name"] == name
                        and item.get("result") == value
                        and item["outcome"] == action["outcome"]
                    ),
                    None,
                )
                if origin:
                    actions.append(
                        {**{k: v for k, v in action.items() if k != "result"}, "result_in": origin}
                    )
                    continue
            if name == "list_commands" and "commands" in value:
                value = {**value, "command_count": len(value["commands"])}
                del value["commands"]
            elif (
                name == "recall_context"
                and "item_range" in value
                and historical_item(value) is None
            ):
                value = {
                    k: v
                    for k, v in value.items()
                    if k
                    in {
                        "target",
                        "item_range",
                        "remaining",
                        "next_cursor",
                        "status",
                        "new_knowledge",
                    }
                }
            elif (
                name in {"record_topology", "correct_topology"} and value.get("status") == "UPDATED"
            ):
                args = loads(action["arguments"])
                action = {
                    **action,
                    "arguments": {
                        k: v
                        for k, v in args.items()
                        if k in {"note", "sources", "basis", "purpose", "reason"}
                    },
                }
            action = {**action, "result": value}
        if (
            action["outcome"] in {"EXECUTED", "ACCEPTED"}
            and isinstance(action["arguments"], str)
            and name
            in {
                "record_claims",
                "update_ledger",
                "record_hypotheses",
                "revise_hypothesis",
                "request",
                "report",
                "handoff",
                "inform",
                "save_diagnosis",
                "record_evidence",
                "read_cli",
                "read_observation",
            }
        ):
            action = {**action, "arguments": strict_json(action["arguments"])}
        actions.append(action)
    return {**record, "actions": actions}


def _record(turn, sequence, batch, *, source=None):
    """Return an indivisible public action record and independently resident bodies."""
    reply, *results = batch
    calls = reply.get("tool_calls", ())
    if reply.get("content") and (not source or source[0].get("content") != reply["content"]):
        return None
    if not calls or len(calls) != len(results):
        return None
    actions, bodies = [], []
    for call, result in zip(calls, results, strict=True):
        name = call["function"]["name"]
        if name not in _FOLDABLE or result.get("tool_call_id") != call["id"]:
            return None
        event = loads(result["content"])
        if event.get("name") != name or not event.get("outcome"):
            return None
        value = event.get("result")
        if isinstance(value, dict):
            if name == "load_skill" and "content" in value:
                bodies.append({"action": [sequence, len(actions)], "content": value.pop("content")})
                value["resident_body"] = True
            elif (item := historical_item(value)) is not None:
                body = {k: item.pop(k) for k in ("text", "text_segments") if k in item}
                if body:
                    bodies.append(
                        {"action": [sequence, len(actions)], **body, "current_citation": False}
                    )
                    item["resident_body"] = True
            elif "text" in value or "text_segments" in value:
                if not value.get("material_ref"):
                    return None
                body = {"material_ref": value["material_ref"]}
                for key in ("text", "text_segments"):
                    if key in value:
                        body[key] = value.pop(key)
                value["resident_body"] = True
                bodies.append(body)
            if name == "query_topology":
                for key in ("nodes", "edges"):
                    if key in value:
                        value[key] = [
                            {"id": r["id"], "version": topology_version(r)} for r in value[key]
                        ]
        actions.append({**event, "arguments": call["function"]["arguments"]})
    return {"turn": turn, "sequence": sequence, "actions": actions}, bodies


def _pending_saves(messages, units, notices):
    """Only the latest successful submission of a pending Result still needs a receipt."""
    pending = {row["result_ref"] for row in notices}
    protected = set()
    for turn, _, first, last in reversed(units):
        if not pending:
            break
        for msg in reversed(messages[first + 1 : last]):
            action = loads(msg["content"])
            if (
                action.get("name") == "save_diagnosis"
                and action.get("outcome") == "EXECUTED"
                and action["result"] in pending
            ):
                pending.remove(action["result"])
                protected.add(turn)
    return protected


def _continuation(oid, start, data):
    chunk = data[:MAX_WINDOW_BYTES].decode(errors="ignore")
    return {"observation": oid, "byte_range": [start, start + len(chunk.encode())]}


def _finish_segments(output, coverage):
    """Expose only the first uncovered UTF-8 range, after all bodies have been deduplicated."""
    from anthill.host.tools import tool_result

    sources = output.pop("_segment_sources", {})
    outstanding = list(output.get("undelivered", ()))
    if not sources:
        return outstanding

    def update(body):
        if not isinstance(body, dict) or not (pin := body.get("partial_for")):
            return False
        raw = sources[pin]
        base = body["start_byte"]
        key = body["observation_id"], body.get("stream", "stdout")
        gaps = range_gaps((base, base + len(raw)), coverage.get(key, ()))
        body["remaining_ranges"] = [list(gap) for gap in gaps]
        if gaps:
            a, b = gaps[0]
            body["next_byte"] = a
            body["continuation"] = _continuation(
                key[0], a, raw[a - base : min(b, a + MAX_WINDOW_BYTES) - base]
            )
            outstanding.extend(
                {"ref": pin, "byte_range": list(gap), "reason": "CONTEXT_LIMIT"} for gap in gaps
            )
        return True

    for body in output.get("evidence_bodies", ()):
        update(body)
    for msg in output["native_history"]:
        if msg["role"] == "tool":
            event = loads(msg["content"])
            if update(event.get("result")):
                msg.update(tool_result(msg["tool_call_id"], event))
    return outstanding


def present(output, units, state):
    """Apply one deterministic view to both preparation and SDK revalidation."""
    coverage = output.pop("_coverage")
    outstanding = _finish_segments(output, coverage)
    output.pop("_partial", None)
    output["source_revision"]["units"] = [[t, seq] for t, seq, _, _ in units]
    messages = output["native_history"]
    folded = set(state["folded"])
    sources = state.get("repeated_content_sources", {})
    protected = set(sources.values())
    originals = {}
    kept, index, positions, bodies = [], [], [], []
    pending = _pending_saves(messages, units, output.get("diagnostic_coverage", ()))
    start = 0
    for turn, sequence, first, last in units:
        kept.extend(messages[start:first])
        batch = messages[first:last]
        if turn in protected:
            originals[turn] = batch
        record = None
        if turn in folded and turn not in protected:
            record = _record(turn, sequence, batch, source=originals.get(sources.get(turn)))
        if record and turn not in pending:
            item, resident = record
            index.append(_compact(item, index) if turn in state["compact"] else item)
            bodies.extend(resident)
        else:
            if folded:
                positions.append([sequence, len(kept)])
            kept.extend(batch)
        start = last
    if bodies:
        output["resident_material"] = bodies
    if index:
        output["history_index"] = index
        output["native_positions"] = positions
        output["native_history"] = kept + messages[start:]
    revision = output["source_revision"]
    revision["presentation"] = {
        **output.pop("_history_status", {}),
        "checkpoint_ref": state.get("checkpoint_ref"),
        "boundary": state.get("boundary", 0),
        "folded": [row["turn"] for row in index],
        "compact": state["compact"],
        "exits": state["exits"],
        "light": state["light"],
        "resident": [
            [oid, stream, a, b, pin]
            for (oid, stream), spans in coverage.items()
            for a, b, pin in spans
        ],
        "outstanding": outstanding,
    }
    historical = list(_historical_ranges(output))
    if historical:
        revision["presentation"]["historical"] = historical
    if state["light"]:
        sources = {}
        for row in output.get("observation_summary", ()):
            key = row["device"], row["operation"], row.get("command")
            if key in sources:
                for field in ("device", "operation", "command"):
                    row.pop(field, None)
                row["source_in"] = sources[key]
            else:
                sources[key] = row["observation_id"]
        versions = {}
        for row in output.get("evidence_index", ()):
            version = row["version"]
            if row["collected_at"] == version.get("observed_at", "").replace("Z", "+00:00"):
                row.pop("collected_at")
            key = row["observation_id"], dumps(version, sort_keys=True)
            if key in versions:
                del row["version"]
                row["version_in"] = versions[key]
            else:
                versions[key] = row["version_ref"]
    return output


def _protected(view):
    """Only presentation fields may vary. Reconstruct exact identities before comparison."""
    variable = {
        "source_revision",
        "material_refs",
        "evidence_index",
        "native_history",
        "history_index",
        "native_positions",
        "evidence_bodies",
        "resident_material",
        "undelivered",
    }
    fixed = {key: value for key, value in view.items() if key not in variable}
    if "observation_summary" in fixed:
        sources, rows = {}, []
        for item in fixed["observation_summary"]:
            row = item.copy()
            if "source_in" in row:
                row.update(sources.get(row.pop("source_in"), {}))
            sources[row["observation_id"]] = {
                k: row[k] for k in ("device", "operation", "command") if k in row
            }
            rows.append(row)
        fixed["observation_summary"] = rows
    fixed["pins"] = [pin for pin in view["material_refs"] if not pin.startswith(("window:", "E"))]
    fixed["messages"] = [msg for msg in view["native_history"] if msg["role"] == "user"]
    versions = {}
    for row in view.get("evidence_index", ()):
        version = row.get("version") or versions.get(row.get("version_in"))
        versions[row["version_ref"]] = version
        fixed.setdefault("evidence", []).append(
            {
                **{k: v for k, v in row.items() if k not in {"version_in", "collected_at"}},
                "version": version,
                "collected_at": row.get(
                    "collected_at", (version or {}).get("observed_at", "").replace("Z", "+00:00")
                ),
            }
        )
    return fixed


def _units(view):
    folded = {item["turn"]: item for item in view.get("history_index", ())}
    messages = view["native_history"]
    offset = 0
    for turn, sequence in view["source_revision"]["units"]:
        if turn in folded:
            yield turn, sequence, folded[turn]
            continue
        while offset < len(messages) and messages[offset]["role"] == "user":
            offset += 1
        if offset >= len(messages) or messages[offset]["role"] != "assistant":
            raise ContractViolation("INVALID_NATIVE_HISTORY")
        end = offset + 1 + len(messages[offset].get("tool_calls", ()))
        yield turn, sequence, messages[offset:end]
        offset = end
    if any(m["role"] != "user" for m in messages[offset:]):
        raise ContractViolation("INVALID_NATIVE_HISTORY")


def _actions(view):
    for turn, _, unit in _units(view):
        actions = (
            unit["actions"] if isinstance(unit, dict) else [loads(m["content"]) for m in unit[1:]]
        )
        for ordinal, action in enumerate(actions):
            yield turn, ordinal, action


def _historical_rows(view):
    sequences = dict(view["source_revision"]["units"])
    bodies = {
        tuple(row["action"]): row for row in view.get("resident_material", ()) if "action" in row
    }
    for turn, ordinal, action in _actions(view):
        item = historical_item(action.get("result"))
        if item is None:
            continue
        row = item.copy()
        if row.pop("resident_body", False):
            body = bodies.get((sequences[turn], ordinal), {})
            row.update(
                {k: body[k] for k in ("text", "text_segments", "current_citation") if k in body}
            )
        yield (turn, ordinal), row


def _historical_ranges(view):
    for (turn, ordinal), row in _historical_rows(view):
        pieces = (row,) if "text" in row else row.get("text_segments", ())
        for piece in pieces:
            yield [turn, ordinal, row["evidence_id"], *piece["byte_range"]]


def _origins(view):
    for turn, ordinal, action in _actions(view):
        result = action.get("result")
        if (
            isinstance(result, dict)
            and result.get("material_ref")
            and any(
                k in result
                for k in ("text", "text_segments", "resident_body", "text_in_observation")
            )
        ):
            yield [turn, ordinal, result["material_ref"]]


def _valid_bodies(before, after):
    """Bind each detached payload to exactly one displayed action."""

    def skills(view):
        return [r for r in view.get("resident_material", ()) if "content" in r]

    if skills(before) != skills(after):
        return False
    bodies = iter(after.get("resident_material", ()))
    for item in after.get("history_index", ()):
        for ordinal, action in enumerate(item["actions"]):
            result = action.get("result")
            row = historical_item(result) or result
            if not isinstance(row, dict) or not row.get("resident_body"):
                continue
            body = next(bodies, None)
            if not body:
                return False
            if pin := row.get("material_ref"):
                if body.get("material_ref") != pin:
                    return False
            elif body.get("action") != [item["sequence"], ordinal]:
                return False
            elif (
                row.get("status") == "HISTORICAL_ONLY" and body.get("current_citation") is not False
            ):
                return False
    return next(bodies, None) is None


def _preserves_material(tx, case_id, actor, before, after, change, candidate, journal):
    manifest = after["source_revision"]["presentation"]
    expected = historical_sources(journal)
    keys = dict(_historical_rows(before))
    if not keys.keys() <= expected.keys():
        return False
    rows = {key: expected[key] for key in keys}
    historical_views(rows, candidate)
    if rows != dict(_historical_rows(after)):
        return False
    prior, proposed = projected_results(before), projected_results(after)
    originals, _ = raw_spans(tx, case_id, prior, before["material_refs"])
    pins = {p for p in after["material_refs"] if p.startswith(("window:", "E"))}
    resident_ranges = []
    outstanding = list(after.get("undelivered", ()))
    for row in proposed:
        if not isinstance(row, dict) or row.get("material_ref") not in pins:
            continue
        if row.get("partial_for"):
            outstanding.extend(
                {"ref": row["partial_for"], "byte_range": gap, "reason": "CONTEXT_LIMIT"}
                for gap in row.get("remaining_ranges", ())
            )
        pieces = row.get("text_segments", ())
        if "text" in row:
            pieces = (row,)
        for piece in pieces:
            bounds = piece.get("byte_range") or [row["start_byte"], row["end_byte"]]
            resident_ranges.append(
                [
                    row["observation_id"],
                    row.get("stream", "stdout"),
                    *bounds,
                    row["material_ref"],
                ]
            )
    if sorted(resident_ranges) != sorted(manifest["resident"]) or sorted(
        outstanding, key=repr
    ) != sorted(manifest["outstanding"], key=repr):
        return False

    if not _valid_bodies(before, after):
        return False
    slices = raw_spans(tx, case_id, proposed, pins, expected=originals)
    parts, _ = slices
    if set(covered_spans(tx, case_id, slices, pins)) != pins:
        return False
    # A shortened window has a new pin, but keeps its acquisition and restore target.
    parents = {
        r["material_ref"]: r["partial_for"]
        for r in prior
        if isinstance(r, dict) and r.get("partial_for")
    }
    allowed = set(change.get("exits", ()))
    pending = {}
    for row in after.get("undelivered", ()):
        pin = row["ref"]
        if row.get("inspect_evidence") != {"ref": pin}:
            return False
        pending.setdefault(pin, []).append(tuple(row["byte_range"]))
    for pin, ranges in pending.items():
        span = tx.span(case_id, pin)
        if not span or ranges != outstanding_ranges(tx, case_id, actor, span, parts):
            return False
        allowed.add(pin)
    for row in proposed:
        if not isinstance(row, dict) or not (pin := row.get("partial_for")):
            continue
        if row.get("material_ref") not in pins:
            return False
        if pin.startswith("E"):
            span = tx.span(case_id, pin)
            oid, start, end = span.observation_id, span.start_byte, span.end_byte
        else:
            _, oid, first, last = pin.split(":")
            start, end = int(first), int(last)
        if (
            row["observation_id"] != oid
            or row["start_byte"] != start
            or not start < row["end_byte"] < end
        ):
            return False
        key = oid, row.get("stream", "stdout")
        gaps = range_gaps((start, end), parts.get(key, ()))
        if row.get("remaining_ranges") != [list(gap) for gap in gaps]:
            return False
        if gaps:
            a, b = gaps[0]
            raw = next(
                (
                    ref
                    for ref in tx.observation(case_id, oid).raw_output_refs
                    if ref.stream == key[1]
                ),
                None,
            )
            if not raw:
                return False
            try:
                data = (
                    tx.raw_outputs(case_id)
                    .read_range(raw.digest, raw.captured_bytes, a, min(b, a + MAX_WINDOW_BYTES))
                    .data
                )
            except RawOutputError:
                return False
            if row.get("next_byte") != a or row.get("continuation") != _continuation(oid, a, data):
                return False
        elif "continuation" in row or "next_byte" in row:
            return False
        if pin in change.get("segments", {}):
            allowed.add(pin)
    if any(
        parents.get(pin, pin) not in allowed
        for pin in set(before["material_refs"]) - set(after["material_refs"])
    ):
        return False
    return True


def _preserves(tx, case_id, actor, before, after, change, candidate, journal):
    if _protected(before) != _protected(after):
        return False
    revision = after["source_revision"]
    manifest = revision["presentation"]
    if revision.get("origins") != list(_origins(after)) or manifest.get("historical", []) != list(
        _historical_ranges(after)
    ):
        return False
    material_change = change.keys() & {"exits", "segments", "deferred"}
    if not material_change and any(
        manifest.get(k) != before["source_revision"]["presentation"].get(k)
        for k in ("resident", "outstanding")
    ):
        return False
    if not material_change and any(
        before.get(key) != after.get(key)
        for key in ("material_refs", "undelivered", "evidence_bodies")
    ):
        return False
    if material_change and not _preserves_material(
        tx, case_id, actor, before, after, change, candidate, journal
    ):
        return False
    sources = candidate.get("repeated_content_sources", {})
    originals = {}
    protected = set(sources.values())
    resident = list(before.get("resident_material", ()))
    for (turn, sequence, old), (_, _, new) in zip(_units(before), _units(after), strict=True):
        if turn in protected:
            if not isinstance(new, list) or old[0] != new[0]:
                return False
            originals[turn] = old
        if old == new:
            continue
        if isinstance(new, dict) and isinstance(old, list):
            record = _record(turn, sequence, old, source=originals.get(sources.get(turn)))
            if turn not in change.get("folded", ()) or not record or new != record[0]:
                return False
            resident.extend(record[1])
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            if turn in change.get("compact", ()) and new == _compact(
                old, after.get("history_index", ())
            ):
                continue
            if not material_change:
                return False
            left, right = old["actions"], new["actions"]
        elif (
            isinstance(old, list) and isinstance(new, list) and material_change and old[0] == new[0]
        ):
            left, right = ([loads(m["content"]) for m in batch[1:]] for batch in (old, new))
        else:
            return False
        if len(left) != len(right):
            return False
        for prior, proposed in zip(left, right, strict=True):
            if prior == proposed:
                continue
            a, b = prior.copy(), proposed.copy()
            x, y = a.pop("result", None), b.pop("result", None)
            if isinstance(x, dict) and isinstance(y, dict):
                for field in (
                    "status",
                    "version",
                    "stream",
                    "capture_complete",
                    "coverage",
                    "coverage_domain",
                    "negative_proof",
                    "truncated",
                    "evidence_id",
                ):
                    if x.get(field) != y.get(field):
                        return False
                if a == b and historical_item(x) is not None and historical_item(y) is not None:
                    if x.get("interactions") and {
                        k: v for k, v in x.items() if k != "interactions"
                    } != {k: v for k, v in y.items() if k != "interactions"}:
                        return False
                    continue
                if "restore" in y:
                    original = x.get("partial_for", x.get("material_ref", ""))
                    locator = y["restore"]
                    start, end = locator["byte_range"]
                    if original != f"window:{locator['observation']}:{start}:{end}":
                        return False
            if (
                a != b
                or not isinstance(x, dict)
                or not isinstance(y, dict)
                or not x.get("material_ref")
                or not any(
                    k in y
                    for k in (
                        "restore",
                        "inspect_evidence",
                        "text",
                        "text_segments",
                        "text_in_observation",
                        "material_ref",
                    )
                )
            ):
                return False
    if not material_change:

        def key(body):
            return dumps(body, sort_keys=True)

        if sorted(resident, key=key) != sorted(after.get("resident_material", ()), key=key):
            return False
    return True


def _repeat_plan(view, state, history, repeated_reads, journal):
    """Fold only complete, replaced copies. A mixed turn is never split."""
    manifest = view["source_revision"]["presentation"]
    closed = {
        (t, i) for t, i, _, reason, pending in manifest.get("closed", ())
        if reason == "REPLACED" and not pending
    }
    eligible = closed.intersection(repeated_reads)
    deliveries = {e["turn"] for _, e in journal if e["kind"] == "delivery"}
    raw = {actions[0]["turn"]: (reply, actions) for reply, actions in history if actions}
    sources = state.get("repeated_content_sources", {})
    protected = set(sources.values())
    first, copies = {}, {}
    if not eligible:
        return {}
    latest = view["source_revision"]["units"][-1][0]
    for turn, _, batch in _units(view):
        if (turn == latest or turn in deliveries or not isinstance(batch, list)
                or len(batch) < 2 or any((turn, i) not in eligible for i in range(len(batch) - 1))):
            continue
        identity = _read_identity(*raw[turn])
        if identity is None:
            continue
        # A matching archived read need not have the same current presentation.
        projected = [loads(m["content"]).get("result", {}) for m in batch[1:]]
        if any("text" in r or "text_segments" in r or not r.get("restore") for r in projected):
            continue
        # Cache hits differ from the first read. Keep each action's actual flag in the index.
        for result in projected:
            result.pop("reused", None)
        origin = first.setdefault((identity, dumps(projected, sort_keys=True)), turn)
        if origin != turn and turn not in protected:
            copies[turn] = origin
    if not copies:
        return {}
    folded = set(state["folded"]) | copies.keys()
    change = {"folded": [t for t, _ in view["source_revision"]["units"] if t in folded]}
    links = {t: src for t, src in copies.items() if raw[t][0].get("content")}
    if links:
        change.update(version=3, repeated_content_sources={**sources, **links})
    return change


def prepare(tx, case_id, actor, context, project, measure, *, rejected=False, repeated_reads=()):
    """Run in the existing exclusive Case transaction. Never confirm deliveries here."""
    initial = cost = measure(context)
    if not rejected and not cost.reached(70) and not repeated_reads:
        return context
    history = tx.history(case_id, actor)
    original = state = checkpoint(tx, case_id, actor)
    source = context["projection"]["source_revision"]
    journal = list(tx.actor_events(case_id, actor, kinds=("response", "action", "delivery")))
    boundary = journal[-1][0] if journal else 0
    responses = [r["turn"] for _, r in journal if r["kind"] == "response"]
    plan = {}
    if repeated_reads:
        plan = _repeat_plan(context["projection"], state, history, repeated_reads, journal)
    if not plan and not rejected and not cost.reached(70):
        return context
    attempts = 0
    signature = _digest(
        case_id,
        actor,
        [boundary, state, asdict(cost), source] + ([plan] if plan else []),
    )
    if (
        not rejected
        and not cost.blocked
        and any(
            row["signature"] == signature
            for _, row in tx.actor_events(case_id, actor, kinds=("context_no_gain",))
        )
    ):
        return context

    ledger_level = source.get("presentation", {}).get("ledger_level", 0)

    def render(candidate):
        view = project(tx, case_id, actor, history, events=context["events"], state=candidate)
        view = compact_ledger(view, ledger_level)
        # A candidate may change delivery charges, never the task or source snapshot.
        if any(
            view["source_revision"].get(key) != value
            for key, value in source.items()
            if key not in {"delivery_cost", "origins", "presentation"}
        ):
            raise ContractViolation("MODEL_INPUT_VIEW_CHANGED")
        if view.pop("skill_catalog", None) != context.get("skill_catalog"):
            raise ContractViolation("MODEL_INPUT_SKILLS_CHANGED")
        events = []
        for event in context["events"]:
            event = dict(event)
            if "message" in event:
                event.pop("source_only_refs", None)
                indirect = source_only_refs(
                    event["message"].get("references", ()),
                    material_delivered(tx, case_id, actor) | set(view["material_refs"]),
                )
                if indirect:
                    event["source_only_refs"] = indirect
            events.append(event)
        return {**context, "events": events, "projection": view}

    def trial(**change):
        nonlocal state, context, cost, attempts
        candidate = {**state, **change, "boundary": boundary}
        candidate.pop("checkpoint_ref", None)
        candidate["checkpoint_ref"] = _digest(case_id, actor, candidate)[:24]
        proposed = render(candidate)
        view = proposed["projection"]
        manifest = view["source_revision"]["presentation"]
        if any(
            manifest.get(k) != candidate[k]
            for k in ("checkpoint_ref", "boundary", "light", "exits", "compact")
        ):
            return False
        if manifest.get("folded") != [item["turn"] for item in view.get("history_index", ())]:
            return False
        if not _preserves(
            tx, case_id, actor, context["projection"], view, change, candidate, journal
        ):
            return False
        if change == plan:
            before = context["projection"]
            if any(source.get(k) != view["source_revision"].get(k)
                   for k in ("origins", "delivery_cost")):
                return False
            spans = raw_spans(tx, case_id, projected_results(before), before["material_refs"])
            if spans != raw_spans(tx, case_id, projected_results(view), view["material_refs"]):
                return False
        measured = measure(proposed)
        attempts += 1
        if measured.improves(cost, rejected=rejected):
            state, context, cost = candidate, proposed, measured
            return True
        return False

    if plan:
        trial(**plan)
    pressure = rejected or cost.reached(70)
    if pressure and not state["light"] and (
        context["projection"].get("evidence_index")
        or len(context["projection"].get("observation_summary", ())) > 1
    ):
        trial(light=True)

    def target_met():
        return (
            not cost.blocked
            and cost.tokens * 100 <= cost.work * 55
            and (not rejected or cost != initial)
        )

    def compact_history():
        for item in context["projection"].get("history_index", ()):
            if target_met():
                break
            if (
                item["turn"] not in state["compact"]
                and _compact(item, context["projection"]["history_index"]) != item
            ):
                trial(compact=[*state["compact"], item["turn"]])

    if pressure:
        compact_history()
    if rejected or cost.reached(85):
        protected = set(state.get("repeated_content_sources", {}).values())
        for turn in responses[:-1]:
            if turn in state["folded"] or turn in protected:
                continue
            if target_met():
                break
            trial(folded=[*state["folded"], turn])

        compact_history()

    def needs_space():
        if rejected:
            charges = context["projection"]["source_revision"].get("delivery_cost", {})
            balance = context.get("remaining_budget", {})
            if any(balance.get(k) is not None and v > balance[k] for k, v in charges.items()):
                return True
        return cost.blocked or rejected and cost == initial

    # Prefer dropping ledger detail to evicting resident material. Retry the full
    # authoritative view next turn, even if this turn also folds native history.
    if needs_space() and context["projection"].get("diagnostic_ledger"):
        full = context["projection"]
        if ledger_level:
            # On provider retry, recover the full view before counting omissions again.
            full = project(tx, case_id, actor, history, events=context["events"], state=state)
            full.pop("skill_catalog", None)
        # Try the full review alongside W3's device summary before shortening the review.
        review = any(
            e.get("system", {}).get("kind") == "coverage_review" for e in context["events"]
        )
        for level in range(ledger_level + 1, 5 if review else 4):
            candidate = {**context, "projection": compact_ledger(full, level)}
            measured = measure(candidate)
            attempts += 1
            if measured.improves(cost, rejected=rejected):
                ledger_level, context, cost = level, candidate, measured
                if not needs_space():
                    break

    if needs_space():
        delivered = material_delivered(tx, case_id, actor)
        outstanding = set(context["projection"]["material_refs"]) - delivered
        # Map each shortened receipt back to its original action, even after restart.
        latest, order, instances = set(), {}, {}
        historical = {
            acquisition(turn, ordinal): end - start
            for turn, ordinal, _, start, end in context["projection"]["source_revision"][
                "presentation"
            ].get("historical", ())
        }
        for _, event in journal:
            result = event.get("result")
            if not isinstance(result, dict):
                continue
            pins = list(result.get("evidence_refs", ()))
            if (key := acquisition(event["turn"], event["ordinal"])) in historical:
                pins.append(key)
            if "text" in result and result.get("material_ref"):
                pins.append(result["material_ref"])
                instances[event["turn"], event["ordinal"]] = result["material_ref"]
            for pin in pins:
                order.pop(pin, None)
                order[pin] = pin
                if responses and event["turn"] == responses[-1]:
                    latest.add(pin)
        view = context["projection"]
        for turn, ordinal, visible in view["source_revision"]["origins"]:
            pin = instances.get((turn, ordinal))
            if pin:
                order[pin] = visible
        for body in view.get("evidence_bodies", ()):
            pin = body["material_ref"]
            order[body.get("partial_for", pin)] = pin
        for pin, visible in order.items():
            if not needs_space():
                break
            if pin in latest or pin in state["exits"]:
                continue
            if pin in historical or (visible in view["material_refs"] and visible in delivered):
                trial(exits=[*state["exits"], pin])

        for pin, visible in order.items():
            if not needs_space():
                break
            if pin in historical:
                if pin in state["exits"]:
                    continue
                length = historical[pin]
            elif visible not in context["projection"]["material_refs"]:
                continue
            elif visible.startswith("window:"):
                _, _, start, end = visible.split(":")
                length = int(end) - int(start)
            elif visible.startswith("E"):
                span = tx.span(case_id, visible)
                length = span.end_byte - span.start_byte
            else:
                continue
            while needs_space() and length > 1:
                length //= 2
                trial(segments={**state["segments"], pin: length})

        # An exact window and its Evidence can each restore the other's text.
        # If neither exit alone saved space, try the same delivered bytes together.
        for row in view.get("evidence_index", ()):
            if not needs_space():
                break
            window = window_ref(row["observation_id"], *row["byte_range"])
            pin = row["version_ref"]
            pair = {window, pin}
            if (row["stream"] == "stdout" and pair <= delivered and not pair & latest
                    and pair.issubset(context["projection"]["material_refs"])
                    and all(order.get(ref) == ref for ref in pair)):
                trial(exits=[*state["exits"], window, pin])

    if needs_space() and context["events"] and context["projection"].get("evidence_bodies"):
        dependencies = source.get("dependencies", ())
        # Several removals can be needed to cross a single token-count boundary.
        deferred = state["deferred"]
        for body in reversed(context["projection"]["evidence_bodies"]):
            if not needs_space():
                break
            pin = body.get("partial_for", body["material_ref"])
            if pin not in delivered and any(ref == pin for _, ref in dependencies):
                deferred = [*deferred, *(item for item in dependencies if item[1] == pin)]
                trial(deferred=deferred)

    if needs_space():
        tx.record(
            case_id,
            kind="context_blocked",
            actor=actor,
            attempts=attempts,
            reason_code="LLM_INPUT_LIMIT",
            tokens=cost.tokens,
            request_bytes=cost.size,
            method=cost.method,
            token_limit=cost.hard,
            byte_limit=cost.byte_limit,
            pending_materials=sorted(outstanding),
            outstanding=context["projection"]["source_revision"]["presentation"]["outstanding"],
        )
        code = "LLM_INPUT_LIMIT" if rejected else "CONTEXT_BLOCKED"
        raise ModelCallFailed(code, code=code, stage="BEFORE_DISPATCH")
    if state == original:
        tx.record(
            case_id, kind="context_no_gain", actor=actor, signature=signature, attempts=attempts
        )
    else:
        journal_now = list(
            tx.actor_events(case_id, actor, kinds=("response", "action", "delivery"))
        )
        if journal_now != journal or not _valid_boundary(
            tx, case_id, actor, journal_now, state, source["units"]
        ):
            raise ContractViolation("CONTEXT_CHECKPOINT_INVALID")
        rebuilt = render(state)
        if rebuilt != context or measure(rebuilt) != cost:
            raise ContractViolation("MODEL_INPUT_VIEW_CHANGED")
        snapshot = {k: source[k] for k in ("case", "topology", "execution", "units")}
        snapshot["dependencies"] = source.get("dependencies", [])
        tx.record(
            case_id,
            kind="context_checkpoint",
            actor=actor,
            state=state,
            source_boundary=snapshot,
            before_tokens=initial.tokens,
            before_bytes=initial.size,
            attempts=attempts,
            input_digest=cost.wire_digest,
            digest=_digest(case_id, actor, [state, snapshot, cost.wire_digest]),
            tokens=cost.tokens,
            request_bytes=cost.size,
            method=cost.method,
        )
    return context
