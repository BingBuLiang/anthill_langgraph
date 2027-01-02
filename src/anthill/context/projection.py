"""Rebuild the instance view from current authorities and its presentation boundary."""

from dataclasses import replace
from functools import partial
from hashlib import sha256
from itertools import pairwise
from json import dumps, loads
from uuid import uuid4

from pydantic_core import to_json

from anthill.case.records import current_epochs
from anthill.context.checkpoint import checkpoint, present
from anthill.context.cognition import diagnosis_context, incoming_relations, project_knowledge
from anthill.context.decision_projection import (
    check_pending_saves,
    freeze_decisions,
    investigation,
    prepare,
    reassigned_investigation,
)
from anthill.context.decision_selection import after_fold
from anthill.context.feedback import (
    diagnostic_read_feedback,
    diagnostic_read_guidance,
    finalization_guidance,
    recovery_guidance,
    repetition_feedback,
    repetition_with_wink,
    topology_discovery_feedback,
)
from anthill.context.history import (
    material_sources,
    message_view,
    project_message,
    record_coverage,
    system_view,
)
from anthill.context.ledger import compact_ledger, investigation_view
from anthill.context.logical_topology_projection import compact_logical, project_logical
from anthill.context.material_ranges import Source
from anthill.context.observation import (
    observation_index, observation_ranges, recoverable_observations, visible_observations,
)
from anthill.context.topology import focused_devices
from anthill.context.topology_projection import project_query, project_topology
from anthill.context.topology_selection import select_topology
from anthill.context.wink_guidance import adaptive_guidance
from anthill.context.working_set_projection import (
    RequestRevision, checked_omissions, evidence_locator, freeze, remaining, validate_candidate,
)
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.anchors import window_ref
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.evidence.coverage import range_gaps
from anthill.evidence.sources import (
    evidence_coordinates, evidence_metadata, evidence_source, outstanding_ranges,
)
from anthill.evidence.windows import metered_ranges
from anthill.host.budget import BudgetResource, reserve_tool
from anthill.host.cognition_refs import disclosed_ids, public_refs
from anthill.host.exceptions import BudgetExceeded
from anthill.host.history import (
    GENERAL,
    SCOPING,
    VERIFIER,
    assigned_hypotheses,
    covered_spans,
    projected_results,
    search_index,
    raw_spans,
    delivered_requests,
    replyable_requests,
    formal_request,
    material_delivered,
    recipient_message,
    source_only_refs,
    source_revision,
)
from anthill.host.inference import current_attempt
from anthill.host.instances import Workspace
from anthill.host.policy import authorize_observation, owns_diagnostic_task
from anthill.host.topology_view import assignment_devices, query_hints
from anthill.network.static_reads import static_facts
from anthill.reasoning.graph import load_task_graph, resolve_target, statement_at
from anthill.topology.versions import entity_ref, topology_id, topology_version


def _omit_arguments(view, revision):
    """Apply only after the original journal and receipt pairs have been verified."""
    omitted = {}
    for entry in revision["presentation"].get("argument_omissions", ()):
        omitted.setdefault(entry["turn"], []).append(entry["ordinal"])
    if not omitted:
        return
    folded = {row["turn"]: row for row in view.get("history_index", ())}
    for turn, row in folded.items():
        for i in omitted.get(turn, ()):
            row["actions"][i]["arguments"] = {}
    turns = iter(t for t, _ in revision["units"] if t not in folded)
    messages = view["native_history"]
    for pos, reply in enumerate(messages):
        if reply["role"] != "assistant":
            continue
        indices = omitted.get(next(turns))
        if indices:
            calls = list(reply["tool_calls"])
            for i in indices:
                calls[i] = {**calls[i], "function": {**calls[i]["function"], "arguments": "{}"}}
            messages[pos] = {**reply, "tool_calls": calls}


def model_input(context, menu=()):
    """Expose IDs from the authorized selection. Leave its receipt order and pins with Host."""
    events = [{**item, "message": message_view(item["message"])} if "message" in item else item
              for item in context["events"]]
    projection = _model_projection(
        context["projection"], context.get("capability"), context.get("task", ""),
    )
    visible = {**context, "events": events, "projection": projection}
    if (context.get("capability") == GENERAL and context.get("owner")
            and context["owner"] == context.get("instance_handle")):
        if guidance := diagnostic_read_guidance(visible):
            visible["stall_feedback"] = {**context["stall_feedback"], "guidance": guidance}
    # Resolve task-local pins before constructing any model-facing cross-references.
    aliases = context["projection"].get("_cognition_ids")
    if context.get("pos_wink"):
        visible = public_refs(visible, aliases)
    # Use the same authorized view for capacity measurement and actual delivery.
    # Keep correction counts and warnings, but avoid competing generic tool suggestions.
    specific = adaptive_guidance(visible, menu)
    if specific:
        visible["pos_wink"] = {**visible["pos_wink"], "guidance": specific}
    if menu and (guidance := recovery_guidance(visible, () if specific else menu)):
        visible["stall_feedback"] = {**visible["stall_feedback"], "guidance": guidance}
    if context.get("pos_wink"):
        # Keep receipt details, protocol repairs and correction budgets beside one Wink.
        if repeat := visible.get("repetition_feedback"):
            visible["repetition_feedback"] = repetition_with_wink(repeat)
        stall = visible.get("stall_feedback", {})
        if stall.get("reason_code") in {"REPEATED_READ", "REPEATED_NO_PROGRESS"}:
            tip = stall["guidance"].removeprefix(context["stall_feedback"]["guidance"]).strip()
            visible["stall_feedback"] = {k: v for k, v in stall.items() if k != "guidance"}
            if tip:
                visible["stall_feedback"]["guidance"] = tip
    finalization_guidance(visible, menu)
    return visible if context.get("pos_wink") else public_refs(visible, aliases)


