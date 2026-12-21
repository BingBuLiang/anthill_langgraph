"""Presentation boundaries. Only IDs, sequence numbers and ranges survive a restart."""

from dataclasses import asdict
from hashlib import sha256
from json import dumps, loads

from anthill.context.history import historical_item
from anthill.context.ledger import compact_ledger
from anthill.context.working_set_projection import RequestRevision
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.evidence.coverage import range_gaps
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import (
    material_delivered,
    search_hits,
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
    if any(key in state for key in ("exits", "segments", "deferred")):
        return False
    if not all(isinstance(state.get(k), list) for k in ("folded", "compact")):
        return False
    if not isinstance(state.get("pending"), dict):
        return False
    if not all(isinstance(p, str) for p in state["folded"] + state["compact"]):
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
    turns, recorded = set(), []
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
    if sources and (not recorded or recorded[-1][0] in sources):
        return False
    if units is not None and units != recorded:
        return False
    if boundary != last or turns != set(state["folded"]) or len(turns) != len(state["folded"]):
        return False
    if any(not isinstance(pin, str) or not tx.span(case_id, pin) for pin in state["pending"]):
        return False
    return type(state.get("light")) is bool


def checkpoint(tx, case_id, actor):
    """Restore presentation compression and outstanding delivery locators only."""
    state = {
        "version": 2,
        "folded": [],
        "compact": [],
        "light": False,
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
        saved = {"compact": [], "pending": {}, **saved}
        if _valid_boundary(tx, case_id, actor, events[:index], saved, units):
            state, cursor = saved, index + 1
            break
    else:
        if invalid:
            raise ContractViolation("CONTEXT_CHECKPOINT_INVALID")
    for _, row in events[cursor:]:
        if row["kind"] == "delivery":
            for pin, reason in row.get("outstanding", {}).items():
                state["pending"][pin] = reason
        elif row["kind"] == "material_delivered":
            for pin in row.get("raw_spans", ()):
                state["pending"].pop(pin, None)
    return state


def _compact(record, index=()):
    """Only externalize fields with an exact replay path. Keep all failed proposals."""
    actions = []
    for action in record["actions"]:
        value = action.get("result")
        name = action["name"]
        if action["outcome"] == "EXECUTED" and isinstance(value, dict):
            if name == "search_observations" and any(search_hits(action)):
                actions.append(action)
                continue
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
                and ("item_range" in value or "history" in value or "actions" in value)
                and historical_item(value) is None
            ):
                value = {
                    k: v
                    for k, v in value.items()
                    if k
                    in {
                        "target",
                        "ref",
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
    """Expose only the first uncovered UTF-8 range, after recording all displayed bodies."""
    from anthill.host.tools import tool_result

    sources = output.pop("_segment_sources", {})
    outstanding = list(output.get("undelivered", ()))
    if not sources:
        return outstanding

    def update(body):
        if not isinstance(body, dict) or not (pin := body.get("partial_for")):
            return False
        if pin not in sources:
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


def _valid_bodies(after):
    """Bind each detached payload to exactly one displayed action."""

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


def _preserves(before, after, change, candidate):
    """Compression may rearrange a candidate but cannot alter its raw coverage."""
    if _protected(before) != _protected(after):
        return False
    revision = after["source_revision"]
    manifest = revision["presentation"]
    if revision.get("origins") != before["source_revision"]["origins"]:
        return False
    if manifest.get("historical", []) != list(_historical_ranges(after)):
        return False
    if any(manifest.get(k) != before["source_revision"]["presentation"].get(k)
           for k in ("resident", "outstanding", "historical", "ws_protected_before")):
        return False
    if any(before.get(k) != after.get(k)
           for k in ("material_refs", "undelivered", "evidence_bodies")):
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
        return False
    return (sorted(resident, key=repr) == sorted(after.get("resident_material", ()), key=repr)
            and _valid_bodies(after))


def fit_selected(choice, access, render, measure, *, provider_limit=False, cuts=(),
                 initial=None, trigger=None):
    """Fit the frozen upper bound after steps 1–4. Only accepted cuts survive a rebuild."""
    from anthill.context.material_ranges import Ranges, Span
    from anthill.context.working_set import capacity_ranges
    from anthill.context.working_set_projection import Reduction, checked_omissions, deferrable

    unprotected, conditional = capacity_ranges(choice, access)
    removed = checked_omissions(choice, access, cuts)
    view = render(cuts) if initial is None else initial
    cost = measure(view)
    if not (provider_limit or cost.blocked or (trigger or cost).reached(70)):
        return view, cuts, cost
    if unprotected - removed:
        cut = Reduction(5, unprotected - removed, cost, provider_limit, trigger)
        proposed = render((*cuts, cut))
        measured = measure(proposed)
        # The new locator may cost more bytes even as a hard token limit clears.
        # A still-blocked intermediate trial is never submitted.
        if measured.improves(cost, rejected=provider_limit) or (cost.blocked and not provider_limit):
            cuts, view, cost = (*cuts, cut), proposed, measured
            provider_limit = False
        elif provider_limit:
            raise ModelCallFailed("CONTEXT_BLOCKED", code="CONTEXT_BLOCKED", stage="BEFORE_DISPATCH")

    stages = ((6, conditional - removed), (7, deferrable(choice, access) - removed))
    for step, eligible in stages:
        # A token counter can be insensitive to one source, or change only after
        # several cuts. Retry ineffective cuts only if the others did not suffice.
        spans = list(eligible.spans)
        for index, span in enumerate(spans):
            if not cost.blocked and not provider_limit:
                return view, cuts, cost
            # A provider rejection has no numeric threshold. Use a bounded half-window
            # for new reads, or defer an indivisible attachment with a restore target.
            lo, hi = span.start, span.end - 1
            if step == 7:
                projection = view.get("projection", view)
                manifest = projection["source_revision"]["presentation"]
                # Preserve line and evidence identities. Only plain observation
                # windows have a byte continuation; defer indivisible acquisitions.
                oid = span.source.observation_id
                pins = {pin for obs, _, a, b, pin in manifest["resident"]
                        if obs == oid and a < span.end and b > span.start}
                origins = {(turn, ordinal) for turn, ordinal, pin in
                           projection["source_revision"]["origins"] if pin in pins}
                if (not pins or any(pin.startswith("E") for pin in pins)
                        or any((turn, ordinal) in origins and any(search_hits(action))
                               for turn, ordinal, action in _actions(projection))):
                    hi = lo
                elif provider_limit:
                    hi = (span.start + span.end) // 2
            best = None
            while lo <= hi:
                pivot = (lo + hi) // 2
                start = pivot
                while start >= lo:
                    cut = Reduction(step, Ranges([Span(span.source, start, span.end)]),
                                    cost, provider_limit)
                    try:
                        proposed = render((*cuts, cut))
                        break
                    except ContractViolation as error:
                        if str(error) != "ARCHIVE_INVALID_UTF8_RANGE" or start == span.start:
                            raise
                        start -= 1
                else:
                    lo = pivot + 1
                    continue
                measured = measure(proposed)
                if measured.blocked and start == span.start:
                    # Several independent ranges can be needed before a token
                    # counter crosses a threshold. Never submit the intermediate view.
                    best = cut, proposed, measured
                    break
                if measured.blocked or (provider_limit and not measured.improves(cost, rejected=True)):
                    hi = start - 1
                else:
                    best = cut, proposed, measured
                    lo = pivot + 1
            if best is None:
                raise ModelCallFailed("CONTEXT_BLOCKED", code="CONTEXT_BLOCKED", stage="BEFORE_DISPATCH")
            cut, proposed, measured = best
            if (step == 6 and index < len(eligible.spans) - 1 and measured.blocked
                    and not measured.improves(cost)):
                spans.append(span)
                continue
            view, cost = proposed, measured
            cuts = (*cuts, cut)
            provider_limit = False
    if cost.blocked or provider_limit:
        raise ModelCallFailed("CONTEXT_BLOCKED", code="CONTEXT_BLOCKED", stage="BEFORE_DISPATCH")
    return view, cuts, cost


def prepare(tx, case_id, actor, context, project, measure, *, rejected=False):
    """Run in the existing exclusive Case transaction. Never confirm deliveries here."""
    initial = cost = measure(context)
    if not rejected and not cost.reached(70):
        return context
    history = tx.history(case_id, actor)
    original = state = checkpoint(tx, case_id, actor)
    source = context["projection"]["source_revision"]
    journal = list(tx.actor_events(case_id, actor, kinds=("response", "action", "delivery")))
    boundary = journal[-1][0] if journal else 0
    responses = [r["turn"] for _, r in journal if r["kind"] == "response"]
    attempts = 0
    signature = _digest(
        case_id,
        actor,
        [boundary, state, asdict(cost), source],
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
    if not isinstance(source, RequestRevision):
        raise ContractViolation("WORKING_SET_REQUIRED")
    request, cuts = source.request, source.reductions

    def render(candidate, *, reductions=None):
        candidate = {**candidate, "_request": request,
                     "_reductions": cuts if reductions is None else reductions}
        view = project(tx, case_id, actor, history, events=context["events"], state=candidate)
        revision = view["source_revision"]
        if not isinstance(revision, RequestRevision) or revision.request is not request or not revision.matches(view):
            raise ModelCallFailed("CONTEXT_BLOCKED", code="CONTEXT_BLOCKED", stage="BEFORE_DISPATCH")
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
        try:
            proposed = render(candidate)
        except ContractViolation as error:
            if str(error) == "WORKING_SET_BUDGET_BLOCKED":
                return False
            raise
        view = proposed["projection"]
        manifest = view["source_revision"]["presentation"]
        if any(
            manifest.get(k) != candidate[k]
            for k in ("checkpoint_ref", "boundary", "light", "compact")
        ):
            return False
        if manifest.get("folded") != [item["turn"] for item in view.get("history_index", ())]:
            return False
        if not _preserves(context["projection"], view, change, candidate):
            return False
        measured = measure(proposed)
        attempts += 1
        if measured.improves(cost, rejected=rejected):
            state, context, cost = candidate, proposed, measured
            return True
        return False

    if not state["light"] and (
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
    if not target_met() and context["projection"].get("diagnostic_ledger"):
        full = context["projection"]
        if ledger_level:
            # On provider retry, recover the full view before counting omissions again.
            saved_level, ledger_level = ledger_level, 0
            full = render(state)["projection"]
            ledger_level = saved_level
        for level in range(ledger_level + 1, 3):
            candidate = {**context, "projection": compact_ledger(full, level)}
            measured = measure(candidate)
            attempts += 1
            if measured.improves(cost, rejected=rejected):
                ledger_level, context, cost = level, candidate, measured
                if target_met():
                    break

    if not target_met():

        def measure_trial(candidate):
            nonlocal attempts
            attempts += 1
            return measure(candidate)

        try:
            context, cuts, cost = fit_selected(
                request.choice, request.access, lambda trial: render(state, reductions=trial),
                measure_trial, provider_limit=rejected and needs_space(), cuts=cuts, initial=context,
                trigger=initial,
            )
        except ModelCallFailed as error:
            if str(error) != "CONTEXT_BLOCKED":
                raise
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
            pending_materials=sorted(context["projection"]["material_refs"]),
            outstanding=context["projection"]["source_revision"]["presentation"]["outstanding"],
        )
        code = "LLM_INPUT_LIMIT" if rejected else "CONTEXT_BLOCKED"
        raise ModelCallFailed(code, code=code, stage="BEFORE_DISPATCH")
    if state == original:
        if cuts:
            return context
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
