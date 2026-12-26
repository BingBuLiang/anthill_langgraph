"""Per-instance interaction facts backed by the existing turn, event and message journal."""

import logging
from hashlib import sha256
from json import loads
from typing import NamedTuple

from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import window_ref
from anthill.evidence.capture import is_configuration_source
from anthill.topology.feature_enrichment import confirmed_features
from anthill.topology.versions import entity_ref, topology_version
from anthill.tools.feedback import action_result

GENERAL = "diagnosis.general"
VERIFIER = "diagnosis.verifier"
SCOPING = "diagnosis.scoping"


def material_delivered(tx, case_id, actor):
    """Host-confirmed model input, never a mere tool execution or queued projection."""
    return {
        ref
        for event in tx.diagnosis_events(case_id)
        if event["kind"] == "material_delivered" and event["actor"] == actor
        for ref in event["refs"]
        if not ref.startswith(("E", "window:")) or ref in event.get("raw_spans", ())
    } | {
        pin for _, pins in delivered_messages(tx, case_id, actor) for pin in pins
        if pin.startswith(("claim:", "hyp:", "topology:"))
    }


def source_only_refs(pins, received):
    """Only annotate already visible citations. This confers no authority or receipt."""
    return [pin for pin in pins if pin.startswith("E") and pin not in received]


def delivered_messages(tx, case_id, actor):
    """Actual recipient confirmations paired with the pins visible on that exact delivery."""
    inbox = dict(tx.confirmed(case_id, actor))
    for receipt in tx.diagnosis_events(case_id):
        if receipt["kind"] != "delivery" or receipt["actor"] != actor:
            continue
        for sequence in receipt["confirmed"]:
            event = inbox.get(sequence)
            if event is not None and "message_id" in event:
                yield event["message_id"], receipt["references"].get(str(sequence), ())


# Old journal events remain readable; these sets are never used for tool registration.
CANCEL_EVENTS = frozenset({"cancel_request", "cancel"})
COGNITION_WRITE_TOOLS = frozenset({"update_claim", "retract_relation", "update_hypothesis"})
COGNITION_WRITE_EVENTS = COGNITION_WRITE_TOOLS | {"record_claims", "submit_claims", "propose_hypotheses"}


def search_hits(action):
    """Only matching lines actually present in the model input."""
    if action.get("name") == "search_observations":
        for hit in action.get("result", {}).get("matches", ()):
            if "text" in hit:
                yield hit["read"]["observation"], hit["line"], hit["text"]


def search_index(actions):
    """Resolve delivered lines against this actor's private, metered search windows."""
    index = {}
    for action in actions:
        if action.get("name") != "search_observations":
            continue
        result = action.get("result") or {}
        for window in result.get("_search_windows", ()):
            line = result["match_locations"][window["index"]]["restore"]["line"]
            index[window["observation_id"], line, window["text"]] = window
    return index


def projected_results(projection, searches):
    hits = []
    candidates = [action_result(event) for event in projection.get("feedback", ())]
    for item in projection.get("native_history", ()):
        if item["role"] == "tool":
            action = loads(item["content"])
            candidates.append(action.get("result"))
            hits.extend(search_hits(action))
    candidates.extend(projection.get("evidence_bodies", ()))
    resident = (row for row in projection.get("resident_material", ()) if "material_ref" in row)
    body = next(resident, None)
    for record in projection.get("history_index", ()):
        for action in record["actions"]:
            hits.extend(search_hits(action))
            value = action.get("result")
            if value is None and "outcome" not in action:
                value = action
            if not isinstance(value, dict):
                continue
            if value.get("text_in_observation"):
                candidates.append(value)
            if body and value.get("resident_body") and value.get("material_ref") == body["material_ref"]:
                candidates.append({**value, **body})
                body = next(resident, None)
    if hits:
        index = searches()
        candidates.extend(index[key] for key in hits if key in index)
    return candidates