def _visible_cli(action):
    """Keep receipt coordinates in the Host projection, never in the CLI response."""
    result = action.get("result")
    if action.get("name") != "read_cli" or not isinstance(result, dict):
        return action
    hidden = {
        "material_ref", "physical_reads", "stream", "start_byte", "end_byte", "next_byte",
        "partial_for", "byte_range", "window_truncated",
    }
    if result.get("raw_delivery") == "ATTACHED":
        hidden.add("raw_delivery")
    if not result.get("reused"):
        hidden.add("reused")
    return {**action, "result": {k: v for k, v in result.items() if k not in hidden}}


def _visible_history(messages, question):
    # IDs are scoped to a single assistant batch and can recur in later turns.
    queries = {}
    for message in messages:
        if message["role"] == "assistant":
            queries = {c["id"]: c["function"]["arguments"] for c in message.get("tool_calls", ())
                       if c["function"]["name"] == "query_topology"}
        elif message["role"] == "tool":
            call = message["tool_call_id"]
            if call in queries or '"read_cli"' in message["content"]:
                action = loads(message["content"])
                visible = (project_query(action, queries[call], question) if call in queries
                           else _visible_cli(action))
                if visible is not action:
                    message = {**message, "content": to_json(visible).decode()}
        yield message


def _visible_history_action(action, question):
    """Expose a feedback-contract tool's public ToolFeedback without host wrappers."""
    if action.get("name") == "query_topology":
        action = project_query(action, action.get("arguments", {}), question)
    if "outcome" not in action and "status" in action:
        value = dict(action)
    else:
        return action
    value.pop("resident_body", None)
    return value


def _observation_body(body, index):
    """Keep the selected text intact. Links describe whole spans, not delivery receipts."""
    first, last = body["line_range"]
    visible = {key: body[key] for key in (
        "observation_id", "device", "command", "stream", "line_range", "partial", "read_evidence",
    ) if key in body}
    visible["evidence_refs"] = [
        {"ref": row["evidence_id"], "line_range": row["line_range"]}
        for row in index
        if row["observation_id"] == body["observation_id"] and row["stream"] == body["stream"]
        and row["line_range"][0] <= last and first <= row["line_range"][1]
    ]
    visible["text"] = body["text"]
    return visible


def _model_projection(original, capability, question):
    projection = original.copy()
    projection.pop("_cognition_ids", None)
    if "topology" in original and capability in {SCOPING, GENERAL, VERIFIER}:
        graph, options = projection.pop(
            "_topology_display", (original["topology"], {"question": question}),
        )
        try:
            projection["topology"] = project_topology(graph, **options)
        except (KeyError, ValueError) as exc:
            raise ContractViolation("MODEL_INPUT_VIEW_CHANGED") from exc
    if original.get("native_history"):
        projection["native_history"] = list(_visible_history(original["native_history"], question))
    if original.get("feedback"):
        projection["feedback"] = [
            project_query(a, a.get("arguments", {}), question)
            if a.get("name") == "query_topology" else a for a in original["feedback"]
        ]
    if original.get("history_index"):
        projection["history_index"] = [
            {**record, "actions": [_visible_history_action(a, question) for a in record["actions"]]}
            for record in original["history_index"]
        ]
    if any(
        action["name"] == "read_cli"
        for record in original.get("history_index", ()) for action in record["actions"]
    ):
        projection["history_index"] = []
        # Folded CLI text is detached. Link it by action, like other detached bodies.
        bodies = list(original.get("resident_material", ()))
        pinned = (i for i, body in enumerate(bodies) if "material_ref" in body)
        for record in original["history_index"]:
            actions = []
            for ordinal, action in enumerate(record["actions"]):
                result = action.get("result")
                if (isinstance(result, dict) and result.get("resident_body")
                        and result.get("material_ref")):
                    i = next(pinned, None)
                    if i is None or bodies[i]["material_ref"] != result["material_ref"]:
                        raise ContractViolation("INVALID_NATIVE_HISTORY")
                    if action["name"] == "read_cli":
                        body = bodies[i].copy()
                        del body["material_ref"]
                        bodies[i] = {**body, "action": [record["sequence"], ordinal]}
                actions.append(_visible_cli(_visible_history_action(action, question)))
            projection["history_index"].append({**record, "actions": actions})
        if bodies:
            projection["resident_material"] = bodies
    if "observation_summary" in original:
        projection["observation_summary"] = visible_observations(original["observation_summary"])
    if original.get("evidence_index"):
        states = original["source_revision"]["presentation"]["evidence_states"]
        projection["evidence_index"] = [
            dict(row, consumption=state)
            for row, state in zip(original["evidence_index"], states, strict=True)
        ]
    if "evidence_bodies" in projection:
        bodies = projection.pop("evidence_bodies")
        projection["observation_bodies"] = [
            _observation_body(body, projection.get("evidence_index", ())) for body in bodies
        ]
    if original.get("undelivered"):
        projection["undelivered"] = [
            {k: v for k, v in row.items() if k not in {"byte_range", "restore"}}
            for row in original["undelivered"] if not row["ref"].startswith("window:")
        ]
    graph = original.get("cognition", {})
    aliases = {}
    if graph.get("relations"):
        rows = []
        for edge in graph["relations"]:
            row = edge.copy()
            aliases[edge["ref"]] = row["ref"] = row.pop("communication_id")
            rows.append(row)
        projection["cognition"] = {**graph, "relations": rows}
    if "material_refs" in original:
        projection["material_refs"] = [aliases.get(pin, topology_id(pin)) for pin in original["material_refs"]]
    return projection


