"""Presentation boundaries. Only IDs, sequence numbers and ranges survive a restart."""

from dataclasses import asdict
from hashlib import sha256
from json import dumps, loads

from anthill.contracts.errors import ContractViolation
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import material_delivered, source_only_refs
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


def checkpoint(tx, case_id, actor):
    """A later explicit read/selection opens a new instance at the same coordinates."""
    state = {
        "version": 2,
        "folded": [],
        "exits": [],
        "segments": {},
        "light": False,
        "deferred": [],
    }
    for sequence, row in tx.actor_events(
        case_id, actor, kinds=("context_checkpoint", "action", "material_delivered", "delivery")
    ):
        if row["kind"] == "context_checkpoint":
            saved = row.get("state")
            if (
                not isinstance(saved, dict)
                or saved.get("version") != 2
                or not isinstance(saved.get("boundary"), int)
                or not 0 <= saved["boundary"] < sequence
                or row.get("digest") != _digest(case_id, actor, saved)
            ):
                raise ContractViolation("CONTEXT_CHECKPOINT_INVALID")
            state = saved
        elif row["kind"] == "delivery":
            state["deferred"] = [p for p in state["deferred"] if p not in row["confirmed"]]
        elif row["kind"] == "material_delivered":
            restored = set(row.get("resident_evidence", ())) | set(
                row.get("evidence_prefixes", {}).values()
            )
            state["exits"] = [p for p in state["exits"] if p not in restored]
        elif (state["exits"] or state["segments"]) and row["outcome"] == "EXECUTED":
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


def _record(turn, sequence, batch):
    """Keep the original order, exact arguments and all exceptional feedback."""
    reply, *results = batch
    calls = reply.get("tool_calls", ())
    if not calls or reply.get("content") or len(calls) != len(results):
        return None
    actions = []
    for call, result in zip(calls, results, strict=True):
        name = call["function"]["name"]
        if name not in _FOLDABLE or result.get("tool_call_id") != call["id"]:
            return None
        event = loads(result["content"])
        if event.get("name") != name:
            return None
        if name == "save_diagnosis" and event.get("outcome") == "EXECUTED":
            return None
        value = event.get("result")
        if isinstance(value, dict):
            if (
                "text" in value
                or "text_segments" in value
                or "content" in value
                or name == "recall_context"
            ):
                return None
            if name == "query_topology":
                value = {
                    **value,
                    **{
                        k: [{"id": r["id"], "version": topology_version(r)} for r in value[k]]
                        for k in ("nodes", "edges")
                        if k in value
                    },
                }
                event["result"] = value
        actions.append({**event, "arguments": call["function"]["arguments"]})
    return {"turn": turn, "sequence": sequence, "actions": actions}


def present(output, units, state):
    """Apply one deterministic view to both preparation and SDK revalidation."""
    output.pop("_coverage")
    output.pop("_partial", None)
    messages = output["native_history"]
    folded = set(state["folded"])
    kept, index, positions = [], [], []
    start = 0
    for turn, sequence, first, last in units:
        kept.extend(messages[start:first])
        batch = messages[first:last]
        record = _record(turn, sequence, batch) if turn in folded else None
        if record:
            index.append(record)
        else:
            if folded:
                positions.append([sequence, len(kept)])
            kept.extend(batch)
        start = last
    if index:
        output["history_index"] = index
        output["native_positions"] = positions
        output["native_history"] = kept + messages[start:]
    if state["light"]:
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
        [boundary, state, asdict(cost), context["projection"].get("source_revision")],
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

    def render(candidate):
        view = project(tx, case_id, actor, history, events=context["events"], state=candidate)
        # A candidate may change delivery charges, never the task or source snapshot.
        if any(
            view["source_revision"].get(key) != value
            for key, value in source.items()
            if key != "delivery_cost"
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
        proposed = render(candidate)
        measured = measure(proposed)
        attempts += 1
        if measured.improves(cost, rejected=rejected):
            state, context, cost = candidate, proposed, measured
            return True
        return False

    if not state["light"] and context["projection"].get("evidence_index"):
        trial(light=True)
    if rejected or cost.reached(85):
        for turn in responses[:-1]:
            if turn in state["folded"]:
                continue
            if not rejected and not cost.blocked and cost.tokens * 100 <= cost.work * 55:
                break
            trial(folded=[*state["folded"], turn])

    def needs_space():
        return cost.blocked or rejected and cost == initial

    if needs_space():
        delivered = material_delivered(tx, case_id, actor)
        outstanding = set(context["projection"]["material_refs"]) - delivered
        # Map each shortened receipt back to its original action, even after restart.
        latest, order = set(), {}
        for _, event in journal:
            result = event.get("result")
            if not isinstance(result, dict):
                continue
            pins = list(result.get("evidence_refs", ()))
            if "text" in result and result.get("material_ref"):
                pins.append(result["material_ref"])
            for pin in pins:
                order.pop(pin, None)
                order[pin] = pin
                if responses and event["turn"] == responses[-1]:
                    latest.add(pin)
        view = context["projection"]
        for message in view["native_history"]:
            if message["role"] != "tool":
                continue
            body = loads(message["content"]).get("result")
            if isinstance(body, dict) and "partial_for" in body:
                order[body["partial_for"]] = body["material_ref"]
        for body in view.get("evidence_bodies", ()):
            pin = body["material_ref"]
            order[body.get("partial_for", pin)] = pin
        for pin, visible in order.items():
            if not needs_space():
                break
            if visible in view["material_refs"] and visible in delivered and pin not in latest:
                trial(exits=[*state["exits"], pin])

        for pin, visible in order.items():
            if not needs_space():
                break
            if visible not in context["projection"]["material_refs"]:
                continue
            if visible.startswith("window:"):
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

    if needs_space() and context["events"] and context["projection"].get("evidence_bodies"):
        trial(deferred=[row["sequence"] for row in context["events"] if "message" in row])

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
            outstanding=context["projection"].get("undelivered", []),
        )
        code = "LLM_INPUT_LIMIT" if rejected else "CONTEXT_BLOCKED"
        raise ModelCallFailed(code, code=code, stage="BEFORE_DISPATCH")
    if state == original:
        tx.record(
            case_id, kind="context_no_gain", actor=actor, signature=signature, attempts=attempts
        )
    else:
        rebuilt = render(state)
        if rebuilt != context or measure(rebuilt) != cost:
            raise ContractViolation("MODEL_INPUT_VIEW_CHANGED")
        tx.record(
            case_id,
            kind="context_checkpoint",
            actor=actor,
            state=state,
            source_boundary=context["projection"].get("source_revision"),
            input_digest=cost.wire_digest,
            digest=_digest(case_id, actor, state),
            tokens=cost.tokens,
            request_bytes=cost.size,
            method=cost.method,
        )
    return context