def _confirmed_material(tx, case_id, actor, projection, materials):
    """Archive only exact delivered topology rows and mark actually present raw text."""
    def searches():
        return search_index(row for _, row in tx.actor_events(case_id, actor, kinds=("action",)))

    candidates = projected_results(projection, searches)
    pending = {ref for ref in materials if ref.startswith("topology:")}
    if pending:
        for row in tx.diagnosis_events(case_id):
            if row["kind"] == "topology_archived":
                pending.difference_update(row["entities"])
    if pending:
        entities = {}
        for view in [projection.get("topology", {}), *candidates]:
            if not isinstance(view, dict):
                continue
            for kind in ("node", "edge"):
                for row in view.get(kind + "s", ()):
                    if not isinstance(row, dict) or not row.get("supports"):
                        continue
                    pin = f"{entity_ref(kind, row['id'])}@{topology_version(row)}"
                    if pin in pending:
                        entities[pin] = row
        if entities:
            tx.record(case_id, kind="topology_archived", entities=entities)
    parts = raw_spans(tx, case_id, candidates, materials)
    return covered_spans(tx, case_id, parts, materials)


def evidence_capture(tx, case_id, pin):
    """Resolve authorized evidence against a budgeted, authenticated capture."""
    # Local import avoids the sources/host.history dependency cycle.
    from anthill.evidence.anchors import capture_for, line_bounds
    from anthill.evidence.sources import _read_capture, evidence_source

    observation, span = evidence_source(tx, case_id, pin)
    raw = capture_for(observation, span)
    data = _read_capture(tx, case_id, raw)
    start, end = line_bounds(raw, data, span.start_line, span.end_line)
    return observation, span, raw, start, end, data[start:end]


def raw_spans(tx, case_id, candidates, materials, *, expected=None):
    # A range may be represented by several non-overlapping, verified wire slices.
    parts, windows = {}, {}
    for result in candidates:
        if not isinstance(result, dict):
            continue
        pin = result.get("material_ref") or result.get("evidence_ref")
        if pin not in materials or not pin.startswith(("window:", "E")):
            continue
        if "text" not in result and "text_segments" not in result:
            continue
        oid = result.get("observation_id")
        key = oid, result.get("stream", "stdout")
        if pin.startswith("window:"):
            start, end = result["start_byte"], result["end_byte"]
            if pin != window_ref(oid, start, end):
                continue
            windows[pin] = key, start, end
        else:
            span = tx.span(case_id, pin)
            if not span or (span.observation_id, span.stream) != key:
                continue
            # Coordinates alone do not authenticate candidate text; covered_spans
            # and projection validation still compare it with verified archive bytes.
            from anthill.evidence.sources import evidence_coordinates

            _, _, _, start, end = evidence_coordinates(tx, case_id, pin)
            if result.get("byte_range") != [start, end]:
                continue
        if isinstance(result.get("text"), str):
            data = result["text"].encode()
            if len(data) == end - start:
                parts.setdefault(key, []).append((start, end, data))
        for piece in result.get("text_segments", ()):
            a, b = piece["byte_range"]
            data = piece["text"].encode()
            if start <= a < b <= end and len(data) == b - a:
                parts.setdefault(key, []).append((a, b, data))

    if expected is not None:
        # Every candidate byte must already occur at these coordinates in the authorized view.
        for key, pieces in parts.items():
            for start, end, data in pieces:
                cursor = start
                for a, b, prior in sorted(expected.get(key, ())):
                    if a <= cursor < b:
                        stop = min(end, b)
                        if prior[cursor-a:stop-a] != data[cursor-start:stop-start]:
                            return {}, {}
                        cursor = stop
                    if cursor == end:
                        break
                if cursor != end:
                    return {}, {}
    return parts, windows