def load_context(tx, case_id: str, actor: str, roles, authorize, resolve, project) -> dict:
    """Build one private model input using current authority, not the sender's receipts."""
    row = tx.instances(case_id)[actor]
    if not authorize(tx, case_id, actor, "invoke", row["capability"]):
        raise ContractViolation("POLICY_DENIED")
    relations = tx.relations(case_id)
    events = []
    workspace = Workspace(case_id, actor)
    pending = workspace.pending(tx)
    # Keep a root review in the next input even when other messages fill the inbox batch.
    pending.sort(key=lambda pair: pair[1]["kind"] != "coverage_review")
    owner, limits = tx.execution(case_id)
    batch = pending[:limits.get("inbox_capacity")]
    for sequence, event in batch:
        if "message_id" in event:
            message = recipient_message(tx, case_id, event["message_id"])
            if message["receiver"] != actor or not authorize(tx, case_id, actor, "receive", message["sender"]):
                raise ContractViolation("POLICY_DENIED")
            message = project_message(
                tx, case_id, message, lambda ref: resolve(tx, case_id, actor, ref), resolve,
            )
            events.append({"sequence": sequence, "message": message})
        else:
            events.append({"sequence": sequence, "system": system_view(tx, case_id, event, authorize=authorize)})
    known = delivered_requests(tx, case_id, actor)
    known.update(item["message"]["message_id"] for item in events if "message" in item)
    task = tx.get(case_id).task
    is_scoping = row["capability"] == SCOPING
    history = workspace.history(tx) if project else ()
    context = {
        "instance_handle": actor,
        "capability": row["capability"],
        "capabilities": [
            cap for cap in roles.ids() if authorize(tx, case_id, actor, "discover", cap)
        ],
        "owner": owner,
        "task": task.question,
        "readable_devices": sorted(task.readable_devices),
        "excluded_fault_targets": sorted(task.excluded_fault_targets),
        "fault_attribution_note": "Attribution exclusions do not prohibit authorized comparison reads.",
        "inbound": replyable_requests(tx, case_id, actor, known),
        "outbound": [ref for ref, (caller, _) in relations.items() if caller == actor],
        "events": events,
        "backlog": len(pending) - len(batch),
        "projection": project(tx, case_id, actor, history, events=events) if project else {},
    }
    if row["capability"] == GENERAL:
        context["reported_symptoms"] = {
            item.symptom_id: item.description for item in task.goal.symptoms
        }
        if task.output_spec:
            context["requested_output"] = task.output_spec.model_dump(mode="json", exclude_defaults=True)
    if "skill_catalog" in context["projection"]:
        context["skill_catalog"] = context["projection"].pop("skill_catalog")
    # Mark visible provenance on this wire without changing the authoritative message.
    if events:
        received = material_delivered(tx, case_id, actor) | set(context["projection"].get("material_refs", ()))
        for item in events:
            if message := item.get("message"):
                indirect = source_only_refs(message.get("references", ()), received)
                if indirect:
                    item["source_only_refs"] = indirect
    source = context["projection"].get("source_revision")
    journal = tx.diagnosis_events(case_id) if is_scoping or source else ()
    if is_scoping and (notice := topology_discovery_feedback(journal, actor)):
        context["investigation_feedback"] = notice
    if source and row["capability"] == GENERAL and not pending:
        if notice := diagnostic_read_feedback(history, journal, actor, row["task_id"], source):
            context["investigation_feedback"] = notice
    if source:
        feedback = repetition_feedback(
            history, journal=journal, actor=actor, task_id=row["task_id"],
            execution=source["execution"],
            cognition_ids=context["projection"].get("_cognition_ids"),
        )
        if feedback:
            context["repetition_feedback"] = feedback
    return context


def _relation_material(ref, *, structure, material, tx, case_id):
    if ref in structure:
        return topology_version(structure[ref])
    return material(tx, case_id, ref)


def _message_evidence(msg, state, current, incoming):
    """Resolve the assigned hypothesis and one incoming Claim hop for REQUEST."""
    pins = set()
    if msg.get("primitive") != "REQUEST":
        return pins
    if (target := msg.get("hypothesis")) in current:
        for edge in incoming.get(target, ()):
            src = edge.source
            if src.ref.startswith("E"):
                pins.add(src.ref)
            elif (claim := state.claims.get(src.ref)) and claim.version == src.version:
                pins.update(e.source.ref for e in incoming.get(f"{src.ref}@{src.version}", ())
                            if e.source.ref.startswith("E"))
    return pins


def _share_bodies(tx, case_id, actor, output, pins, refs, prepaid):
    """Stage each selected span independently, subject to the delivery budget."""
    bodies, ranges, captures = [], {}, {}
    budget = tx.budget(case_id)[1]
    turn = tx.instances(case_id)[actor]["turn"]
    attempt = current_attempt.get()
    reservation = attempt.reservation if attempt and attempt.turn == turn else turn

    held = budget.reservations.get(reservation, {})

    def available(resource):
        return budget.available(resource) + held.get(resource, 0)

    costs = {}
    for entry in output["evidence_index"]:
        pin = entry["evidence_id"]
        if pin not in pins:
            continue
        row, span, raw, start, end = evidence_coordinates(tx, case_id, pin)
        key = span.observation_id, span.stream, raw.digest
        interval = start, end
        source = Source(case_id, span.observation_id, raw.digest, span.stream)
        pieces = remaining(output["_allowed_ranges"], output["_coverage"], source, *interval)
        if not pieces:
            continue
        if key not in captures:
            if raw.captured_bytes > budget.available(BudgetResource.ARCHIVE_SCAN_BYTES):
                if attempt and attempt.number > 1:
                    raise ContractViolation("WORKING_SET_BUDGET_BLOCKED")
                output.setdefault("undelivered", []).append({
                    "ref": pin, "reason": "BUDGET_BLOCKED", "read_evidence": {"evidence_id": pin},
                })
                continue
            reserve_tool(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes},
                         uuid4().hex, settle=True)
            captures[key] = tx.raw_outputs(case_id).read_capture(
                raw.digest, raw.captured_bytes, account=lambda _: None,
            )
            budget = tx.budget(case_id)[1]
        capture = captures[key]
        if key not in ranges:
            ranges[key] = metered_ranges(tx, case_id, actor, span.observation_id, raw)
        prior = ranges[key]
        charge = {} if pin in prepaid else {
            BudgetResource.MODEL_RAW_BYTES: sum(
                b - a for s in pieces.spans for a, b in range_gaps((s.start, s.end), prior)
            ),
        }
        if any(costs.get(k, 0) + v > available(k) for k, v in charge.items()):
            if attempt and attempt.number > 1:
                raise ContractViolation("WORKING_SET_BUDGET_BLOCKED")
            output.setdefault("_budget_gaps", {})[pin] = pieces
            output.setdefault("_pending", {})[pin] = "BUDGET_BLOCKED"
            continue
        for k, v in charge.items():
            if v:
                costs[k] = costs.get(k, 0) + v
        if sum(s.end - s.start for s in pieces.spans) < interval[1] - interval[0]:
            for piece in pieces.spans:
                start = piece.start
                while start < piece.end:
                    end = min(piece.end, start + OBSERVATION_WINDOW_BYTES)
                    data = capture[start:end]
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError as error:
                        if end == piece.end or error.reason != "unexpected end of data":
                            raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from error
                        end = start + error.start
                        if end == start:
                            raise ContractViolation("ARCHIVE_INVALID_UTF8_RANGE") from error
                        text = capture[start:end].decode("utf-8")
                    body = {
                        "text": text, "start_byte": start, "end_byte": end,
                        "byte_range": [start, end],
                        "material_ref": window_ref(span.observation_id, start, end, span.stream),
                        **evidence_metadata(row, span),
                        "partial": True,
                        "read_evidence": {"evidence_id": pin},
                    }
                    if start == interval[0]:
                        body["partial_for"] = pin
                    record_coverage(body, output["_coverage"])
                    refs.add(body["material_ref"])
                    bodies.append(body)
                    prior.append((start, end, ""))
                    start = end
            continue
        data = capture[interval[0]:interval[1]]
        body = {**evidence_metadata(row, span), "material_ref": pin,
                "byte_range": list(interval), "text": data.decode("utf-8")}
        prior.append((*interval, ""))
        record_coverage(body, output["_coverage"])
        bodies.append(body)
        refs.add(body["material_ref"])
    if bodies:
        output.setdefault("evidence_bodies", []).extend(bodies)
    if costs:
        output["source_revision"]["delivery_cost"] = costs


