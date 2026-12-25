"""Project existing tool and message history under current delivery permissions."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from re import fullmatch

from pydantic import ValidationError

from anthill.case.records import current_epochs
from anthill.case.tools import public_result_issue
from anthill.context.feedback import protocol_rejection
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.recall import interaction_page, observation_card, turn_refs
from anthill.context.working_set_projection import evidence_locator, fragments, remaining
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.anchors import capture_for, verify_slice, window_ref
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.read_reuse import observation_fresh
from anthill.evidence.search import search_locator_current
from anthill.evidence.sources import evidence_source, inspection_visible, source_is_current, verified_restore
from anthill.host.history import (
    COGNITION_WRITE_EVENTS,
    VERIFIER,
    delivery_receipt,
    material_delivered,
    recipient_message,
    source_only_refs,
)
from anthill.host.policy import authorized_stdout, cli_allowed
from anthill.reasoning.graph import load_task_graph
from anthill.topology.pool import Edge, Node, TopologyPool, content as topology_content
from anthill.topology.query import source_lookup
from anthill.topology.versions import topology_id, topology_rows, topology_version
from anthill.tools.feedback import action_feedback, action_result

_RAW_ACTIONS = OBSERVATION_READ_ACTIONS | {"read_cli", "inspect_evidence"}

# Legacy tool names still interpreted in this module. Each group is removed as
# the named tools migrate to ToolFeedback or registration metadata; the read
# group carries material delivery, exact ranges, body restore and citation
# eligibility, so it moves together with the read tools in M6.
LEGACY_DEPENDENCIES = {
    "material_read_and_restore": (
        "M6: read_cli, read_observation, search_observations, recall_context, "
        "inspect_evidence, list_commands"
    ),
    "evidence_result_fields": "M6: record_evidence, search_evidence, inspect_evidence",
    "cognition_result_fields": "M4: update_hypothesis, update_claim, retract_relation",
    "communication_result_fields": "M7: request; M5: save_diagnosis",
}


def segment(result, limit, sources=None):
    if limit is None:
        return result
    data = result["text"].encode()
    # The acquisition already enforces its own window limit (CLI or explicit read).
    prefix = data[:limit].decode("utf-8", errors="ignore")
    if not prefix:
        return result
    start, end = result["start_byte"], result["end_byte"]
    stop = start + len(prefix.encode())
    if stop == end:
        return result
    if sources is not None:
        sources[result["material_ref"]] = data
    partial = {
        **result, "text": prefix, "end_byte": stop,
        "material_ref": window_ref(result["observation_id"], start, stop),
        "byte_range": [start, stop], "window_truncated": True,
    }
    partial.pop("continuation", None)
    partial.pop("next_byte", None)
    if "lines_read" in result:
        first = result["lines_read"][0]
        partial["lines_read"] = [first, first + prefix.count("\n") - int(prefix.endswith("\n"))]
    partial["partial_for"] = result["material_ref"]
    if "continuation" in result:
        partial["after_window"] = result["continuation"]
    if result["material_ref"].startswith("E"):
        partial["inspect_evidence"] = {"ref": result["material_ref"]}
    return partial


def record_coverage(result, coverage):
    """Track each displayed range without changing the acquisition's text."""
    key = result["observation_id"], result.get("stream", "stdout")
    bounds = result.get("byte_range") or (result["start_byte"], result["end_byte"])
    coverage.setdefault(key, []).append((*bounds, result["material_ref"]))


def unique_text(result, coverage, *, acquisition=None):
    """Only already verified bytes of one immutable Observation and stream can overlap."""
    data = result["text"].encode()
    start, end = result.get("byte_range") or (result["start_byte"], result["end_byte"])
    key = result["observation_id"], result.get("stream", "stdout")
    spans = coverage.setdefault(key, [])
    gaps = range_gaps((start, end), spans)
    if gaps != [(start, end)]:
        result["covered_by"] = [ref for a, b, ref in spans if a < end and b > start]
        result["text_segments"] = [
            {"byte_range": [a, b], "text": data[a-start:b-start].decode()}
            for a, b in gaps
        ]
        del result["text"]
    spans.extend((a, b, acquisition or result["material_ref"]) for a, b in gaps)


def _delivery_ranges(tx, case_id, actor, event, result):
    # Attribute receipts to the exact acquisition, never a later read at the same coordinates.
    start, end = result["start_byte"], result["end_byte"]
    intervals = []
    for _, receipt in tx.actor_events(case_id, actor, kinds=("material_delivered",)):
        for turn, ordinal, pin in receipt.get("origins", ()):
            if (turn, ordinal) == (event["turn"], event["ordinal"]) and pin in receipt["raw_spans"]:
                if pin.startswith("window:"):
                    left, right = map(int, pin.split(":")[2:])
                    intervals.append((max(left, start), min(right, end), pin))
                else:
                    intervals.append((start, end, pin))
    gaps = range_gaps((start, end), intervals)
    if gaps:
        result["delivered_ranges"] = [list(part) for part in range_gaps(
            (start, end), [(a, b, "") for a, b in gaps]
        )]
        result["remaining_ranges"] = [list(part) for part in gaps]


def historical_page(result, turn, ordinal, offset, limit):
    """Keep stale bytes separate from live coverage and citation receipts."""
    start, end = result["byte_range"]
    data = result["text"].encode()
    limit = min(limit, MAX_WINDOW_BYTES)
    if not start <= offset < end:
        return None
    try:
        text = data[offset - start : offset - start + limit].decode()
    except UnicodeDecodeError as error:
        if error.reason != "unexpected end of data" or not error.start:
            return None
        text = data[offset - start : offset - start + error.start].decode()
    stop = offset + len(text.encode())
    page = {**result, "text": text, "byte_range": [offset, stop]}
    page.setdefault("original_range", [start, end])
    if "lines_read" in result:
        lines = result.get("original_lines", result["lines_read"])
        first = result["lines_read"][0] + data.count(b"\n", 0, offset - start)
        page["original_lines"] = lines
        page["lines_read"] = [first, first + text[:-1].count("\n")]
    if stop < end:
        page["recall_context"] = {"ref": f"historical:{turn}:{ordinal}:{stop}"}
    return page


def historical_sources(events):
    """Reconstruct acquisition bounds from the actor's original journal for validation only."""
    originals, rows = {}, {}
    for _, event in events:
        result = event.get("result")
        if event["kind"] != "action" or not isinstance(result, dict):
            continue
        key = event["turn"], event["ordinal"]
        if event["name"] == "inspect_evidence" and result.get("status") == "HISTORICAL_ONLY":
            originals[acquisition(*key)] = _public_action(event)["result"]
            rows[key] = originals[acquisition(*key)].copy()
        elif event["name"] == "recall_context" and "_interaction_page" in result:
            parent, _, offset = result["target"]["ref"].rpartition(":")
            if parent in originals and offset.isdecimal():
                _, turn, ordinal = parent.rsplit(":", 2)
                page = historical_page(originals[parent], turn, ordinal, int(offset), 1600)
                if page:
                    rows[key] = {"turn": turn, "source_ordinal": int(ordinal), **page}
    return rows


