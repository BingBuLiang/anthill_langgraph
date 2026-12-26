"""Read-only, instance-local inputs to working set selection. Never infer a receipt
from a candidate, or a completed interaction from a provider response alone.
"""

from dataclasses import dataclass

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.contracts.errors import DomainError
from anthill.evidence.sources import evidence_coordinates
from anthill.host.dispatch import REPEATED_READ
from anthill.host.history import (
    delivered_messages,
    formal_reports,
    formal_request,
)
from anthill.host.policy import authorized_observation_stdout, authorized_stdout
from anthill.reasoning.graph import load_task_graph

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
            _, window_oid, left, right = pin.split(":")
            if window_oid != oid or not int(left) <= start < end <= int(right):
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
    if len(tx.history(case, actor)) > sum(a.completed for a in attempts):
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
    from anthill.context.decision_source import decision_inputs

    deliveries = decision_inputs(tx, case, actor).deliveries
    confirmed = {(delivery.origin, receipt.ordinal, receipt.action_sequence)
                 for delivery in deliveries for receipt in delivery.receipts}
    return tuple((action["turn"], action["ordinal"], action)
                 for seq, action in tx.actor_events(case, actor, kinds=("action",))
                 if (action["turn"], action["ordinal"], seq) in confirmed)


@dataclass(frozen=True)
class Event:
    """One admitted fact in this instance. Persistent roots are supplied while active."""
    scope: Scope
    identity: str
    kind: str
    ranges: Ranges = Ranges()
    load: Ranges = Ranges()
    old: Ranges = Ranges()
    gap: bool = False
    assignment_pins: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Access:
    scope: Scope
    authorized: Ranges
    recoverable: Ranges


@dataclass(frozen=True)
class Facts:
    scope: Scope
    t: int
    previous: Ranges
    protected: Ranges
    unknown: Ranges
    grace: tuple[tuple[int, Ranges], ...]
    focus: tuple[tuple[str, int, Ranges], ...]
    pending: tuple[tuple[str, Ranges], ...]
    events: tuple[Event, ...]
    active: tuple[Event, ...]
    failed: tuple[Attempt, ...]
    read_events: tuple[Event, ...] = ()


def _check_attempts(scope, attempts):
    for a in attempts:
        if a.scope != scope or any(s.source.case_id != scope[0] for s in a.actual.spans):
            raise Indeterminate("Input belongs to another instance or case")


def reconstruct(scope: Scope, attempts, events=(), active=()):
    """Replay a complete instance prefix and already effective, version-bound facts.

    Only identities actually included in a successful input are consumed. An event
    arriving during inference can therefore still be new at the next boundary.
    """
    attempts, events, active = tuple(attempts), tuple(events), tuple(active)
    _check_attempts(scope, attempts)
    for e in events + active:
        if e.scope != scope or any(s.source.case_id != scope[0]
                                   for r in (e.ranges, e.load, e.old) for s in r.spans):
            raise Indeterminate("Event belongs to another instance or case")
    events = {e.identity: e for e in events}
    completed = set()
    consumed = set()
    failed = []
    previous = protected = unknown = Ranges()
    grace = {}
    starts = {}
    pending = {}
    for attempt in attempts:
        if attempt.turn in completed:
            continue
        t = len(completed) + 1
        actual = attempt.actual
        for key in attempt.included & events.keys():
            starts.setdefault(key, t)
            if key not in consumed:
                pending[key] = events[key].load
        if not attempt.completed:
            failed.append(attempt)
            if restored := actual - previous:
                key = f"failed:{attempt.turn}"
                pending[key] = pending.get(key, Ranges()) | restored
            continue
        new = actual - previous
        grace = {s: kept for s, spans in grace.items() if (kept := spans & actual)}
        if new:
            grace[t] = new
        protected = new | (actual & (attempt.protection or Ranges()))
        unknown = actual - protected if attempt.protection is None else Ranges()
        previous = actual
        completed.add(attempt.turn)
        consumed.update(attempt.included)
        pending = {key: left for key, spans in pending.items() if (left := spans - actual)}

    t = len(completed) + 1
    fresh = tuple(e for key, e in events.items() if key not in consumed)
    for e in fresh:
        if e.load:
            pending[e.identity] = e.load
    focus = tuple((key, starts.get(key, t), e.ranges - e.load)
                  for key, e in events.items() if e.kind == "read")
    return Facts(scope, t, previous, protected, unknown, tuple(grace.items()), focus,
                 tuple(sorted(pending.items())), fresh, active, tuple(failed),
                 tuple(e for e in events.values() if e.kind == "read"))