def _project_evidence(tx, case_id, actor, output, refs, material, delivered, source_refs,
                      shared, chosen, searches):
    source_refs = source_refs | shared | chosen
    # Additional visible spans are locators only and never grant another actor a receipt.
    index = output.setdefault("evidence_index", [])
    indexed = {item["evidence_id"] for item in index}
    for pin in sorted(delivered | refs | source_refs):
        if pin.startswith("E") and pin not in indexed and material(tx, case_id, pin) == pin:
            index.append(evidence_metadata(*evidence_source(tx, case_id, pin)))
            indexed.add(pin)
    pins = shared & indexed
    if pins and output["_coverage"]:
        # Check the independent tool results before staging any automatic copies.
        slices = raw_spans(tx, case_id, projected_results(output, searches), refs)
        pins.difference_update(covered_spans(tx, case_id, slices, pins))
    if pins:
        _share_bodies(tx, case_id, actor, output, pins, refs, delivered | chosen)
    for body in output.get("evidence_bodies", ()):
        if "evidence_id" in body and not body.get("partial"):
            continue
        oid, stream = body["observation_id"], body["stream"]
        row = tx.observation(case_id, oid)
        raw = next(r for r in row.outputs if r.stream == stream)
        left, right = body["byte_range"]
        first, last, partial = tx.raw_outputs(case_id).window_lines(raw, left, right)
        body.update(device=row.device, command=row.command, line_range=[first, last])
        if partial:
            body["partial"] = True
    for pin, reason in output.pop("_pending", {}).items():
        span = tx.span(case_id, pin)
        for gap in outstanding_ranges(tx, case_id, actor, span, output["_coverage"]):
            output.setdefault("undelivered", []).append({
                "ref": pin, "reason": reason, "read_evidence": {"evidence_id": pin},
                "byte_range": list(gap),
            })