def historical_item(result):
    """An inspect result or the single historical slice returned by an explicit restore."""
    if not isinstance(result, dict):
        return None
    if result.get("status") == "HISTORICAL_ONLY":
        return result
    rows = result.get("interactions", ())
    if len(rows) == 1 and rows[0].get("status") == "HISTORICAL_ONLY":
        return rows[0]
    return None


def acquisition(turn, ordinal):
    return f"historical:{turn}:{ordinal}"


def historical_views(rows, state, *, tx, case_id):
    """Keep the latest acquisition of each range. Never mix stale and live coverage."""
    latest = {}
    for key, row in rows.items():
        latest[row["evidence_id"], *row["byte_range"]] = key
    coverage = {}
    for key, row in reversed(rows.items()):
        turn, ordinal = key
        pin = acquisition(turn, ordinal)
        evidence = row["evidence_id"]
        start, end = row["byte_range"]
        source = row.get("turn", turn)
        source_ordinal = row.get("source_ordinal", ordinal)
        if latest[evidence, start, end] != key:
            row.pop("text")
            if source == turn:
                row["inspect_evidence"] = {"ref": evidence}
            if source != turn:
                row["recall_context"] = {"ref": f"historical:{source}:{source_ordinal}:{start}"}
            continue
        span = tx.span(case_id, evidence)
        identity = Source(case_id, span.observation_id, span.blob_digest, span.stream)
        pieces = remaining(state["_allowed_ranges"], coverage, identity, start, end)
        if sum(p.end - p.start for p in pieces.spans) < end - start:
            row.pop("text")
            row["inspect_evidence"] = {"ref": evidence}
            missing = Ranges([Span(identity, start, end)]) - state["_allowed_ranges"]
            offset = missing.spans[0].start if missing else start
            row["recall_context"] = {"ref": f"historical:{source}:{source_ordinal}:{offset}"}
            for body in fragments(tx, pieces):
                row.setdefault("text_segments", []).append({
                    "byte_range": body["byte_range"], "text": body["text"],
                })
                record_coverage(body, coverage)
            continue
        unique_text(row, coverage, acquisition=pin)


def _recall_arguments(call, event):
    if protocol_rejection(event):
        return {}
    raw = call["function"]["arguments"]
    try:
        return strict_json(raw)
    except (ValueError, RecursionError):
        return raw


def _recall_cli(tx, case_id, actor, event, result):
    """Describe confirmed delivery for this acquisition without replaying its text."""
    value = {k: result[k] for k in (
        "status", "cli_status", "observation_id", "error_code", "captured_bytes",
        "truncated", "reused",
    ) if k in result}
    if result.get("raw_delivery") == "ALREADY_VISIBLE":
        _visible_cli_window(value, event["result"])
        return value
    value["output_complete"] = False
    if "text" not in result or not result.get("material_ref"):
        value["guidance"] = (
            "Output delivery was blocked by the archive budget."
            if result.get("raw_delivery") == "ARCHIVE_DELIVERY_BUDGET"
            else "No usable command output was confirmed for this action."
        )
        return value

    _delivery_ranges(tx, case_id, actor, event, result)
    oid, end = result["observation_id"], result["end_byte"]
    delivered = result["remaining_ranges"][0][0] if "remaining_ranges" in result else end
    value["read_observation"] = {"observation": oid, "byte_range": [0, delivered or end]}
    if not delivered:
        value["guidance"] = "Delivery unconfirmed. Use read_observation to retrieve the first page."
        return value
    size = result["captured_bytes"]
    incomplete = result.get("truncated") or event["result"].get("_capture_incomplete")
    value["output_complete"] = not incomplete and delivered == size
    if not value["output_complete"]:
        notice = f"Confirmed delivery of {delivered} of {size} captured bytes for this action."
        if incomplete:
            notice += " The capture itself is incomplete."
        following = end if delivered < end else event["result"].get("_next_window_end_byte")
        if delivered < size and following:
            value["continuation"] = {"observation": oid, "byte_range": [delivered, following]}
            notice += " Pass continuation to read_observation for the next window."
        value["guidance"] = notice
    return value


def _recall_search(event):
    """Use the direct tool's public locators without reattaching archived lines."""
    result = _project_feedback(event)["result"]
    for hit in result["matches"]:
        hit.pop("text", None)
        hit.pop("raw_delivery", None)
    if result["matches"]:
        notice = "Historical matches. Pass matches[].read to read_observation for original text."
        if result["truncated"]:
            notice += " Capture truncated."
        if page := result.get("next_page"):
            notice += f" Use search_observations with page={page} to continue."
        elif not result["search_complete"]:
            notice += " Restart the historical search at page 1."
        result["meaning"] = notice
    return result


def material_sources(tx, case, actor):
    shared = {
        pin for _, entry in tx.actor_events(case, actor, kinds=("material_delivered",))
        for pin in (*entry.get("resident_evidence", ()),
                    *entry.get("evidence_prefixes", {}).values())
    }
    shared.update(pin for _, row in tx.actor_events(case, actor, kinds=("delivery",))
                  for seq, pin in row.get("dependencies", ()) if seq in row["confirmed"])
    return material_delivered(tx, case, actor), shared


def trial_history(tx, case, actor, history, native, choice):
    """Only native pairs, selected material sources and latest feedback can vary."""
    entries = tuple(e for e in read(tx, case, actor, kinds=("response", "delivery"))
                    if e["kind"] == "delivery" or e["turn"] in native)
    observations = {s.source.observation_id for s in choice.selected_ranges.spans}

    def needed(event):
        if event["turn"] in native or event["name"] == "record_evidence":
            return True
        result = event.get("result")
        if not isinstance(result, dict):
            return False
        if event["name"] == "search_observations":
            return any(w["observation_id"] in observations
                       for w in result.get("_search_windows", ()))
        return event["name"] in _RAW_ACTIONS and result.get("observation_id") in observations

    batches = [(reply, batch) for reply, batch in history[:-1] if any(map(needed, batch))]
    return entries, batches + history[-1:]


def _historical_topology(case_id, result):
    """Reconstruct only complete public query rows, without consulting today's graph."""
    if (not {"nodes", "edges", "truncated"} <= set(result)
            or set(result) - {"nodes", "edges", "truncated", "status", "message"}
            or type(result["truncated"]) is not bool
            or not isinstance(result["nodes"], list) or not isinstance(result["edges"], list)):
        return None
    try:
        nodes = [Node.model_validate(row, strict=True) for row in result["nodes"]]
        edges = [Edge.model_validate(row, strict=True) for row in result["edges"]]
        graph = TopologyPool(
            case_id=case_id, nodes={n.id: n for n in nodes}, edges={e.id: e for e in edges},
        )
    except ValidationError:
        # TODO(query_topology): preserve support for extra ID/type endpoints at
        # query generation. History cannot infer it from the current graph.
        return None
    if (len(graph.nodes) != len(nodes) or len(graph.edges) != len(edges)
            or any(row.retracted for row in (*nodes, *edges))):
        return None
    return graph