def covered_spans(tx, case_id, slices, materials):
    parts, windows = slices
    def covered(key, start, end, digest=None):
        actual = sha256()
        for a, b, data in sorted(parts.get(key, ())):
            if a > start:
                break
            if b > start:
                actual.update(data[start-a:min(end, b)-a])
                start = min(end, b)
            if start == end:
                return digest is None or actual.hexdigest() == digest
        return False

    spans = {pin for pin, args in windows.items() if covered(*args)}
    for pin in materials:
        if pin.startswith("E") and tx.span(case_id, pin):
            _, span, _, start, end, data = evidence_capture(tx, case_id, pin)
            if covered((span.observation_id, span.stream), start, end, sha256(data).hexdigest()):
                spans.add(pin)
    return sorted(spans)


def raw_span_visible(tx, case_id, actor, pin):
    turn = tx.instances(case_id)[actor]["turn"]
    return turn is not None and any(
        row["kind"] == "material_delivered" and row["turn"] == turn and pin in row.get("raw_spans", ())
        for _, row in tx.actor_events(case_id, actor)
    )


def confirm_delivery(tx, case_id, actor, turn, context, confirmed, materials):
    """Do not turn a selected inbox entry or a projected reference into a receipt."""
    selected = {item["sequence"] for item in context["events"]}
    if not (
        isinstance(confirmed, (list, tuple))
        and all(type(item) is int and item in selected for item in confirmed)
        and isinstance(materials, (list, tuple))
        and all(isinstance(ref, str) and ref in context["projection"].get("material_refs", ())
                for ref in materials)
    ):
        return False
    results = {pin for pin in materials if pin.startswith("R") and pin[1:].isdigit()}
    if results:
        projection = context["projection"]
        notices = {item["result_ref"] for item in projection.get("diagnostic_coverage", ())}
        if not results <= notices:
            return False
        # A notice or ID alone cannot acknowledge a save. Match the latest tool payload
        # even when the same ID was returned again by an idempotent submission.
        from anthill.case.tools import saved_action_ref

        def saves(items):
            return {ref: item for item in items if (ref := saved_action_ref(item))}

        native = projection.get("native_history", ())
        calls = {call["id"]: call["function"]["name"] for msg in native
                 if msg.get("role") == "assistant" for call in msg.get("tool_calls", ())}
        visible = {}
        for msg in native:
            if msg.get("role") != "tool":
                continue
            item = loads(msg["content"])
            if calls.get(msg.get("tool_call_id")) == "save_diagnosis" and item.get("status") in {"SAVED", "UNCHANGED"}:
                visible[item.get("result_ref")] = item
            else:
                visible.update(saves((item,)))
        visible.update(saves(projection.get("feedback", ())))
        saved = saves(row for _, row in tx.actor_events(case_id, actor, kinds=("action",)))
        for ref in results:
            if ref not in saved or ref not in visible:
                return False
            if "feedback" in saved[ref]:
                if any(visible[ref].get(key) != value for key, value in saved[ref]["feedback"].items()):
                    return False
            elif any(visible[ref].get(key) != value for key, value in saved[ref].items()
                     if key not in {"actor", "kind", "ordinal", "turn"}):
                return False
    receipts = [e["sequence"] for e in context["events"] if e["sequence"] in confirmed]
    tx.confirm(case_id, actor, turn, receipts)
    if selected:
        references = {
            str(e["sequence"]): (
                [] if e["message"].get("body_withheld") and e["message"]["primitive"] == "REPORT" else [
                    *e["message"].get("references", ()), *e["message"].get("targets", ()),
                    *([e["message"]["hypothesis"]] if e["message"].get("hypothesis") else []),
                ]
            ) for e in context["events"]
            if e["sequence"] in receipts and "message" in e
        }
        revision = context["projection"].get("source_revision", {})
        dependencies = [[seq, pin] for seq, pin in revision.get("dependencies", ()) if seq in receipts]
        required = {pin for _, pin in dependencies}
        outstanding = {row["ref"]: row["reason"]
                       for row in revision.get("presentation", {}).get("outstanding", ())
                       if row["ref"] in required}
        tx.record(case_id, kind="delivery", turn=turn, actor=actor,
                  confirmed=receipts, references=references,
                  **({"dependencies": dependencies} if dependencies else {}),
                  **({"outstanding": outstanding} if receipts and outstanding else {}))
    if materials:
        raw = _confirmed_material(tx, case_id, actor, context["projection"], set(materials))
        bodies = context["projection"].get("evidence_bodies", ())
        shared = [b["material_ref"] for b in bodies if b["material_ref"] in raw
                  and b["material_ref"].startswith("E")]
        prefixes = {b["material_ref"]: b["partial_for"] for b in bodies
                    if b["material_ref"] in raw and "partial_for" in b}
        origins = [entry for entry in context["projection"].get("source_revision", {}).get("origins", ())
                   if entry[2] in raw]
        transition = None
        windows = {tuple(o) for o in origins if o[2].startswith("window:")}
        if windows:
            for _, receipt in tx.actor_events(case_id, actor, kinds=("material_delivered",)):
                windows.difference_update(map(tuple, receipt.get("origins", ())))
        if windows:
            try:
                with tx.savepoint():
                    from anthill.host.features import confirmed_material_features
                    transition, failed = confirmed_material_features(tx, case_id, actor, windows)
            except Exception:
                logging.exception("Configuration discovery failed for %s", turn)
                # A mixed delivery can also include non-configuration reads.
                failed = {origin for origin in windows
                          if (source := tx.observation(case_id, origin[2].split(":")[1])) is None
                          or is_configuration_source(source)}
            if failed:
                pending, _ = tx.feature_backlog(case_id)
                tx.record(case_id, kind="pending_feature_detection", actor=actor,
                          origins=sorted(pending.get(actor, set()) | failed))
        tx.record(case_id, kind="material_delivered", actor=actor, turn=turn, refs=list(materials),
                  **({"feature_transition": transition} if transition else {}),
                  **({"origins": origins} if origins else {}),
                  **({"evidence_prefixes": prefixes} if prefixes else {}),
                  **({"resident_evidence": shared} if shared else {}),
                  **({"raw_spans": raw} if raw else {}))
    return True


