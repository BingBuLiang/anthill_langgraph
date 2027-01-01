"""Read-only, instance-local inputs to working set selection. Never infer a receipt
from a candidate, or a completed interaction from a provider response alone.
"""

from dataclasses import dataclass

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.contracts.errors import DomainError
from anthill.evidence.delivery import (
    Scope as Scope,
    Indeterminate as Indeterminate,
    Attempt as Attempt,
    protection_rows as protection_rows,
    read_attempts as read_attempts,
    current_material as current_material,
    delivered_actions as delivered_actions,
    feedback_material as feedback_material,
)
from anthill.evidence.sources import authorized_source, evidence_coordinates
from anthill.host.dispatch import REPEATED_READ
from anthill.host.history import (
    delivered_messages,
    formal_reports,
    formal_request,
)
from anthill.host.policy import authorized_observation_stdout
from anthill.reasoning.graph import load_task_graph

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
    if "feedback" in action and action.get("name") in {
        "read_cli", "read_evidence", "read_observation", "search_observations",
    }:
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
    elif action["name"] not in {"read_cli", "read_evidence", "read_observation"}:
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
    journal = tx.diagnosis_events(case)

    def lookup(pin):
        return _evidence_span(tx, case, pin)

    for index, action in enumerate(journal):
        if (action["kind"] != "action" or action["actor"] != actor
                or action["turn"] not in visible):
            continue
        name = action["name"]
        result = action.get("result") or {}
        key = f"feedback:{action['turn']}:{action['ordinal']}"
        feedback = action.get("feedback") or {}
        if (name in {"read_cli", "read_observation", "read_evidence", "search_observations"}
                and not (action.get("runtime_facts") or {}).get("same_batch")
                and action.get("outcome") == "EXECUTED"
                and feedback.get("status") == "UNCHANGED"):
            facts = action.get("runtime_facts") or {}
            rows = facts.get("reuse_ranges")
            if not isinstance(rows, list) or (name != "search_observations" and not rows):
                raise Indeterminate("Missing reuse range proof")
            spans = []
            for row in rows:
                if (not isinstance(row, dict) or not isinstance(row.get("observation_id"), str)
                        or not isinstance(row.get("_archive_digest"), str)
                        or row.get("stream") not in ("stdout", "stderr")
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
        elif name in {"read_observation", "read_cli", "read_evidence", "search_observations"}:
            if not isinstance(result, dict):
                continue
            # Suppressed CLI repeats have no independent positive focus evidence.
            event = read_event(case, action, visible[action["turn"]],
                               meaningful=result.get("raw_delivery") != "ALREADY_VISIBLE")
            if event:
                yield event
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
    can_restore = "read_evidence" in tags and authorize(tx, case_id, actor, "menu", "read_evidence")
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
                    "read_cli", "read_observation", "read_evidence", "search_observations"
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
        if action["name"] in {"read_observation", "read_evidence"}:
            observation_reads |= event.load & wanted
    candidates = facts.previous | Ranges(
        span for _, pending in facts.pending for span in pending.spans
    ) | Ranges(span for root in facts.active for span in root.load.spans)
    for span in candidates.spans:
        key = span.source
        row = tx.observation(case_id, key.observation_id)
        successful = authorized_source(case, row, key.stream)
        if not raw_enabled or not (successful or key.stream == "stdout"
                                   and authorized_observation_stdout(case, row)):
            continue
        raw = next(r for r in row.outputs if r.stream == key.stream)
        if raw.digest != key.blob_digest or span.end > raw.captured_bytes:
            continue
        access = reads if successful else observation_reads
        permitted = Ranges([span]) & access
        authorized.extend(permitted.spans)
        if permitted and can_restore and successful:
            for bound in tx.observation_spans(case_id, key.observation_id):
                if bound.stream == key.stream:
                    interval = _evidence_span(tx, case_id, bound.span_id)
                    recoverable.extend((permitted & Ranges([interval])).spans)
    return Access(facts.scope, Ranges(authorized), Ranges(recoverable))
