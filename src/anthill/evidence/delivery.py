"""Bind visible bytes to immutable captures and paired model input receipts."""
from dataclasses import dataclass
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.evidence.anchors import window_ref
from anthill.evidence.sources import evidence_coordinates

# (case_id, agent_instance_id). Neither task nor role starts a new clock.
type Scope = tuple[str, str]


class Indeterminate(ValueError):
    """The journal lacks a unique input or a verifiable source binding."""


@dataclass(frozen=True)
class Attempt:
    scope: Scope
    turn: str
    actual: Ranges
    completed: bool
    included: frozenset[str] = frozenset()
    # Previous resident protected by Keep or authorized Load before capacity adaptation.
    protection: Ranges | None = None
    references: tuple[tuple[str, Span], ...] = ()


def _resident(tx, case, presentation):
    if "resident" not in presentation:
        raise Indeterminate("Missing live or historical source binding")
    for oid, stream, start, end, pin in presentation["resident"]:
        observation = tx.observation(case, oid)
        raw = next((r for r in observation.outputs if r.stream == stream),
                   None) if observation else None
        if raw is None or not 0 <= start < end <= raw.captured_bytes:
            raise Indeterminate("Missing capture or invalid range")
        if pin.startswith("E"):
            evidence = tx.span(case, pin)
            if not evidence or evidence.observation_id != oid or evidence.stream != stream:
                raise Indeterminate("Evidence binding mismatch")
            _, _, bound_raw, left, right = evidence_coordinates(tx, case, pin)
            if bound_raw.digest != raw.digest or not left <= start < end <= right:
                raise Indeterminate("Evidence binding mismatch")
        elif pin.startswith("window:"):
            left, right = pin.split(":")[-2:]
            if (pin != window_ref(oid, left, right, stream)
                    or not int(left) <= start < end <= int(right)):
                raise Indeterminate("Window binding mismatch")
        else:
            raise Indeterminate("Unknown presentation reference")
        yield pin, Span(Source(case, oid, raw.digest, stream), start, end)


def protection_rows(ranges):
    return [[s.source.observation_id, s.source.blob_digest, s.source.stream, s.start, s.end]
            for s in ranges.spans]


def _protection(case, presentation, previous):
    rows = presentation["ws_protected_before"]
    spans = []
    if not isinstance(rows, list):
        raise Indeterminate("Invalid working set protection")
    for row in rows:
        if (not isinstance(row, list) or len(row) != 5
                or not all(isinstance(x, str) for x in row[:3])
                or type(row[3]) is not int or type(row[4]) is not int or not 0 <= row[3] < row[4]):
            raise Indeterminate("Invalid working set protection")
        spans.append(Span(Source(case, *row[:3]), row[3], row[4]))
    protected = Ranges(spans)
    # Previous was bound to the immutable capture and this actor's successful receipt.
    if rows != protection_rows(protected) or not previous.covers(protected):
        raise Indeterminate("Protection outside previous confirmed resident ranges")
    return protected


def read_attempts(tx, case, actor, *, require_protection=False):
    """Read one transaction in journal order. Only paired wire traces prove presentation."""
    if actor not in tx.instances(case):
        raise Indeterminate("Unknown instance")
    requests = {}
    responses = {}
    invoked = {}
    receipts = {}
    delivered = {}
    attempts = []
    previous = Ranges()
    for event in tx.diagnosis_events(case):
        kind = event["kind"]
        row = event["payload"] if kind.startswith("provider_") else event
        if row.get("actor") != actor or not (turn := row.get("turn")):
            continue
        if kind == "invoked":
            invoked[turn] = (row.get("basis") or {}).get("presentation", {})
        elif kind == "material_delivered":
            receipts[turn] = set(row.get("raw_spans", ()))
        elif kind == "delivery":
            delivered[turn] = set(row["confirmed"])
        elif kind in ("provider_request", "provider_response"):
            key = turn, row.get("attempt"), row.get("wire_sha256")
            if kind == "provider_request":
                if key in requests:
                    raise Indeterminate(f"Ambiguous attempt for {turn}")
                requests[key] = row.get("presentation")
            elif key[1] is not None and key[2] and key in requests:
                if turn in responses:
                    raise Indeterminate(f"Ambiguous response for {turn}")
                responses[turn] = requests[key], row
        elif kind in ("response", "model_failure"):
            completed = kind == "response"
            if not completed and not (
                turn in receipts or turn in responses or delivered.get(turn)
            ):
                continue
            owner, reply, _ = tx.turn(case, turn)
            presentation, response = responses.get(turn, (None, None))
            if (turn not in invoked or owner != actor or completed != (reply is not None)
                    or presentation is None):
                raise Indeterminate(f"Unpaired model input for {turn}")
            refs = tuple(_resident(tx, case, presentation))
            if any(pin not in receipts.get(turn, ()) for pin, _ in refs):
                raise Indeterminate(f"Unconfirmed resident coverage for {turn}")
            if presentation.get("historical"):
                raise Indeterminate("Unsupported legacy historical presentation")
            included = {f"feedback:{t}:{i}" for t, i in response.get("acknowledged_feedback", ())}
            included.update(f"event:{seq}" for seq in presentation.get("events", ())
                            if seq in delivered.get(turn, ()))
            protected = None
            if "ws_protected_before" in presentation:
                protected = _protection(case, presentation, previous)
                if invoked[turn].get("ws_protected_before") != presentation["ws_protected_before"]:
                    raise Indeterminate("Working set protection changed during retry")
            elif require_protection:
                raise Indeterminate("Missing working set protection")
            actual = Ranges(s for _, s in refs)
            attempts.append(Attempt((case, actor), turn, actual, completed,
                                    frozenset(included), protected, refs))
            if completed:
                previous = actual
    if tx.history_count(case, actor) > sum(a.completed for a in attempts):
        raise Indeterminate("Missing response markers")
    return tuple(attempts)