def feedback_material(action):
    """Pair public text with explicitly supplied private coordinates, never infer bounds."""
    feedback = action.get("feedback")
    facts = action.get("runtime_facts")
    if not isinstance(feedback, dict) or not isinstance(facts, dict):
        return
    name = action.get("name")
    pairs = []
    if name == "read_cli":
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
        if (not isinstance(oid, str) or stream != "stdout" or not isinstance(digest, str)
                or type(start) is not int or type(end) is not int or not 0 <= start < end
                or pin != f"window:{oid}:{start}:{end}" or not isinstance(text, str)
                or len(text.encode()) != end - start):
            continue
        yield row, text


def read_event(case, action, visible, *, requested=None, meaningful):
    """Use an admitted exact request and visibility at action time. Search may
    only contribute the windows actually attached after budget checks.
    """
    if (not meaningful or action["outcome"] != "EXECUTED"
            or action.get("reason_code") == REPEATED_READ):
        return None
    result = action.get("result") or {}
    if not isinstance(result, dict) or result.get("error_code"):
        return None
    if result.get("status") in {"FAILED", "TIMED_OUT", "PERMISSION_DENIED"}:
        return None
    if action.get("name") in {"read_cli", "read_observation", "search_observations"} and "feedback" in action:
        requested = Ranges(
            Span(Source(case, row["observation_id"], row["_archive_digest"], row["stream"]),
                 row["start_byte"], row["end_byte"])
            for row, _ in feedback_material(action)
        )
    elif action["name"] == "search_observations":
        requested = Ranges(
            Span(Source(case, w["observation_id"], w["_archive_digest"], w["stream"]),
                 w["start_byte"], w["end_byte"])
            for w in result.get("_search_windows", ()) if w.get("text")
        )
    elif action["name"] not in {"read_cli", "inspect_evidence", "read_observation"}:
        return None
    elif requested is None and result.get("text") and result.get("_archive_digest"):
        source = Source(case, result["observation_id"], result["_archive_digest"], result["stream"])
        requested = Ranges([Span(source, result["start_byte"], result["end_byte"])])
    if not requested or any(s.source.case_id != case for s in requested.spans):
        return None
    key = f"feedback:{action['turn']}:{action['ordinal']}"
    return Event((case, action["actor"]), key, "read", requested, requested - visible)


def new_delegation(action):
    return (action["name"] == "request" and action["outcome"] == "ACCEPTED"
            and action.get("reused") is False and bool(action.get("request_id")))


def _pin(bound):
    return bound.ref if bound.version == bound.ref else f"{bound.ref}@{bound.version}"


def direct_evidence(root, relations):
    """Follow direct supporting claims; never expand claim ancestry or reverse edges."""
    def incoming(pin):
        return {_pin(e.source) for e in relations
                if _pin(e.target) == pin and e.relation in {"SUPPORTS", "GROUNDS"}}

    if root.startswith("E"):
        return {root}
    sources = incoming(root)
    if root.startswith("hyp:"):
        for claim in tuple(sources):
            if claim.startswith("claim:"):
                sources.update(incoming(claim))
    return {s for s in sources if s.startswith("E") and "@" not in s}


def _basis(pins, lookup):
    spans = []
    missing = False
    for pin in pins:
        span = lookup(pin)
        if span is None:
            missing = True
        else:
            spans.append(span)
    return Ranges(spans), missing