def project_context(tx, case_id: str, actor: str, history, *, events, snapshot, project_history,
                    material, skills, roles, authorize, state=None,
                    decision_source=None, logical_select=None) -> dict:
    """Read existing stores and return only references eligible for wire confirmation."""
    if state is None:
        state = checkpoint(tx, case_id, actor, decision_mode=decision_source is not None)
    decisions = state.get("_decisions")
    if decision_source is not None and (decisions is None or state.get("_revalidate")):
        inputs = decision_source(tx, case_id, actor)
        definition = roles.get(tx.instances(case_id)[actor]["capability"])
        if ("recall_context" not in definition.tool_tags
                or not authorize(tx, case_id, actor, "menu", "recall_context")
                or tx.budget(case_id)[1].remaining(BudgetResource.EVIDENCE_ACCESS) == 0):
            inputs = replace(inputs, recoverable=frozenset())
        if state.get("_revalidate"):
            if (decisions is None or inputs != decisions.inputs
                    or inputs.authorized != decisions.authorized
                    or inputs.allow_absent_content != decisions.allow_absent_content):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        else:
            decisions = freeze_decisions(tx, case_id, actor, inputs)
            state = {**state, "_decisions": decisions}
    elif state.get("_revalidate") and decisions is not None and decisions.inputs is not None:
        raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
    request = state.get("_request")
    if request is None or state.get("_revalidate"):
        request = freeze(tx, case_id, actor, events, roles, authorize, expected=request)
    choice, access = request.choice, request.access
    if choice.scope != (case_id, actor):
        raise PermissionDenied("WORKING_SET_SCOPE_MISMATCH")
    reductions = state.get("_reductions", ())
    omitted = checked_omissions(choice, access, reductions)
    state = {**state, "_allowed_ranges": choice.selected_ranges - omitted}
    native_replies = {}
    if decisions is not None:
        if "_replies" in state:
            native_replies = {k: v for k, v in state["_replies"].items()
                              if k not in state["folded"] or k in decisions.selection.protected}
        else:
            native_replies = prepare(tx, choice.scope, decisions, state["folded"])
        if state["folded"]:
            decisions = replace(decisions, selection=after_fold(
                decisions.history, decisions.authorized, decisions.selection, native_replies,
            ))
        # Apply folds once, by original identity. The legacy index builder must
        # neither re-fold protected turns nor substitute a previous representative.
        state = {**state, "_native_turns": native_replies, "folded": [], "compact": [],
                 "repeated_content_sources": {}}
    case, selection, observations = snapshot(tx, case_id)
    observations = [row for row in observations
                    if row.case_id == case_id and authorize_observation(case.task, row)]
    # Keep the prepared input stable across background commits. Revalidate all
    # original sources normally, excluding only Host captures added since preparation.
    late = frozenset()
    frozen = state.get("_capture_ids")
    epochs = current_epochs(tx, case_id).model_dump()
    journal = tx.diagnosis_events(case_id) if frozen is not None or (
        observations and all(epochs.values())
    ) else ()
    if frozen is not None:
        late = frozenset(e["observation_id"] for e in journal
                         if e["kind"] == "topology_capture" and e["observation_id"] not in frozen)
        observations = [o for o in observations if o.observation_id not in late]
        state = {**state, "_late_captures": late}
    instance = tx.instances(case_id)[actor]
    role = instance["capability"]
    structure = selection.citation_basis()
    output, refs, received = project_history(
        tx, case_id, actor, history, structure, state=state,
    )
    output["_allowed_ranges"] = state["_allowed_ranges"]
    if authorize(tx, case_id, actor, "menu", "read_observation"):
        material = evidence_locator
    locators = set()
    revision = RequestRevision(source_revision(tx, case_id), request, reductions)
    revision.capture_ids = (frozenset(o.observation_id for o in observations)
                            if logical_select else None)
    revision.decisions = decisions
    revision["origins"] = output.pop("_origins")
    execution = (tx.execution(case_id)[0], case.task.revision, epochs)
    revision["execution"] = sha256(dumps(execution).encode()).hexdigest()
    output["source_revision"] = revision
    output["skill_catalog"] = skills.catalog()
    chosen = output.pop("_selected")
    boundary = state
    units = output.pop("_units")
    sources = state.get("_materials") or material_sources(tx, case_id, actor)
    delivered, shared = set(sources[0]), sources[1].copy()

    def searches():
        return search_index(action for _, actions in history for action in actions)

    def presentation():
        output.pop("_allowed_ranges", None)
        blocked = output.pop("_budget_gaps", {})
        view = present(output, units, boundary)
        if view.get("evidence_index"):
            pins = set(view["material_refs"])
            slices = raw_spans(tx, case_id, projected_results(view, searches), pins)
            # An authorized locator can be fully present in this request's windows.
            # Only verified spans join the manifest used for delivery confirmation.
            indexed = {row["evidence_id"] for row in view["evidence_index"]}
            resident = set(covered_spans(tx, case_id, slices, pins | indexed))
            from anthill.host.grounding import received_content

            received = received_content(tx, case_id, actor)
            for row in view["evidence_index"]:
                pin = row["evidence_id"]
                if pin not in delivered and received(pin):
                    delivered.add(pin)
                row["referenceable"] = (
                    (pin in delivered or pin in resident) and material(tx, case_id, pin) == pin
                )
            view["material_refs"] = sorted(pins | resident)
            view["source_revision"]["presentation"]["evidence_states"] = [
                "RESIDENT" if pin in resident else
                "PREVIOUSLY_DELIVERED" if pin in delivered else "INDEX_ONLY"
                for pin in (row["evidence_id"] for row in view["evidence_index"])
            ]
        from anthill.context.working_set_facts import protection_rows

        validate_candidate(tx, choice, view, searches, access=access, reductions=reductions,
                           budget_gaps=blocked)
        if decisions is not None:
            if [key for key, _ in revision["units"]] != list(native_replies):
                raise ContractViolation("DECISION_NATIVE_MISMATCH")
            check_pending_saves(decisions, native_replies, view.get("diagnostic_coverage", ()))
            # Pairing and raw bytes were verified against the unmodified journal.
            # Only the assistant copy may change, before sealing the whole candidate.
            replies = iter(native_replies.values())
            view["native_history"] = [
                next(replies) if item["role"] == "assistant" else item
                for item in view["native_history"]
            ]
            fields, revision.coverage = investigation(
                decisions, native_replies, boundary.get("_investigation_sources")
            )
            view.update(fields)
        _omit_arguments(view, revision)
        if view.get("observation_summary") and all(epochs.values()):
            static_ids = {facts["observation_id"] for event in journal
                          if (facts := static_facts(event, epochs))}
            for row in view["observation_summary"]:
                if row["observation_id"] in static_ids:
                    row["_static"] = True
        observation_ranges(tx, case_id, actor, observations, view)
        manifest = revision["presentation"]
        manifest["ws_protected_before"] = protection_rows(choice.protected_before)
        for cut in reductions:
            for part in cut.removed.spans:
                oid = part.source.observation_id
                spans = []
                for pin in sorted(shared | chosen | locators):
                    bound = tx.span(case_id, pin)
                    if not bound or bound.observation_id != oid or bound.stream != part.source.stream:
                        continue
                    _, bound, raw, left, right = evidence_coordinates(tx, case_id, pin)
                    if raw.digest == part.source.blob_digest:
                        spans.append((pin, left, right))
                edges = {part.start, part.end}
                for _, left, right in spans:
                    edges.update(x for x in (left, right) if part.start < x < part.end)
                for start, end in pairwise(sorted(edges)):
                    bounds = [start, end]
                    if any(row["byte_range"][0] <= start and end <= row["byte_range"][1]
                           and row["ref"].startswith(f"window:{oid}:")
                           for row in manifest["outstanding"]):
                        continue
                    pin = next((p for p, left, right in spans
                                if left <= start < end <= right), None)
                    gap = {"ref": pin or f"window:{oid}:{start}:{end}",
                           "reason": "CONTEXT_LIMIT", "byte_range": bounds}
                    if pin:
                        gap["read_evidence"] = {"evidence_id": pin}
                    else:
                        gap["restore"] = {"observation": oid, "byte_range": bounds}
                    manifest["outstanding"].append(gap)
                    if cut.step == 7:
                        view.setdefault("undelivered", []).append(gap)
        revision.seal(view)
        return view

    incoming_evidence, by_message = set(), {}
    for event in events:
        msg = event.get("message", {})
        if msg.get("primitive") not in {"REQUEST", "HANDOFF", "REPORT"}:
            continue
        if msg.get("primitive") == "REPORT" and msg.get("body_withheld"):
            continue
        pins = {ref for ref in msg.get("references", ()) if ref.startswith("E")}
        if msg.get("verdict"):
            basis = tx.message(case_id, msg["message_id"], include_basis=True)["claim_basis"]
            for pin in msg.get("references", ()):
                pins.update(basis.get(pin, {}).get("evidence", ()))
        by_message[event["sequence"]] = pins
        incoming_evidence.update(pins)
    shared.update(incoming_evidence)
    if role not in {SCOPING, GENERAL, VERIFIER}:
        if "read_observation" in roles.get(role).tool_tags:
            output["observation_summary"] = observation_index(
                observations, actor=actor, verification=False,
            )
        if "read_evidence" in roles.get(role).tool_tags or chosen:
            _project_evidence(tx, case_id, actor, output, refs, material, delivered, locators,
                              shared, chosen, searches)
        output["material_refs"] = sorted(refs)
        return presentation()

    verification = role == VERIFIER
    state = load_task_graph(tx, case_id, actor)
    if state is not None:
        # Request-private source identity. Graph revisions need not advance the Case.
        revision.graph_basis = (
            state.task_id,
            tuple((ref, state.hypothesis(ref).version) for ref in state.hypothesis_refs),
            tuple((ref, claim.version) for ref, claim in state.claims.items()),
            tuple(edge.ref for edge in state.active_relations),
        )
    targets = assigned_hypotheses(tx, case_id, actor) if verification else set()
    requests = tx.relations(case_id)
    if verification:
        for event in events:
            message = event.get("message", {})
            rid = message.get("message_id")
            if (rid in requests and requests[rid][1] == actor
                    and formal_request(tx, case_id, rid)):
                if message.get("hypothesis"):
                    targets.add(message["hypothesis"])

    # Focus limits topology details, not the sources of current graph relations.
    messages = [event["message"] for event in events if event.get("message")]
    focus = {pin for msg in messages
             for pin in (*msg.get("targets", ()), *msg.get("references", ()))}
    handoff_refs = {ref for msg in (*messages, *received) if msg["primitive"] == "HANDOFF"
                    for ref in msg.get("references", ())}
    for message in received:
        if message["primitive"] == "REQUEST":
            if message["message_id"] in requests:
                focus.update(message.get("targets", ()))
                focus.update(message.get("references", ()))
        else:
            focus.update(message.get("references", ()))
    handoff = any(msg["primitive"] == "HANDOFF" for msg in messages)
    assigned = {pin: row for pin in targets if (row := state.pinned_hypothesis(pin))}
    inherited = ()
    if (verification and assigned and "read_observation" in roles.get(role).tool_tags
            and authorize(tx, case_id, actor, "menu", "read_observation")):
        rid = tx.active_request(case_id, actor)
        pin = tx.message(case_id, rid)["hypothesis"]
        candidates, pins = reassigned_investigation(
            tx, case_id, actor, rid, pin, revision["execution"],
        )
        inherited = recoverable_observations(case, observations, candidates)
        locators.update(pins)
    output["observation_summary"] = observation_index(
        observations, actor=actor, verification=verification, inherited=inherited,
    )
    if verification:
        targets.update(p for p in focus if p.startswith(("hyp:", "claim:")))
    topology_pins = {f"{key}@{topology_version(row)}": row for key, row in structure.items()}
    selected = focus & topology_pins.keys()
    if selected or assigned:
        nodes = {topology_pins[p]["id"] for p in selected if p.startswith("topology:node:")}
        for p in tuple(selected):
            if p.startswith("topology:edge:"):
                edge = topology_pins[p]
                nodes.update((edge["source"], edge["target"]))
        # Additional device details do not expand the original edge selection.
        fault_targets = {d for h in assigned.values() for d in h.fault_targets}
        details = nodes | focused_devices(selection, nodes, fault_targets, case.task.readable_devices)
        selected.update(p for p, row in topology_pins.items() if (
            row["id"] in details if p.startswith("topology:node:") else
            row["source"] in nodes and row["target"] in nodes
        ))
    source_refs = {pin for pin in focus if pin.startswith("E")}
    if role == SCOPING:
        # Only the exact disclosed Claim can contribute locators to this view.
        for pin in focus:
            if not pin.startswith("claim:"):
                continue
            if statement := statement_at(tx, case_id, actor, pin):
                source_refs.update(statement[2])
    for pin in selected:
        row = topology_pins[pin]
        supports = list(row["supports"])
        # A current or replayed HANDOFF exposes property sources as locators only.
        if pin in handoff_refs:
            for values in row.get("properties", {}).values():
                if isinstance(values, list):
                    supports.extend(value for value in values if isinstance(value, dict))
        for support in supports:
            source_refs.update(ref for ref in support.get("sources", ()) if ref.startswith("E"))

    def can_view(pin):
        # Graph evidence contributes a verified locator, never a raw delivery receipt.
        if pin.startswith("E"):
            return material(tx, case_id, pin) == pin
        return True

    def evidence_index(pin):
        try:
            return evidence_source(tx, case_id, pin)
        except (DomainError, KeyError):
            return None

    # Open requests retain their exact mechanism alongside the shared current graph.
    available = set(assigned)
    for pin in targets - available:
        key = pin.rpartition("@")[0]
        row = state.hypothesis(key) or state.claims.get(key)
        if row and pin == f"{key}@{row.version}":
            available.add(pin)
    relation_material = partial(_relation_material, structure=structure, material=material,
                                tx=tx, case_id=case_id)
    incoming = incoming_relations(state, relation_material) if role != SCOPING else {}
    dependencies = set()
    for event in events:
        message = event.get("message", {})
        pins = _message_evidence(message, state, available, incoming)
        # The assignment can outlive a grounding edge. Keep its evidence separate
        # from the current graph and recheck access before projecting it.
        if message.get("primitive") == "REQUEST" and message.get("hypothesis") in available:
            for root in request.facts.active:
                if root.kind == "assignment" and root.identity == message["message_id"]:
                    pins.update(pin for pin in root.assignment_pins - pins if can_view(pin))
        if pins:
            by_message[event["sequence"]].update(pins)
            dependencies.update(pins)
    revision["dependencies"] = [[seq, pin] for seq, pins in by_message.items() for pin in sorted(pins)]
    shared.update(dependencies)
    for pin, reason in boundary["pending"].items():
        if pin not in shared | chosen | refs and material(tx, case_id, pin) == pin:
            source_refs.add(pin)
            output.setdefault("_pending", {})[pin] = reason
    source_refs.update(locators)
    view = project_knowledge(
        role, topology=selection, state=state, can_view=can_view, targets=available, assigned=assigned,
        evidence_index=evidence_index, incoming=incoming,
    )
    output.update(view)
    if selected or handoff:
        output["topology"] = {
            "scope": "message_focus",
            "nodes": [topology_pins[p] for p in sorted(selected) if p.startswith("topology:node:")],
            "edges": [topology_pins[p] for p in sorted(selected) if p.startswith("topology:edge:")],
        }
        refs.update(selected)
    elif role == SCOPING:
        # Bind only displayed IDs to this turn. Overview rows are not detail receipts.
        visible = {entity_ref(kind, row["id"]) for kind in ("node", "edge")
                   for row in output["topology"][kind + "s"]}
        revision["handoff_pins"] = sorted(
            pin for pin in topology_pins if pin.rpartition("@")[0] in visible
        )
    if targets - available:
        output["unavailable_targets"] = sorted(targets - available)
    graph = output.get("cognition", {})
    aliases = ({ref: name for name, ref in state.communication_ids().items()} if state
               else disclosed_ids(tx, case_id, actor, events))
    if aliases:
        output["_cognition_ids"] = aliases
    for node in graph.get("nodes", ()):
        node["communication_id"] = aliases[node["ref"]]
    graph_pins = {node["version_ref"] for node in graph.get("nodes", ())}
    refs.update(graph_pins)
    if graph.get("relations"):
        ids = {ref: name for name, ref in state.relation_ids().items()}
        for edge in graph["relations"]:
            refs.add(edge["ref"])
            edge["communication_id"] = ids[edge["ref"]]
    if role == GENERAL:
        diagnostic = diagnosis_context(tx, case, actor, structure, state=state, graph_pins=graph_pins)
        output.update(diagnostic)
        refs.update(row["result_ref"] for row in diagnostic.get("diagnostic_coverage", ()))
    _project_evidence(tx, case_id, actor, output, refs, material, delivered, source_refs,
                      shared, chosen, searches)
    request = None
    if verification and assigned:
        active = tx.active_request(case_id, actor)
        if active in requests and formal_request(tx, case_id, active) in assigned:
            request = tx.message(case_id, active)
        # The first confirmed REQUEST may still be in this input's inbox.
        target = request["hypothesis"] if request else None
        if target is None and len(assigned) == 1:
            (target,) = assigned
        if target in graph_pins:
            graph["focus"] = public_refs({"ref": target}, aliases)["ref"]
    entries = ()
    if request or (role == GENERAL and owns_diagnostic_task(tx, case_id, actor)):
        entries = tx.ledger_entries(case_id, instance["task_id"])
        ledger = investigation_view(
            entries,
            delivered=delivered,
            assigned=assigned,
            request=request,
            graph=graph,
            evidence=output["evidence_index"],
        )
        if ledger or not request:
            output["diagnostic_ledger"] = ledger
    # The flat receipt rows above alone can bind versions and grant references.
    # Extra display rows must never enter refs, source_refs or the delivery archive.
    display_focus = focus
    fault_targets = ()
    if verification:
        display_focus = set()
        if request:
            fault_targets = assigned[request["hypothesis"]].fault_targets
            display_focus = {pin for msg in (*messages, *received)
                             if msg["message_id"] == request["message_id"]
                             for pin in (*msg.get("references", ()), *msg.get("targets", ()))}
    # Standalone GDA tasks without a Scoping handoff retain their case overview.
    transferred = any(msg["primitive"] == "HANDOFF" for msg in (*messages, *received))
    if role != GENERAL or selected or entries or transferred:
        output["_topology_display"] = select_topology(
            selection, topology_pins, role, focus=display_focus, question=case.task.question,
            readable=case.task.readable_devices, devices={entry["device"] for entry in entries},
            targets=fault_targets, handoff_domain=transferred,
        )
    if logical_select and (request or (role == GENERAL and (transferred or entries))):
        if request:
            domain = assignment_devices(tx, case_id, actor)
        else:
            graph, _ = output["_topology_display"]
            domain = {n["id"].upper() for n in graph["nodes"] if n["type"].lower() == "device"}
            domain.update(entry["device"] for entry in entries)
            domain.intersection_update(case.task.readable_devices)
        if domain:
            try:
                logical = logical_select(tx, case_id, late=late)
                candidates = project_logical(
                    logical, domain, "\n".join(s.description for s in case.task.goal.symptoms),
                    **query_hints(tx, case_id, actor),
                )
                # Normalize tuple endpoints and line refs before sealing the SDK view.
                output["logical_topology"] = loads(to_json(candidates))
            except BudgetExceeded:
                output["logical_topology"] = {
                    "status": "archive_scan_budget_exhausted",
                    "reason": "读取观测归档的预算已用尽，本次未能生成逻辑拓扑。",
                }
        else:
            output["logical_topology"] = {
                "status": "scope_unresolved",
                "reason": "尚未确定默认展示的设备范围，本次未生成逻辑拓扑。",
            }
    output["material_refs"] = sorted(refs)
    return presentation()