def current_material(tx, case, actor):
    """Confirmed live bytes in the latest paired model input.

    Raises Indeterminate if the journal cannot prove the input. An empty set means
    no input was confirmed, the latest input failed, or it contained no live material.
    """
    attempts = read_attempts(tx, case, actor)
    if not attempts or not attempts[-1].completed:
        return Ranges()
    return Ranges(span for _, span in attempts[-1].references)


def delivered_actions(tx, case, actor):
    """Original actions with a verified complete terminal receipt in an input.

    Returns (turn, ordinal, action) tuples in journal order. This is historical
    delivery, not a claim that a result or its material remains visible now.
    """
    if tx.execution(case)[1].get("runtime") == "dsh-mock":
        attempts = read_attempts(tx, case, actor)
        included = {item for attempt in attempts if attempt.completed for item in attempt.included}
        return tuple((row["turn"], row["ordinal"], row)
                     for _, row in tx.actor_events(case, actor, kinds=("action",))
                     if f"feedback:{row['turn']}:{row['ordinal']}" in included)
    from anthill.context.decision_source import decision_inputs

    deliveries = decision_inputs(tx, case, actor).deliveries
    confirmed = {(delivery.origin, receipt.ordinal, receipt.action_sequence)
                 for delivery in deliveries for receipt in delivery.receipts}
    return tuple((action["turn"], action["ordinal"], action)
                 for seq, action in tx.actor_events(case, actor, kinds=("action",))
                 if (action["turn"], action["ordinal"], seq) in confirmed)


def feedback_material(action):
    """Pair public text with explicitly supplied private coordinates, never infer bounds."""
    feedback = action.get("feedback")
    facts = action.get("runtime_facts")
    if not isinstance(feedback, dict) or not isinstance(facts, dict):
        return
    name = action.get("name")
    pairs = []
    if name in {"read_cli", "read_evidence"}:
        pairs = [(facts, feedback.get("text"))]
    elif name == "read_observation":
        rows, segments = facts.get("segments"), feedback.get("segments")
        if not isinstance(rows, list) or not isinstance(segments, list) or len(rows) != len(segments):
            return
        pairs = [({**facts, **row}, item.get("text") if isinstance(item, dict) else None)
                 for row, item in zip(rows, segments) if isinstance(row, dict)]
    elif name == "search_observations":
        rows, matches = facts.get("search_windows"), feedback.get("matches")
        if not isinstance(rows, list) or not isinstance(matches, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            i = row.get("index")
            if type(i) is int and 0 <= i < len(matches) and isinstance(matches[i], dict):
                text = matches[i].get("text")
                if "text" not in row or text == row["text"]:
                    pairs.append((row, text))
    for row, text in pairs:
        oid, stream, digest = row.get("observation_id"), row.get("stream"), row.get("_archive_digest")
        start, end, pin = row.get("start_byte"), row.get("end_byte"), row.get("material_ref")
        if (not isinstance(oid, str) or not isinstance(digest, str)
                or stream not in ("stdout", "stderr")
                or type(start) is not int or type(end) is not int or not 0 <= start < end
                or pin != window_ref(oid, start, end, stream) or not isinstance(text, str)
                or len(text.encode()) != end - start):
            continue
        yield row, text