def conflicts(case, report, relations, lookup, resolved, *, original=None):
    """A formal, disclosable report and its pinned relation snapshot only.
    Resolution keys identify individual issues, never a whole hypothesis.
    """
    target = report["hypothesis"]
    claims = report["claim_basis"]
    issues = {}
    if report["verdict"] == "REFUTED":
        issues["verdict"] = report["references"]
    for edge in relations:
        if (edge.relation == "REFUTES" and _pin(edge.target) == target
                and _pin(edge.source) in report["references"]):
            issues[edge.ref] = (_pin(edge.source),)
    for issue, counters in issues.items():
        key = f"{report['message_id']}:{target}:{report['coverage']}:{issue}"
        if key in resolved:
            continue
        pins = direct_evidence(target, original if original is not None else relations)
        missing = not pins
        for counter in counters:
            proof = claims.get(counter, {})
            edges = relations
            if "relations" in proof:
                edges = [edge for edge in relations if edge.ref in proof["relations"]]
            direct = direct_evidence(counter, edges)
            direct &= set(proof.get("evidence", ()))
            missing |= not direct
            pins.update(direct)
        ranges, unavailable = _basis(pins, lookup)
        yield Event((case, report["receiver"]), key, "conflict", ranges, ranges,
                    gap=missing or unavailable)


def communication_roots(tx, case, actor, admitted, resolved, attempts):
    """Use only formally bound messages admitted for this recipient (including
    previously disclosed open issues). Message acknowledgement cannot resolve X.
    """
    def lookup(pin):
        try:
            return _evidence_span(tx, case, pin)
        except DomainError:
            return None

    journal = tx.diagnosis_events(case)

    def at_message(mid, kind):
        for index, event in enumerate(journal):
            if event["kind"] == kind and event.get("message_id") == mid:
                graph = load_task_graph(tx, case, actor, events=journal[:index])
                if graph is not None:
                    return graph.active_relations
        raise Indeterminate("Missing message graph prefix")

    _check_attempts((case, actor), attempts)
    request = tx.active_request(case, actor)
    if request in admitted and (target := formal_request(tx, case, request)):
        grounding = direct_evidence(target, at_message(request, "sent"))
        pins = grounding.union(tx.message(case, request).get("references", ()))
        ranges, gap = _basis(pins, lookup)
        pending = ranges
        sequences = {f"event:{seq}" for seq, row in tx.confirmed(case, actor)
                     if row.get("message_id") == request}
        delivered = False
        for attempt in attempts:
            delivered |= bool(sequences & attempt.included)
            if delivered and attempt.completed:
                pending -= attempt.actual
        yield Event((case, actor), request, "assignment", ranges, pending, gap=gap,
                    assignment_pins=frozenset(grounding))
    for report in formal_reports(tx, case, receiver=actor):
        if report["message_id"] in admitted:
            relations = at_message(report["message_id"], "closed")
            original = at_message(report["request_id"], "sent")
            yield from conflicts(case, report, relations, lookup, resolved, original=original)


def _evidence_span(tx, case, pin):
    if not tx.span(case, pin):
        raise Indeterminate("Missing historical evidence")
    _, span, raw, start, end = evidence_coordinates(tx, case, pin)
    source = Source(case, span.observation_id, raw.digest, span.stream)
    return Span(source, start, end)