def bind_projection(context):
    """Seal the final public candidate after compression and reference translation."""
    revision = context["projection"].get("source_revision")
    if isinstance(revision, RequestRevision):
        revision.public_digest = _projection_digest(model_input(context))


def _projection_digest(context):
    frozen = [context[k] for k in ("owner", "capabilities", "inbound", "events", "projection")]
    return sha256(dumps(frozen, sort_keys=True).encode()).digest()


def _retired_queries(frozen, visible):
    """A topology revision can withdraw stale query receipts, never rewrite a tool body."""
    feedback = frozen.get("feedback", [])
    remaining = [r for r in feedback if r["name"] != "query_topology"]
    if visible.get("feedback", []) not in (feedback, remaining):
        return False
    old, new = frozen.get("native_history", []), visible.get("native_history", [])
    if len(old) != len(new):
        return False
    queries = set()
    for prior, current in zip(old, new, strict=True):
        if prior["role"] == "assistant":
            queries = {call["id"] for call in prior.get("tool_calls", ())
                       if call["function"]["name"] == "query_topology"}
        if prior != current and not (
            prior["role"] == "tool" and prior["tool_call_id"] in queries
            and current == {**prior, "content": '{"status":"HISTORICAL_SOURCE_UNAVAILABLE"}'}
        ):
            return False
    return True