def record_reply(tx, case_id, actor, turn, message):
    """The reply lives only in model_turns; this marker fixes its position in the journal."""
    tx.save_reply(case_id, turn, message)
    tx.record(case_id, kind="response", actor=actor, turn=turn,
              outcome="ACTIONS" if message.get("tool_calls") else "NO_ACTION")


def source_revision(tx, case_id):
    return {
        "case": tx.get(case_id).revision,
        "topology": topology_version(tx.topology(case_id).model_dump(mode="json")),
    }


def delivery_receipt(tx, case_id: str, actor: str, pin: str) -> str | None:
    """The first confirmed raw delivery is stable for all subsequent uses by this actor."""
    return next((
        row["turn"] for _, row in tx.actor_events(case_id, actor)
        if row["kind"] == "material_delivered" and pin in row.get("raw_spans", ())
    ), None)


def delivered_requests(tx, case_id, actor):
    return {
        event["message_id"] for _, event in tx.confirmed(case_id, actor)
        if "message_id" in event and tx.message(case_id, event["message_id"])["primitive"] == "REQUEST"
    }


def replyable_requests(tx, case_id, actor, known):
    """Limit candidate inbox IDs to open assignments of this instance."""
    if tx.instances(case_id)[actor]["capability"] == VERIFIER:
        known = known & {tx.active_request(case_id, actor)}
    return [rid for rid, (_, callee) in tx.relations(case_id).items()
            if callee == actor and rid in known]


def formal_request(tx, case_id, inbound):
    """Use original immutable parties and a pinned hypothesis, not free text."""
    if inbound is None:
        return None
    message = tx.message(case_id, inbound)
    parties = tx.instances(case_id)
    hypothesis = message.get("hypothesis")
    if (
        message["primitive"] != "REQUEST"
        or not hypothesis
        or parties[message["sender"]]["capability"] != GENERAL
        or parties[message["receiver"]]["capability"] != VERIFIER
        or parties[message["receiver"]]["hypothesis_id"] != hypothesis.rpartition("@")[0]
        or parties[message["receiver"]]["task_id"] != parties[message["sender"]]["task_id"]
    ):
        return None
    if not any(
        event["kind"] == "action"
        and event["name"] == "request"
        and event["outcome"] == "ACCEPTED"
        and event["actor"] == message["sender"]
        and event.get("request_id") == inbound
        for event in tx.diagnosis_events(case_id)
    ):
        raise ContractViolation("REPORT_REQUEST_PROVENANCE")
    return hypothesis