def action_events(tx, case, actor, attempts):
    """Bind committed local actions to their issuing input and graph prefix.
    Historical coordinates identify a source, never confer current read access.
    """
    _check_attempts((case, actor), attempts)
    visible = {a.turn: a.actual for a in attempts if a.completed}
    seen = Ranges()
    issued = None
    journal = tx.diagnosis_events(case)

    def lookup(pin):
        return _evidence_span(tx, case, pin)

    for index, action in enumerate(journal):
        if (action["kind"] != "action" or action["actor"] != actor
                or action["turn"] not in visible):
            continue
        if issued != action["turn"]:
            issued = action["turn"]
            seen |= visible[issued]
        name = action["name"]
        result = action.get("result") or {}
        key = f"feedback:{action['turn']}:{action['ordinal']}"
        feedback = action.get("feedback") or {}
        if (name in {"read_observation", "search_observations"}
                and action.get("outcome") == "EXECUTED"
                and feedback.get("status") == "UNCHANGED"):
            facts = action.get("runtime_facts") or {}
            rows = facts.get("reuse_ranges")
            if not isinstance(rows, list) or (name == "read_observation" and not rows):
                raise Indeterminate("Missing reuse range proof")
            spans = []
            for row in rows:
                if (not isinstance(row, dict) or not isinstance(row.get("observation_id"), str)
                        or not isinstance(row.get("_archive_digest"), str)
                        or row.get("stream") != "stdout"
                        or type(row.get("start_byte")) is not int
                        or type(row.get("end_byte")) is not int
                        or not 0 <= row["start_byte"] < row["end_byte"]):
                    raise Indeterminate("Invalid reuse range proof")
                source = Source(case, row["observation_id"], row["_archive_digest"], row["stream"])
                spans.append(Span(source, row["start_byte"], row["end_byte"]))
            required = Ranges(spans)
            attempt = next(a for a in attempts if a.turn == action["turn"] and a.completed)
            live = Ranges(span for _, span in attempt.references)
            if not live.covers(required):
                raise Indeterminate("Reuse range not visible in issuing input")
            yield Event((case, actor), key, "reuse", required)
        elif name in {"read_observation", "read_cli", "inspect_evidence", "search_observations"}:
            if not isinstance(result, dict):
                continue
            # Suppressed CLI repeats have no independent positive focus evidence.
            event = read_event(case, action, visible[action["turn"]],
                               meaningful=result.get("raw_delivery") != "ALREADY_VISIBLE")
            if event:
                yield event
        elif name == "record_evidence" and action["outcome"] == "EXECUTED":
            if result.get("status") in {"RECORDED", "UNCHANGED"} and result.get("evidence_refs"):
                spans = Ranges(map(lookup, result["evidence_refs"]))
                # The metered line selection can include bytes never shown to this actor.
                # Registering an alias for previously delivered bytes does not restore them.
                if result["status"] == "RECORDED":
                    yield Event((case, actor), key, "evidence", spans, spans - seen)
                elif unseen := spans - seen:
                    yield Event((case, actor), key, "delivery", unseen, unseen)
        elif name == "update_hypothesis":
            result = action.get("feedback") or {}
            if action["outcome"] != "EXECUTED" or result.get("status") != "UPDATED":
                continue
            graph = load_task_graph(tx, case, actor, events=journal[:index])
            if graph is None:
                raise Indeterminate("Missing historical task")
            ids = graph.communication_ids()
            pins, old = set(), set()
            changed = revised = False
            for row in result.get("hypotheses", ()):
                if row["outcome"] not in {"CREATED", "REVISED", "UPDATED"}:
                    continue
                changed = True
                alias, _, version = row["ref"].partition("@")
                target = f"{ids[alias]}@{version}"
                pins.update(direct_evidence(target, graph.active_relations))
                if row["outcome"] == "REVISED":
                    revised = True
                    old.update(direct_evidence(f"{ids[alias]}@{int(version) - 1}", graph.active_relations))
            if changed:
                yield Event((case, actor), key, "revise" if revised else "create",
                            Ranges(map(lookup, pins)), old=Ranges(map(lookup, old)))
        elif name == "request":
            if not new_delegation(action):
                continue
            rid = action["request_id"]
            target = formal_request(tx, case, rid)
            if not target:
                continue
            pins = set(tx.message(case, rid).get("references", ()))
            graph = load_task_graph(tx, case, actor, events=journal[:index])
            if graph is None:
                raise Indeterminate("Missing historical task")
            pins.update(direct_evidence(target, graph.active_relations))
            ranges = Ranges(map(lookup, pins))
            yield Event((case, actor), key, "delegate", ranges)