def _shared_change(context, visible):
    frozen = context["projection"]
    before, after = frozen["source_revision"], visible["source_revision"]
    if (not isinstance(after, RequestRevision)
            or getattr(before, "public_digest", None) != _projection_digest(context)
            or before["case"] != after["case"] or before["execution"] != after["execution"]):
        return False
    # Private material must remain identical, except for withdrawn query results.
    shared = {"source_revision", "topology", "cognition", "evidence_index", "material_refs",
              "diagnostic_ledger"}
    topology_changed = before["topology"] != after["topology"]
    if topology_changed and _retired_queries(frozen, visible):
        shared.update(("feedback", "native_history"))
    if ({k: v for k, v in frozen.items() if k not in shared}
            != {k: v for k, v in visible.items() if k not in shared}):
        return False
    return (topology_changed or
            getattr(before, "graph_basis", None) != getattr(after, "graph_basis", None))


def assignment_changed(tx, case_id, actor, context):
    inbound = context["inbound"]
    if not inbound:
        return False
    if context["capability"] == VERIFIER:
        return tx.active_request(case_id, actor) not in inbound
    if context["capability"] == SCOPING:
        frozen = set(inbound)
        return frozen != set(replyable_requests(tx, case_id, actor, frozen))
    return False


def validate_projection(
    tx, case_id, actor, owner, context, resolve, authorize, project, *, refresh=False,
):
    """Refresh only the authorized ledger view, preserving the frozen batch and selection."""
    if assignment_changed(tx, case_id, actor, context):
        revision = context["projection"].get("source_revision")
        if (hasattr(revision, "public_digest")
                and revision.public_digest != _projection_digest(context)):
            raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        raise PermissionDenied("MODEL_ASSIGNMENT_CHANGED")
    pending = dict(tx.pending(case_id, actor))
    events = []
    messages = []
    for item in context["events"]:
        if item["sequence"] not in pending:
            raise PermissionDenied("MODEL_INPUT_CHANGED")
        stored_event = pending[item["sequence"]]
        if stored_event["kind"] == "coverage_review":
            if item.get("system") != stored_event:
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        if message := item.get("message"):
            stored = recipient_message(tx, case_id, pending[item["sequence"]]["message_id"])
            expected = project_message(
                tx, case_id, stored, lambda ref: resolve(tx, case_id, actor, ref), resolve,
            )
            messages.append((expected, message))
            if not authorize(tx, case_id, actor, "receive", expected["sender"]):
                raise PermissionDenied("MODEL_INPUT_POLICY_CHANGED")
            item = {**item, "message": expected}
        events.append(item)
    if context["owner"] != owner or any(
        not authorize(tx, case_id, actor, "discover", role) for role in context["capabilities"]
    ):
        raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
    projection = context["projection"]
    current = projection
    aliases = None
    if project:
        revision = projection.get("source_revision")
        if not isinstance(revision, RequestRevision):
            raise PermissionDenied("WORKING_SET_REQUIRED")
        decisions = revision.decisions
        state = checkpoint(tx, case_id, actor, decision_mode=decisions is not None)
        options = {"state": {**state, "_request": revision.request, "_decisions": decisions,
                             "_reductions": revision.reductions, "_revalidate": True,
                             "_capture_ids": revision.capture_ids}}
        current = project(
            tx, case_id, actor, tx.history(case_id, actor), events=events, **options,
        )
        if current.pop("skill_catalog", None) != context.get("skill_catalog"):
            raise PermissionDenied("MODEL_INPUT_SKILLS_CHANGED")
        if revision["presentation"].get("compact_logical"):
            if "functional" not in current.get("logical_topology", {}):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            current = compact_logical(current)
        level = projection.get("source_revision", {}).get("presentation", {}).get("ledger_level")
        if level is not None:
            if level not in (1, 2) or not current.get("diagnostic_ledger"):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            current = compact_ledger(current, level)
        aliases = current.get("_cognition_ids")
    for expected, message in messages:
        if public_refs(message_view(expected), aliases) != message:
            raise PermissionDenied("MODEL_INPUT_REPORT_CHANGED" if expected.get("verdict")
                                   else "MODEL_INPUT_REFERENCE_CHANGED")
    for pin in current.get("material_refs", ()):
        if pin.startswith("E"):
            try:
                evidence_source(tx, case_id, pin)
            except DomainError as exc:
                raise PermissionDenied("MODEL_INPUT_EVIDENCE_CHANGED") from exc
        elif pin.startswith(("hyp:", "claim:")) and resolve_target(tx, case_id, actor, pin) != pin:
            raise PermissionDenied("MODEL_INPUT_TARGET_UNAVAILABLE")
    if project:
        visible = public_refs(
            _model_projection(current, context["capability"], context["task"]), aliases,
        )
        if visible != projection:
            if visible | {"diagnostic_ledger": None} != projection | {"diagnostic_ledger": None}:
                if _shared_change(context, visible):
                    raise PermissionDenied("MODEL_INPUT_STALE")
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
            if not refresh:
                raise PermissionDenied("MODEL_INPUT_LEDGER_CHANGED")
        if refresh:
            return current