def history_hooks(*, authorize, resolve, material, catalog, allow_text, decision_source=None):
    """Bind message recall and history rendering to the same disclosure rules."""
    def cli_denial(event):
        if event["name"] == "read_cli":
            return next((detail for detail in event.get("detail", ())
                         if isinstance(detail, dict) and detail.get("stage") == "HOST_ADMISSION"
                         and "allowed_commands" in detail), None)
        return None

    def historical_message(tx, case_id, actor, message):
        if message["receiver"] == actor:
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                return None
        elif message["sender"] != actor:
            return None

        def pin(ref):
            # A citation can remain visible without delivery of the underlying evidence.
            if ref.startswith("E"):
                return material(tx, case_id, ref)
            return resolve(tx, case_id, actor, ref)

        visible = project_message(tx, case_id, message, pin, resolve)
        if any(ref.startswith("E") for ref in visible.get("references", ())):
            received = material_delivered(tx, case_id, actor)
            if indirect := source_only_refs(visible["references"], received):
                visible["source_only_refs"] = indirect
        return visible

    def recalled_message(tx, case_id, actor, ref):
        for event in read(tx, case_id, actor, kinds=("sent", "closed", "delivery")):
            for message in event.get("received", ()):
                if message.get("message_id") == ref:
                    return historical_message(tx, case_id, actor, message)
            if event.get("message_id") == ref and event["message"]["sender"] == actor:
                return historical_message(tx, case_id, actor, event["message"])
        return None

    def message_target(event):
        if event["name"] == "recall_context" and "result" in event:
            target = event["result"]["target"]
            if target["kind"] == "message":
                return target["ref"]
        return None

    def can_replay(tx, case_id, actor, event, structure, lookup=material, *, stale_query=None):
        safe = _feedback_current(event, lookup, tx, case_id, structure, actor, allow_text,
                                 stale_query=stale_query)
        if event["name"] == "list_commands" and "result" in event:
            row = event["result"]
            try:
                safe = set(row["commands"]) <= set(catalog(tx, case_id, actor, row["device"]))
            except DomainError:
                safe = False
        if issue := cli_denial(event):
            task = tx.get(case_id).task
            device = issue["device"]
            safe = safe and (device in task.readable_devices) and (
                cli_allowed(task)
            )
            if safe and issue["allowed_commands"]:
                try:
                    safe = set(issue["allowed_commands"]) <= set(catalog(tx, case_id, actor, device))
                except DomainError:
                    safe = False
        return safe

    def recall_result(tx, case_id, actor, event, structure, value, lookup=material):
        result = event["result"]
        ref = result["target"]["ref"]
        if "_interaction_page" in result:
            refs = {} if ref.startswith("historical:") else turn_refs(tx, case_id, actor)
            rows = interaction(tx, case_id, actor, ref, structure, refs=refs, lookup=lookup)
            return interaction_page(case_id, actor, ref, rows, result["_interaction_page"],
                                    short_ref=refs.get(ref))
        if "observations" in value:
            epochs = current_epochs(tx, case_id)
            value["observations"] = [observation_card(tx.observation(case_id, item["observation_id"]), epochs)
                                     for item in value["observations"]]
        return value

    def interaction(tx, case_id, actor, turn, structure, *, refs=None, lookup=material):
        """Only the actor's own public envelope and reauthorized public outcomes."""
        if decision_source is not None:
            authorized = decision_source(tx, case_id, actor).authorized
            if turn == "history":
                if refs is None:
                    refs = turn_refs(tx, case_id, actor)
                refs = {k: ref for k, ref in refs.items() if k in authorized}
            else:
                origin = turn.split(":")[1] if turn.startswith("historical:") else turn
                if origin not in authorized:
                    raise PermissionDenied("RECALL_UNAVAILABLE")
        if match := fullmatch(r"historical:([^:]+):([0-9]+):([0-9]+)", turn):
            source, ordinal, offset = match.groups()
            for _, action in tx.actor_events(case_id, actor, kinds=("action",)):
                if (action["turn"] != source or str(action["ordinal"]) != ordinal
                        or action["name"] != "inspect_evidence" or action["outcome"] != "EXECUTED"):
                    continue
                result = action["result"]
                if (result.get("status") != "HISTORICAL_ONLY" or not tx.turn(case_id,source)[2]
                        or not can_replay(tx, case_id, actor, action, structure, lookup)):
                    return []
                page = historical_page(_public_action(action)["result"], source,
                                       ordinal, int(offset), 1600)
                return [{"turn":source, **page}] if page else []
            return []
        if refs is None:
            refs = turn_refs(tx, case_id, actor)
        if turn == "history":
            directory = {key: {"ref": short, "actions": []} for key, short in refs.items()}
            selectors = {
                "read_cli": ("device", "command"),
                "search_observations": ("observations", "query", "page"),
                "read_observation": ("observation", "lines", "byte_range"),
            }
            for _, entry in tx.actor_events(case_id, actor, kinds=("action",)):
                key, name = entry["turn"], entry["name"]
                if key not in directory:
                    continue
                action = {k: entry[k] for k in ("name", "outcome")}
                if can_replay(tx, case_id, actor, entry, structure, lookup):
                    result = entry.get("result")
                    if name in selectors:
                        call = tx.turn(case_id, key)[1]["tool_calls"][entry["ordinal"]]
                        args = _recall_arguments(call, entry)
                        if isinstance(args, dict):
                            action.update({k: args[k] for k in selectors[name] if k in args})
                        if isinstance(result, dict):
                            if name == "search_observations" and "page" in result:
                                action["page"] = result["page"]
                            if name == "read_cli" and "observation_id" in result:
                                action["observation_id"] = result["observation_id"]
                    elif isinstance(result, dict):
                        for field in ("observation_id", "material_ref", "message_id", "request_id",
                                      "evidence_refs", "hypotheses", "claims"):
                            if result.get(field):
                                action[field] = result[field]
                directory[key]["actions"].append(action)
            return list(directory.values())
        rows = []
        for event in read(tx, case_id, actor, kinds=("delivery", "response", "action")):
            if event["turn"] != turn:
                continue
            if event["kind"] == "delivery":
                for item in event["received"]:
                    mid = item.get("message_id")
                    if mid and recalled_message(tx, case_id, actor, mid):
                        rows.append({"message_id": mid})
                    elif not mid:
                        rows.append({"system": item})
            elif event["kind"] == "response":
                if not event["finished"]:
                    raise PermissionDenied("RECALL_UNAVAILABLE")
                if content := event["message"].get("content"):
                    rows.append({"assistant": content})
            else:
                args = _recall_arguments(event["call"], event)
                if event["name"] == "recall_context" and isinstance(args, dict):
                    if isinstance(args.get("ref"), str) and args["ref"] in refs:
                        args["ref"] = refs[args["ref"]]
                if (feedback := action_feedback(event)) is not None:
                    if not can_replay(tx, case_id, actor, event, structure, lookup):
                        row = {"name": event["name"], "arguments": args,
                               "status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                    else:
                        row = {"name": event["name"], "arguments": args, **feedback}
                    rows.append(row)
                    continue
                row = {"name": event["name"], "arguments": args, "outcome": event["outcome"]}
                if not can_replay(tx, case_id, actor, event, structure, lookup):
                    row["status"] = "HISTORICAL_SOURCE_UNAVAILABLE"
                else:
                    value = _public_action(event)
                    hidden = {"actor", "kind", "call", "result", "turn", "sequence", "ordinal"}
                    row.update({k: v for k, v in value.items() if k not in hidden})
                    result = value.get("result")
                    if isinstance(result, dict):
                        if event["name"] == "recall_context":
                            result = recall_result(tx, case_id, actor, event, structure, result, lookup)
                            if ref := message_target(event):
                                msg = recalled_message(tx, case_id, actor, ref)
                                result = {**result, "messages": [message_view(msg)]} if msg else None
                            if result is None:
                                result = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        if event["name"] == "read_cli" and event["outcome"] == "EXECUTED":
                            result = _recall_cli(tx, case_id, actor, event, result)
                        elif event["name"] == "search_observations" and "match_locations" in result:
                            result = _recall_search(event)
                        elif "text" in result and event["name"] in _RAW_ACTIONS:
                            # Do not bypass raw access budgets/receipts via historical recall.
                            result.pop("text")
                            if result.get("material_ref"):
                                _delivery_ranges(tx, case_id, actor, event, result)
                            if event["name"] == "inspect_evidence":
                                result["inspect_evidence"] = {"ref": result["evidence_id"]}
                            else:
                                result["read_observation"] = {
                                    "observation": result["observation_id"],
                                    "byte_range": [result["start_byte"], result["end_byte"]],
                                }
                    if result is not None:
                        row["result"] = result
                rows.append(row)
        return rows

    def project_history(tx, case_id, actor, history, structure, *, state):
        from anthill.host.tools import tool_result

        messages, replayed, refs = [], {}, set()
        latest = {(event["turn"], event["ordinal"]) for _, batch in history[-1:] for event in batch}
        # Only complete bodies emitted into this very request justify a shorter result.
        visible_reports = {}
        actions = {(e["turn"], e["ordinal"]): e for _, batch in history for e in batch}
        resident_fields = {
            (e["turn"], e["ordinal"]): tuple(e["resident_fields"])
            for e in actions.values() if e.get("resident_fields")
        }
        selected, units = set(), []
        closed, unavailable, omissions = [], [], []
        for _, batch in history:
            for event in batch:
                if event["name"] == "record_evidence" and event["outcome"] == "EXECUTED":
                    selected.update(event["result"]["evidence_refs"])
        coverage, origins, sources = {}, [], {}
        allowed = state["_allowed_ranges"]
        detached, bounded = [], {}
        lookup = evidence_locator if allow_text else material
        # Reserve only authorized bytes for the newest explicit read. Calls in
        # one turn still share the same input and deduplicate in receipt order.
        native = state.get("_native_turns")
        visible_history = None

        def historical_visible(event):
            nonlocal visible_history
            if event["outcome"] != "EXECUTED":
                return False
            decisions = state["_decisions"]
            turn = event["turn"]
            if turn not in decisions.authorized or not any(
                t.turn == turn and t.ready for t in decisions.history.turns
            ):
                return False
            result = action_result(event)
            graph = _historical_topology(case_id, result)
            if graph is None:
                return False
            if visible_history is None:
                _, visible_history = source_lookup(
                    tx, tx.get(case_id), current_epochs(tx, case_id), allow_text,
                )
            visible = visible_history(graph)
            # Compare every public field against the original, including nested sources
            # and detector hints. Never grant a pin or replace the historical payload.
            return topology_version({
                "nodes": [topology_content(n) for n in visible.nodes.values()],
                "edges": [topology_content(e) for e in visible.edges.values()],
                "truncated": result["truncated"],
            }) == topology_version({k: result[k] for k in ("nodes", "edges", "truncated")})

        available_by_turn = {}
        unclaimed = allowed
        for _, batch in reversed(history):
            reserved = []
            for action in batch:
                turn = action["turn"]
                if native is not None and turn not in native:
                    continue
                available_by_turn[turn] = unclaimed
                result = action.get("result")
                if (not unclaimed or not allow_text or action["name"] not in _RAW_ACTIONS
                        or action["outcome"] != "EXECUTED"
                        or not isinstance(result, dict) or result.get("error_code")
                        or result.get("status") in {"FAILED", "TIMED_OUT", "PERMISSION_DENIED",
                                                    "UNSUPPORTED", "HISTORICAL_ONLY"}
                        or result.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
                        or not result.get("text") or not result.get("material_ref")
                        or turn in state.get("repeated_content_sources", {})):
                    continue
                source = Source(case_id, result["observation_id"], result["_archive_digest"],
                                result["stream"])
                reserved.append(Span(source, result["start_byte"], result["end_byte"]))
            if reserved:
                unclaimed -= Ranges(reserved)

        def attach(pieces, key):
            for body in fragments(tx, pieces):
                detached.append(body)
                record_coverage(body, coverage)
                refs.add(body["material_ref"])
                origins.append([*key, body["material_ref"]])

        def selected_action(event, result, key, *, detached_only=False) -> dict:
            available = allowed if detached_only else available_by_turn[event["turn"]]
            if event["name"] == "search_observations" and result.get("_search_windows"):
                if not allow_text or not search_locator_current(tx, case_id, result):
                    return event
                windows, hidden = [], set()
                for w in result["_search_windows"]:
                    source = Source(case_id, w["observation_id"], w["_archive_digest"], w["stream"])
                    left, right = w["start_byte"], w["end_byte"]
                    pieces = remaining(available, coverage, source, left, right)
                    if (not detached_only
                            and sum(s.end - s.start for s in pieces.spans) == right - left):
                        windows.append(w)
                    else:
                        attach(pieces, key)
                        if not allowed.covers(Ranges([Span(source, left, right)])):
                            hidden.add(w["index"])
                value = {**result, "_search_windows": windows}
                if state.get("_reductions"):
                    value["match_locations"] = [
                        {**loc, "raw_delivery": "CONTEXT_LIMIT"} if i in hidden else loc
                        for i, loc in enumerate(result["match_locations"])
                    ]
                if not windows:
                    value["meaning"] = (
                        "Matching locations only. Restore lines with read_observation."
                    )
                return {**event, "result": value}
            if (event["name"] not in _RAW_ACTIONS or not result.get("material_ref")
                    or not result.get("text")):
                return event
            oid, digest = result["observation_id"], result["_archive_digest"]
            row = tx.observation(case_id, oid)
            if (not allow_text or not authorized_stdout(tx.get(case_id), row)
                    or not row.matches_epochs(current_epochs(tx, case_id))
                    or not observation_fresh(row, datetime.now(UTC))):
                return event  # The normal reauthorization path withholds stale results.
            if not any(r.stream == result["stream"] and r.digest == digest
                       for r in row.raw_output_refs):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            source = Source(case_id, oid, digest, result["stream"])
            left, right = result["start_byte"], result["end_byte"]
            pin = result["material_ref"]
            if pin.startswith("window:") and (
                pin != window_ref(oid, left, right) or source.stream != "stdout"
                or result.get("_source_digest") != sha256(row.model_dump_json().encode()).hexdigest()
            ):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            pieces = remaining(available, coverage, source, left, right)
            if not detached_only and sum(s.end - s.start for s in pieces.spans) == right - left:
                return event
            if (not detached_only and event["name"] in OBSERVATION_READ_ACTIONS and pieces
                    and available.covers(Ranges([Span(source, left, right)]))):
                # Retain the acquisition identity when already verified bytes
                # plus the newly attached pieces cover this whole read.
                value = dict(result)
                unique_text(value, coverage)
                refs.add(pin)
                origins.append([*key, pin])
                return {**event, "result": value}
            if (not detached_only and pin.startswith("window:") and len(pieces.spans) == 1
                    and pieces.spans[0].start == left and any(
                        cut.step == 7 for cut in state.get("_reductions", ()))):
                end = pieces.spans[0].end
                value = segment(result, end - left, sources)
                if value["end_byte"] != end:
                    raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE")
                return {**event, "result": value}
            # A disconnected subset cannot carry a full acquisition receipt.
            value = {k: v for k, v in result.items() if k not in {
                "text", "material_ref", "raw_delivery", "output_complete",
            }}
            value["restore"] = {"observation": oid, "byte_range": [left, right]}
            if pin.startswith("window:"):
                for field in ("observation_id", "start_byte", "end_byte", "byte_range"):
                    value.pop(field, None)
            if pin.startswith("E"):
                _, bound = evidence_source(tx, case_id, pin, verify_archive=False)
                if (bound.observation_id != oid or bound.stream != source.stream
                        or bound.blob_digest != digest
                        or (bound.start_byte, bound.end_byte) != (left, right)
                        or sha256(result["text"].encode()).hexdigest() != bound.slice_digest):
                    raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
                locators.add(pin)
                _delivery_ranges(tx, case_id, actor, event, value)
                value["inspect_evidence"] = {"ref": pin}
            attach(pieces, key)
            return {**event, "result": value}

        locators = set()
        received_messages = []
        historical = {}
        # Private trial inputs have already passed the full pairing check. Repeat
        # that check against the journal at commit and at the transport boundary.
        expected = None
        entries = state.get("_entries")
        if entries is None:
            if native is not None:
                expected = iter(state["_decisions"].history.turns)
            entries = read(tx, case_id, actor, kinds=("delivery", "response"))
        for entry in entries:
            if entry["kind"] == "delivery":
                received = []
                for item in entry["received"]:
                    if "message_id" not in item:
                        received.append({"system": item})
                    elif visible := historical_message(tx, case_id, actor, item):
                        received.append({"message": message_view(visible)})
                        received_messages.append(visible)
                        if visible.get("verdict"):
                            visible_reports[visible["message_id"]] = visible
                if received:
                    content = dumps({"historical_events": received}, ensure_ascii=False)
                    messages.append({"role": "user", "content": content})
                continue
            if expected is not None:
                turn = next(expected, None)
                if (not turn or turn.turn != entry["turn"] or turn.sequence != entry["sequence"]
                        or turn.message != entry["message"] or turn.finished != entry["finished"]
                        or any(actions.get((turn.turn, i)) != action
                               for i, action in enumerate(turn.actions))):
                    raise PermissionDenied("DECISION_HISTORY_CHANGED")
            if not entry["finished"] or (native is not None and entry["turn"] not in native):
                continue
            reply = entry["message"]
            calls = reply.get("tool_calls", ())
            if not calls and not reply.get("content"):
                if native is None:
                    continue
                if not isinstance(reply.get("content"), str):
                    raise ContractViolation("DECISION_INCOMPLETE_TURN")
            first = len(messages)
            messages.append(reply)
            for ordinal, call in enumerate(calls):
                event = actions.get((entry["turn"], ordinal))
                if event is None:
                    if native is not None:
                        raise ContractViolation("DECISION_INCOMPLETE_TURN")
                    value = {"status": "HISTORICAL_OUTCOME_UNAVAILABLE"}
                else:
                    key = entry["turn"], ordinal
                    if (feedback := action_feedback(event)) is not None:
                        safe = can_replay(
                            tx, case_id, actor, event, structure, lookup,
                            stale_query=historical_visible if native is not None else None,
                        )
                        messages.append((call["id"], dict(feedback) if safe else
                                         {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}))
                        if key in latest and safe:
                            replayed[key] = call["id"]
                        continue
                    if issue := protocol_rejection(event):
                        omissions.append({"turn": entry["turn"], "ordinal": ordinal,
                                          "reason": issue["error_type"]})
                    raw = event["name"] in _RAW_ACTIONS
                    result = event.get("result")
                    if isinstance(result, dict):
                        event = selected_action(event, result, key)
                        result = event["result"]
                        bounded[key] = event
                    has_body = raw and isinstance(result, dict) and "text" in result and "material_ref" in result
                    limited = raw and event is not actions[key]
                    safe = limited or can_replay(
                        tx, case_id, actor, event, structure, lookup,
                        stale_query=historical_visible if native is not None else None,
                    )
                    value = _project_feedback(event) if safe else {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                    if (safe and event["name"] == "search_observations"
                            and isinstance(result, dict) and result.get("_search_windows")):
                        for window in result["_search_windows"]:
                            hit = value["result"]["matches"][window["index"]]
                            if hit.get("text") != window["text"]:
                                continue
                            refs.add(window["material_ref"])
                            origins.append([event["turn"], ordinal, window["material_ref"]])
                            record_coverage(window, coverage)
                    if safe and event["name"] == "recall_context" and isinstance(result, dict):
                        page = state.get("_pages", {}).get(key)
                        if page is None:
                            page = recall_result(
                                tx, case_id, actor, event, structure, value["result"], lookup,
                            )
                        if page is None:
                            value = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        else:
                            value = {**value, "result": page}
                    if safe and (ref := message_target(event)):
                        msg = recalled_message(tx, case_id, actor, ref)
                        if msg is None:
                            value = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        elif visible_reports.get(ref) == msg:
                            value = {**value, "result": {**value["result"], "in_historical_events": True}}
                        else:
                            value = {**value, "result": {**value["result"], "messages": [message_view(msg)]}}
                    if (item := historical_item(value.get("result"))) is not None:
                        if "turn" in item:
                            item["source_ordinal"] = int(result["target"]["ref"].rsplit(":", 2)[1])
                        historical[key] = item
                    # Legacy v3 copies were already folded with restore locators.
                    legacy_copy = entry["turn"] in state.get("repeated_content_sources", {})
                    if safe and has_body and not legacy_copy:
                        if event["name"] == "read_cli":
                            _cli_output(value["result"], result)
                        visible = value["result"]["material_ref"]
                        refs.add(visible)
                        origins.append([event["turn"], ordinal, visible])
                        record_coverage(value["result"], coverage)
                    elif safe and has_body:
                        # Strip only after checking the exact archive, version and coordinates.
                        del value["result"]["text"]
                        value["result"].pop("raw_delivery", None)
                        _delivery_ranges(tx, case_id, actor, event, value["result"])
                        reason = "REPLACED"
                        closed.append([*key, result["material_ref"], reason,
                                       value["result"].get("remaining_ranges", [])])
                        if result["material_ref"].startswith("E"):
                            locators.add(result["material_ref"])
                            value["result"]["inspect_evidence"] = {"ref": result["material_ref"]}
                        else:
                            row = tx.observation(case_id, result["observation_id"])
                            value["result"].update(device=row.device, command=row.request.command)
                            value["result"]["restore"] = {
                                "observation": result["observation_id"],
                                "byte_range": [result["start_byte"], result["end_byte"]],
                            }
                            # restore already carries the exact observation and coordinates.
                            for field in ("material_ref", "start_byte", "end_byte",
                                          "byte_range", "observation_id"):
                                value["result"].pop(field, None)
                    if safe and key in latest:
                        replayed[key] = call["id"]
                    if value.get("status") == "HISTORICAL_SOURCE_UNAVAILABLE":
                        if native is not None:
                            raise PermissionDenied("DECISION_ACCESS_CHANGED")
                        unavailable.append([*key, value["status"]])
                    if value.get("status") == "HISTORICAL_SOURCE_UNAVAILABLE" and entry["turn"] in state["folded"]:
                        # Preserve the committed envelope without restoring an unauthorized payload.
                        value.update(name=event["name"], outcome=event["outcome"])
                messages.append((call["id"], {
                    k: val for k, val in value.items()
                    if k not in {"actor", "kind", "ordinal", "turn"}
                }))
            units.append((entry["turn"], entry["sequence"], first, len(messages)))
        if expected is not None and next(expected, None) is not None:
            raise PermissionDenied("DECISION_HISTORY_CHANGED")
        if native is not None:
            # Retained receipts have first claim. Reuse the same archive and authority
            # checks for the remaining slices without an index or a synthetic reply.
            for key, event in reversed(actions.items()):
                result = event.get("result")
                if key[0] not in native and isinstance(result, dict):
                    bounded[key] = selected_action(event, result, key, detached_only=True)
        historical_views(historical, state, tx=tx, case_id=case_id)
        messages = [tool_result(*msg) if isinstance(msg, tuple) else msg for msg in messages]
        topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
        feedback = []
        for _, events in history[-1:]:
            for row in events:
                key = row["turn"], row["ordinal"]
                limited = key in bounded and bounded[key] is not row and row["name"] in _RAW_ACTIONS
                row = bounded.get(key, row)
                if cli_denial(row) and (row["turn"], row["ordinal"]) not in replayed:
                    continue  # Its historical command catalog is no longer authorized.
                if limited or _feedback_current(row, lookup, tx, case_id, structure, actor, allow_text):
                    projected = _project_feedback(row)
                    if row["name"] == "read_cli" and "result" in projected:
                        _cli_output(projected["result"], row["result"])
                    feedback.append(projected)
                elif row["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}:
                    feedback.append({**row, "result": {"status": "ARCHIVE_SOURCE_UNAVAILABLE",
                        "guidance": "The previous result cannot be safely delivered; obtain current evidence."}})
        for event in feedback:
            if event["name"] == "list_commands" and isinstance(result := event.get("result"), dict):
                allowed = catalog(tx, case_id, actor, result["device"])
                if not set(result["commands"]).issubset(allowed):
                    raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
        index = []
        for event in feedback:
            call_id = replayed.get((event["turn"], event["ordinal"]))
            if (payload := action_feedback(event)) is not None:
                row = {
                    "turn": event["turn"], "ordinal": event["ordinal"],
                    "name": event["name"],
                }
                if call_id is None:
                    row.update(payload)
                else:
                    row["native_tool_call_id"] = call_id
                index.append(row)
                continue
            if call_id is None:
                index.append(event)
                continue
            # Surface save and no-change outcomes without copying the tool payload.
            receipt = {
                "turn": event["turn"], "ordinal": event["ordinal"], "name": event["name"],
                "native_tool_call_id": call_id,
            }
            result = event.get("result")
            status = event.get("status")
            if status in {"SAVED", "UNCHANGED"}:
                receipt["status"] = status
            elif isinstance(result, dict):
                status = result.get("status")
                if result.get("raw_delivery") == "ALREADY_VISIBLE":
                    status = "ALREADY_VISIBLE"
                if status in {"ALREADY_VISIBLE", "ALL_OBSERVATION_TEXT_DELIVERED",
                              "REUSED_QUERY", "UNCHANGED"}:
                    receipt["status"] = status
            if event["outcome"] == "REJECTED":
                receipt["reason_code"] = event.get("reason_code", "REJECTED")
            index.append(receipt)
        for event in feedback:
            result = action_result(event)
            if isinstance(result, dict) and "material_ref" in result:
                if not result["material_ref"].startswith(("window:", "E")):
                    refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                refs.update(topology_pins[key] for key in topology_rows(result) if key in topology_pins)
            if event["name"] in COGNITION_WRITE_EVENTS and isinstance(result, dict):
                if event["name"] == "update_claim" and result.get("claims"):
                    ids = load_task_graph(tx, case_id, actor).communication_ids()
                    for pin in result.get("claims", ()):
                        alias, sep, version = pin.partition("@")
                        if alias in ids and sep:
                            refs.add(f"{ids[alias]}@{version}")
                elif event["name"] == "update_hypothesis" and result.get("hypotheses"):
                    ids = load_task_graph(tx, case_id, actor).communication_ids()
                    refs.update(ids.get(row["ref"].partition("@")[0], row["ref"].partition("@")[0])
                                + "@" + row["ref"].partition("@")[2]
                                for row in result.get("hypotheses", ()))
                else:
                    refs.update(pin for key in ("claims", "hypotheses") for pin in result.get(key, ()))
        output = {"native_history": messages, "feedback": index}
        if detached:
            output["evidence_bodies"] = detached
        output["_history_status"] = {k:v for k,v in (
            ("closed", closed), ("unavailable", unavailable), ("argument_omissions", omissions)
        ) if v}
        output["_segment_sources"] = sources
        output["_origins"] = origins
        output["_selected"] = selected
        output["_units"] = units
        output["_coverage"] = coverage
        output["_locators"] = locators
        if resident_fields:
            output["_resident_fields"] = resident_fields
        return output, refs, received_messages

    return project_history, recalled_message, interaction


def _feedback_current(event, material, tx, case_id, structure, actor, allow_text, *, stale_query=None):
    facts = event.get("runtime_facts") or {}
    if (feedback := action_feedback(event)) is not None:
        if event.get("outcome") != "EXECUTED":
            return True
        # A failed query contains only its failure feedback, not topology data.
        if (event["name"] == "query_topology" and feedback.get("status") == "FAILED"
                and set(feedback) <= {"status", "message", "errors"}):
            return True
        if event["name"] != "query_topology" and "selection_version" not in facts:
            return True
        result = action_result(event)
    else:
        result = event.get("result")
    if not isinstance(result, dict):
        return not (event["name"] == "query_topology" and event.get("outcome") == "EXECUTED")
    if event["name"] == "search_evidence":
        return allow_text and all(material(tx, case_id, m["ref"]) == m["ref"]
                                  for m in result["matches"])
    if event["name"] == "record_evidence":
        return allow_text and all(material(tx, case_id, p) == p for p in result["evidence_refs"])
    if event["name"] == "inspect_evidence":
        if result.get("status") == "HISTORICAL_ONLY":
            if material is not evidence_locator:
                return inspection_visible(tx, case_id, actor, result, allow_text)
            # Check the original acquisition now. Only selected pages are read
            # from the archive, and verified independently in validate_candidate.
            pin = result["evidence_id"]
            span = tx.span(case_id, pin)
            if not span or not allow_text or not delivery_receipt(tx, case_id, actor, pin):
                return False
            row = tx.observation(case_id, span.observation_id)
            if (not authorized_stdout(tx.get(case_id), row)
                    or result["observation_id"] != span.observation_id
                    or result["byte_range"] != [span.start_byte, span.end_byte]):
                return False
            verify_slice(row, capture_for(row, span), span, result["text"].encode())
            return True
        return allow_text and verified_restore(tx, case_id, result, material) is not None
    if event["name"] == "query_topology" or "_selection_version" in result or "selection_version" in facts:
        version = facts.get("selection_version", result.get("_selection_version"))
        if version == topology_version(structure):
            return True
        # Only native replay supplies this exception. Latest feedback and recall
        # always require the current version, even for a previously delivered query.
        return (stale_query is not None and event["name"] == "query_topology"
                and isinstance(version, str) and fullmatch(r"[0-9a-f]{64}", version) is not None
                and stale_query(event))
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return allow_text and search_locator_current(tx, case_id, result)
    if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
        return allow_text and verified_restore(tx, case_id, result, material) is not None
    if pin := result.get("material_ref"):
        if pin.startswith("window:"):
            return allow_text
        return material(tx, case_id, pin) == pin
    if "text" in result and "observation_id" in result:
        # Text with no substantive durable source cannot be republished after a later turn.
        return False
    return True


def _public_action(event):
    """Reconstruct authorized public facts without current display hints."""
    if action_feedback(event) is not None:
        return dict(event)
    if event.get("reason_code") == "RCA_CONTESTED_MECHANISM":
        # Native tool history and recall can include both copies of the conflict.
        actor = event["actor"]
        if "detail" in event:
            event = {**event, "detail": [public_result_issue(i, actor) for i in event["detail"]]}
        result = event.get("result")
        if isinstance(result, dict) and "errors" in result:
            errors = [public_result_issue(i, actor) for i in result["errors"]]
            event = {**event, "result": {**result, "errors": errors}}
    if event["outcome"] == "REJECTED" and not event.get("detail"):
        stage = "REFERENCE_VALIDATION" if event["reason_code"] == "REFERENCE_DENIED" else "HOST_ADMISSION"
        return {**event, "stage": stage}
    result = event.get("result")
    if not isinstance(result, dict):
        return event
    # Internal acquisition envelopes never appear in public history.
    hidden = {"blob_digest", "archive_revision", "adapter_calls", "usage_uncertain", "request"}
    value = {
        key: item for key, item in result.items()
        if not key.startswith("_") and key not in hidden and item is not None
    }
    return {**event, "result": value}


def _visible_cli_window(value, source):
    """Preserve both the requested window and its exact UTF-8 successor without its body."""
    notice = "The first window was already visible when requested."
    if not {"observation_id", "end_byte", "captured_bytes"} <= source.keys():
        value["guidance"] = notice
        return
    oid, end = source["observation_id"], source["end_byte"]
    value["restore"] = {"observation": oid, "byte_range": [0, end]}
    incomplete = source.get("truncated") or source.get("_capture_incomplete")
    value["output_complete"] = not incomplete and end == source["captured_bytes"]
    notice += " If no longer visible, pass restore to read_observation."
    if following := source.get("_next_window_end_byte"):
        value["continuation"] = {"observation": oid, "byte_range": [end, following]}
        notice += " Pass continuation to read_observation for the next page."
    value["guidance"] = notice


def _cli_output(value, source):
    """Describe the bytes actually shown, after any context shortening."""
    if (value.get("status") != "SUCCEEDED" or value.get("raw_delivery") != "ATTACHED"
            or "text" not in value or "guidance" in value):
        return
    end, size = value["end_byte"], value["captured_bytes"]
    truncated = source.get("truncated") or source.get("_capture_incomplete")
    value["output_complete"] = not truncated and end == size
    if value["output_complete"]:
        return
    notice = f"Command output is incomplete. Showing {end} of {size} captured bytes."
    if truncated:
        notice += " The capture itself is incomplete."
    if end < size:
        value["next_byte"] = end
        following = source.get("_next_window_end_byte")
        oid = value["observation_id"]
        if end < source["end_byte"]:
            # Recover the hidden part of the first page before advancing.
            if following:
                value["after_window"] = {
                    "observation": oid, "byte_range": [source["end_byte"], following],
                }
            following = source["end_byte"]
        if following:
            value["continuation"] = {"observation": oid, "byte_range": [end, following]}
            notice += " Call read_observation with the continuation arguments for the next page."
            if "after_window" in value:
                notice += " Then use after_window for the following page."
        notice += " Repeating read_cli does not advance the page."
    value["guidance"] = notice


def _project_feedback(event):
    if action_feedback(event) is not None:
        return dict(event)
    if event.get("reused") and event.get("outcome") == "ACCEPTED":
        return {**event, "status": "UNCHANGED"}
    public = _public_action(event)
    result = event.get("result")
    value = public.get("result")
    if not isinstance(value, dict) or event["outcome"] == "REJECTED":
        return public
    for key in ("hypotheses", "claims"):
        if value.get(key) == []:
            del value[key]
    if "evidence_refs" in value and value["evidence_refs"] == []:
        value["message"] = "No new evidence was created."
    if event["name"] == "read_cli" and (
        result.get("status") in {"FAILED", "TIMED_OUT", "PERMISSION_DENIED", "UNSUPPORTED"}
        or result.get("cli_status") in {"COMMAND_ERROR", "EMPTY_OUTPUT"}
    ):
        value["guidance"] = "No reliable output. Use another authorized source. Absence is unproven."
    if event["name"] == "read_cli" and result.get("raw_delivery") == "ARCHIVE_DELIVERY_BUDGET":
        value["guidance"] = "Observation recorded. Text delivery exceeds budget. Do not repeat the command."
    if event["name"] == "read_cli" and result.get("raw_delivery") == "ALREADY_VISIBLE":
        _visible_cli_window(value, result)
    if event["name"] == "search_observations" and "match_locations" in result:
        observation = result["observation_id"]
        value = {
            "status": result["status"], "observation": observation,
            "matching": result["matching"],
            "truncated": result["truncated"], "stream": result["stream"],
            "matches": [{
                "line": row["restore"]["line"],
                "read": {"observation": row["restore"]["observation_id"],
                         "lines": [max(1, row["restore"]["line"] - row["restore"]["before"]),
                                   row["restore"]["line"] + row["restore"]["after"]]},
            } for row in result["match_locations"]],
            "meaning": result["meaning"],
        }
        if "page" in result:
            for key in ("page", "page_size", "has_more", "next_page"):
                value[key] = result[key]
        for match, location in zip(value["matches"], result["match_locations"], strict=True):
            if "raw_delivery" in location:
                match["raw_delivery"] = location["raw_delivery"]
        for window in result.get("_search_windows", ()):
            value["matches"][window["index"]]["text"] = window["text"]
        if result.get("_search_windows"):
            value["meaning"] = (
                "Matching lines are shown with original line numbers. "
                "Use read_observation for surrounding context if needed."
                + (" Capture truncated." if result["truncated"] else "")
                + (" More matching lines. Use next_page as page with the same inputs."
                   if result.get("next_page") else " Search complete.")
            )
        if result.get("next_cursor"):
            value["meaning"] = "Historical search page. Restart at page 1 to browse matching lines."
        if any(m.get("raw_delivery") == "ARCHIVE_DELIVERY_BUDGET" for m in value["matches"]):
            value["meaning"] += " Raw output budget insufficient for some matching lines."
        value["search_complete"] = result.get("search_complete", not result.get("next_cursor"))
        value["ignore_case"] = result.get("ignore_case", False)
        if result.get("_other_sources"):
            del value["observation"]
        if result["status"] == "REUSED_QUERY" and "page" in result:
            value["new_material"] = False
            value["guidance"] = (
                "Same page. Use next_page as page with the same inputs."
                if result.get("next_page") else
                "Same page. No next page in this search. Use existing matches or change the query."
            )
    return {**event, "result": value}


def visible_message(message, resolve):
    """Filter exact pins and withhold associated text when its disclosure cannot be proven."""
    def allowed(ref):
        try:
            return resolve(ref) == ref
        except PermissionDenied:
            return False

    visible = dict(message)
    for field in ("references", "targets"):
        if field in message:
            visible[field] = [pin for pin in message[field] if allowed(pin)]
            if len(visible[field]) != len(message[field]):
                visible[field + "_withheld"] = True
                visible["body_withheld"] = True
    if message.get("hypothesis") and not allowed(message["hypothesis"]):
        visible.pop("hypothesis")
        visible["body_withheld"] = True
    if visible.get("body_withheld"):
        for field in ("reason", "instruction", "note", "coverage", "verdict"):
            visible.pop(field, None)
    return visible


def system_view(tx, case_id, event, *, authorize=None):
    """Keep execution failures in the audit. Only live notices offer a new delegation."""
    if event.get("kind") != "closed" or event.get("outcome") != "FAILED":
        return event
    target = tx.instances(case_id)[event["actor"]]
    if target["capability"] != VERIFIER:
        return event
    notice = {
        "kind": "closed", "request_id": event["request_id"], "outcome": "FAILED",
        "reason_code": "VERIFICATION_UNAVAILABLE",
        "guidance": "Independent verification did not complete. No REPORT was produced. "
                    "The hypothesis remains unverified by this request.",
    }
    if authorize is not None:
        # A fresh request may create a verifier after the previous one terminated.
        caller = tx.message(case_id, event["request_id"])["sender"]
        notice["can_request_again"] = (
            tx.instances(case_id)[caller]["status"] != "DONE"
            and authorize(tx, case_id, caller, "request", VERIFIER)
        )
    return notice


def message_view(message):
    """Only message reference fields contain Host topology pins."""
    return {**message, **{
        field: [topology_id(ref) for ref in message[field]]
        for field in ("references", "targets") if field in message
    }}


def project_message(tx, case_id, message, pin, resolve):
    if not message.get("verdict"):
        return visible_message(message, pin)
    basis = tx.message(case_id, message["message_id"], include_basis=True)["claim_basis"]

    def citation(ref):
        if ref.startswith("claim:"):
            proof = basis.get(ref)
            if not proof or any(not source_is_current(tx, case_id, source) for source in proof["evidence"]):
                return None
            if resolve(tx, case_id, message["sender"], ref) != ref:
                return None
        return pin(ref)

    return visible_message(message, citation)


def read(tx, case_id, actor, *, kinds=None):
    """Read this instance's ordered execution history, not a projection or a transferable grant."""
    inbox = dict(tx.confirmed(case_id, actor))
    for sequence, event in tx.actor_events(case_id, actor, kinds=kinds):
        item = dict(event, sequence=sequence)
        if event["kind"] == "response":
            _, item["message"], item["finished"] = tx.turn(case_id, event["turn"])
        elif event["kind"] == "action":
            _, reply, _ = tx.turn(case_id, event["turn"])
            item["call"] = reply["tool_calls"][event["ordinal"]]
        elif event["kind"] == "delivery":
            received = []
            for seq in event["confirmed"]:
                notice = inbox.get(seq)
                if notice is None:
                    continue
                if "message_id" in notice:
                    msg = recipient_message(tx, case_id, notice["message_id"], at=seq)
                    if msg["receiver"] != actor:
                        continue
                    pins = event["references"].get(str(seq), ())
                    msg = visible_message(msg, lambda ref, pins=pins: ref if ref in pins else None)
                    received.append(msg)
                else:
                    received.append(system_view(tx, case_id, notice))
            item["received"] = received
        elif "message_id" in event:
            item["message"] = tx.message(case_id, event["message_id"])
        yield item