def request_facts(tx, case, actor, events, *, require_protection=False):
    """Resolve the recipient's admitted batch and its own confirmed dependencies."""
    scope = case, actor
    attempts = read_attempts(tx, case, actor, require_protection=require_protection)
    actions = list(action_events(tx, case, actor, attempts))
    admitted = {mid for mid, pins in delivered_messages(tx, case, actor) if pins}
    dependencies = {}
    for _, receipt in tx.actor_events(case, actor, kinds=("delivery",)):
        for seq, pin in receipt.get("dependencies", ()):
            if seq in receipt["confirmed"]:
                dependencies.setdefault(seq, set()).add(pin)
    for item in events:
        message = item.get("message")
        if not message or message.get("body_withheld"):
            continue
        mid = message["message_id"]
        admitted.add(mid)
        # INFORM exposes citations without scheduling their bodies for delivery.
        if message["primitive"] == "INFORM":
            continue
        pins = {p for p in message.get("references", ()) if p.startswith("E")}
        if message.get("verdict"):
            basis = tx.message(case, mid, include_basis=True)["claim_basis"]
            for claim in message.get("references", ()):
                pins.update(basis.get(claim, {}).get("evidence", ()))
        if pins:
            dependencies[item["sequence"]] = pins
    for seq, pins in dependencies.items():
        ranges = Ranges(_evidence_span(tx, case, pin) for pin in pins)
        actions.append(Event(scope, f"event:{seq}", "delivery", ranges, ranges))
    active = communication_roots(tx, case, actor, admitted, set(), attempts)
    return reconstruct(scope, attempts, actions, active)


def request_access(tx, facts: Facts, roles, authorize) -> Access:
    """Resolve current access before body projection, within the caller's transaction."""
    case_id, actor = facts.scope
    case = tx.get(case_id)
    tags = roles.get(tx.instances(case_id)[actor]["capability"]).tool_tags
    raw_enabled = authorize(tx, case_id, actor, "menu", "read_observation")
    # Do not defer pending material without a verified recoverability proof.
    authorized, recoverable = [], []
    actions = {}
    for _, action in tx.actor_events(case_id, actor, kinds=("action",)):
        identity = f"feedback:{action['turn']}:{action['ordinal']}"
        if identity in actions:
            raise Indeterminate("Ambiguous read action")
        actions[identity] = action
    # A pending item alone does not grant access: bind it to the exact result of
    # a successful local read, including reads whose feedback was consumed while
    # some bytes remained undelivered.
    pending = dict(facts.pending)
    retry = Ranges(span for attempt in facts.failed for span in attempt.actual.spans)
    reads = Ranges()
    observation_reads = Ranges()
    for event in facts.read_events:
        action = actions.get(event.identity)
        if (event.scope != facts.scope or event.kind != "read" or not action
                or action.get("actor") != actor or action.get("outcome") != "EXECUTED"
                or action.get("name") not in {
                    "read_cli", "read_observation", "inspect_evidence", "search_observations"
                }
                or action["name"] not in tags
                or not authorize(tx, case_id, actor, "menu", action["name"])):
            continue
        owner, reply, finished = tx.turn(case_id, action["turn"])
        ordinal = action["ordinal"]
        calls = reply.get("tool_calls", ()) if isinstance(reply, dict) else ()
        if (owner != actor or not finished or type(ordinal) is not int
                or not 0 <= ordinal < len(calls)
                or calls[ordinal].get("function", {}).get("name") != action["name"]):
            continue
        result = action.get("result") or {}
        if not isinstance(result, dict):
            continue
        verified = read_event(case_id, action, Ranges(),
                              meaningful=result.get("raw_delivery") != "ALREADY_VISIBLE")
        if (not verified or verified.scope != facts.scope or verified.identity != event.identity
                or verified.ranges != event.ranges or not verified.ranges.covers(event.load)):
            continue
        wanted = pending.get(event.identity, Ranges()) | facts.previous | retry
        reads |= event.load & wanted
        if action["name"] in {"read_observation", "inspect_evidence"}:
            observation_reads |= event.load & wanted
    candidates = facts.previous | Ranges(
        span for _, pending in facts.pending for span in pending.spans
    ) | Ranges(span for root in facts.active for span in root.load.spans)
    for span in candidates.spans:
        key = span.source
        row = tx.observation(case_id, key.observation_id)
        if not raw_enabled or key.stream != "stdout" or not authorized_observation_stdout(case, row):
            continue
        raw = next(r for r in row.outputs if r.stream == key.stream)
        if raw.digest != key.blob_digest or span.end > raw.captured_bytes:
            continue
        access = reads if authorized_stdout(case, row) else observation_reads
        permitted = Ranges([span]) & access
        authorized.extend(permitted.spans)
    return Access(facts.scope, Ranges(authorized), Ranges(recoverable))