class RequestExecution(NamedTuple):
    chain: tuple[tuple[int, str], ...]
    recovered_from: str | None

    def executor(self, at=None):
        return next(key for seq, key in reversed(self.chain) if at is None or seq <= at)


def request_execution(tx, case_id, request_id):
    """Validate every transfer, retaining the executor at each historical boundary."""
    request = tx.message(case_id, request_id)
    executor = request["receiver"]
    recovered_from = None
    chain = [(0, executor)]
    closed = False
    rows = tx.instances(case_id)
    for seq, event in tx.request_transitions(case_id, request_id):
        if event["kind"] == "closed":
            closed = True
            continue
        successor = rows.get(event["actor"])
        if (closed or event["actor"] in {key for _, key in chain}
                or type(event["active_recovery"]) is not bool
                or event["previous_actor"] != executor or event["message_id"] != request_id
                or rows[executor]["status"] != "DONE" or not successor
                or successor["capability"] != VERIFIER or successor["task_id"] != rows[executor]["task_id"]
                or successor["hypothesis_id"] != request["hypothesis"].rpartition("@")[0]
                or event["reason_code"] != "EXECUTION_LOOP_STALLED"
                or recovered_from is not None):
            raise ContractViolation("INVALID_REQUEST_REASSIGNMENT")
        if event["active_recovery"]:
            recovered_from = executor
        executor = event["actor"]
        chain.append((seq, executor))
    return RequestExecution(tuple(chain), recovered_from)


def recipient_message(tx, case_id, mid, *, at=None):
    """Preserve the original envelope in storage. Project the authorized recipient."""
    message = tx.message(case_id, mid)
    if message["primitive"] == "REQUEST" and message.get("hypothesis"):
        executor = request_execution(tx, case_id, mid).executor(at)
        if at is None and tx.relations(case_id).get(mid) != (message["sender"], executor):
            raise ContractViolation("INVALID_REQUEST_ASSIGNEE")
        message["receiver"] = executor
    return message


def assigned_hypotheses(tx, case_id, actor):
    """Only confirmed open assignments authorize verifier read associations."""
    if tx.instances(case_id)[actor]["capability"] != VERIFIER:
        return set()
    active = tx.active_request(case_id, actor)
    return {
        pin for rid, shown in delivered_messages(tx, case_id, actor)
        if rid == active
        and (pin := formal_request(tx, case_id, rid)) in shown
    }


def formal_reports(tx, case_id, *, receiver=None):
    """Only an accepted reply closing its original request is authoritative."""
    events = tx.diagnosis_events(case_id)
    accepted = {
        (e.get("message_id"), e.get("request_id"), e["actor"])
        for e in events if e["kind"] == "action" and e["name"] == "report" and e["outcome"] == "ACCEPTED"
    }
    for e in events:
        if e["kind"] != "closed" or e["outcome"] != "REPORTED":
            continue
        mid, rid, sender = e["message_id"], e["request_id"], e["actor"]
        if (mid, rid, sender) not in accepted:
            continue
        msg = tx.message(case_id, mid, include_basis=True)
        if receiver is not None and msg["receiver"] != receiver:
            continue
        if not msg.get("verdict"):
            continue
        context = formal_request(tx, case_id, rid)
        if not context:
            continue
        request = tx.message(case_id, rid)
        if (msg["primitive"] == "REPORT" and msg["request_id"] == rid
                and msg["sender"] == sender == request_execution(tx, case_id, rid).executor()
                and msg["receiver"] == request["sender"] != sender
                and msg["hypothesis"] == context):
            yield msg
