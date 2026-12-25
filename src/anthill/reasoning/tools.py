"""Admit cognition writes and audit committed sources during recovery."""

from dataclasses import dataclass
from functools import cache, partial
from re import fullmatch

from pydantic import ValidationError
from hashlib import sha256

from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, bind_delivered_version
from anthill.evidence.anchors import span_bytes
from anthill.host.grounding import received_content, require_content
from anthill.host.history import (
    assigned_hypotheses,
    delivered_messages,
    delivery_receipt,
    material_delivered,
)
from anthill.host.policy import bind_topology, require_current_basis
from anthill.host.report_authority import current_reports
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.proposals import Proposal, RecordClaims, RetractRelation, ReviseHypothesis, UpdateClaim, UpdateHypothesis, compile_cognition, inline_sources, proposal_field
from anthill.tools.feedback import ToolFeedback
from anthill.reasoning.provenance import check_directions
from anthill.reasoning.records import BoundRef, Producer
from anthill.topology.pool import Edge, content
from anthill.topology.versions import entity_ref, topology_ref, topology_version


class UpdateClaimTool:
    name = "update_claim"
    input_model = UpdateClaim
    description = "Create or update grounded findings atomically. Check source meaning yourself."
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        return context.effect(lambda: self._validate_and_execute(arguments, context))

    def _validate_and_execute(self, arguments, context):
        try:
            proposal = self.input_model.model_validate(arguments)
        except ValidationError as error:
            return {"status": "FAILED", "errors": [
                {"path": _input_path(issue["loc"]), "message": issue["msg"]}
                for issue in error.errors()
            ]}
        return self._execute(proposal, context)

    def _execute(self, proposal, context):
        try:
            return context.public(context.update(proposal))
        except ReferenceIssue as error:
            return context.public({"status": "FAILED", "errors": [{
                "path": error.field, "message": error.guidance,
                **{key: error.details[key] for key in ("current_ref", "observation_id", "line_ranges")
                   if key in error.details},
            }]})


class UpdateHypothesisTool:
    name = "update_hypothesis"
    input_model = UpdateHypothesis
    description = "Create or revise up to eight fault hypotheses atomically."
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        return context.effect(lambda: self._validate_and_execute(arguments, context))

    def _validate_and_execute(self, arguments, context):
        try:
            proposal = self.input_model.model_validate(arguments)
        except ValidationError as error:
            return {"status": "FAILED", "errors": [
                {"path": _input_path(issue["loc"]), "message": issue["msg"]}
                for issue in error.errors()
            ]}
        return self._execute(proposal, context)

    def _execute(self, proposal, context):
        try:
            return context.public(context.update(proposal))
        except ReferenceIssue as error:
            message = error.guidance
            if error.details.get("allowed_fault_targets") is not None:
                message += " Allowed devices: " + ", ".join(error.details["allowed_fault_targets"])
            return context.public({"status": "FAILED", "errors": [{"path": error.field, "message": message, **(
                {"current_ref": error.details["current_ref"]} if "current_ref" in error.details else {}
            )}]})


def _input_path(location):
    result = ""
    for part in location:
        result += f"[{part}]" if isinstance(part, int) else ("." if result else "") + part
    return result or "$"


class RetractRelationTool:
    name = "retract_relation"
    input_model = RetractRelation
    description = "Retract an incorrect relation you created. Both endpoints and evidence remain."

    def execute(self, arguments, context):
        return context.effect(lambda: self._execute(arguments, context))

    def _execute(self, arguments, context):
        try:
            proposal = self.input_model.model_validate(arguments)
            return ToolFeedback(**context.retract(proposal))
        except ValidationError as error:
            issue = error.errors()[0]
            return ToolFeedback(status="FAILED", message=f"{_input_path(issue['loc'])}: {issue['msg']}")
        except ReferenceIssue as error:
            return ToolFeedback(status="FAILED", message=error.guidance)


@dataclass(frozen=True)
class HypothesisCapability:
    tx: object
    case_id: str
    actor: str
    snapshot: object
    material: object

    def effect(self, execute):
        turn = self.tx.instances(self.case_id)[self.actor]["turn"]
        owner, reply, finished = self.tx.turn(self.case_id, turn)
        ordinal = len(self.tx.actions(self.case_id, turn))
        assert owner == self.actor and reply and not finished and ordinal < len(reply["tool_calls"])
        call_id = reply["tool_calls"][ordinal]["id"]
        before = len(self.tx.diagnosis_events(self.case_id))
        result = execute()
        events = self.tx.diagnosis_events(self.case_id)
        new = [event for event in events[before:]
               if event["kind"] in {"cognition_committed", "relation_retracted"}]
        assert len(new) <= 1
        matches = [event for event in events if (
            event["kind"] == "cognition_committed"
            and event["payload"]["invocation"] == turn
            and event["payload"]["tool_call_id"] == call_id
        ) or (
            event["kind"] == "relation_retracted" and event.get("actor") == self.actor
            and event.get("turn") == turn and event.get("tool_call_id") == call_id
        )]
        assert len(matches) <= 1
        if new:
            assert matches and matches[0] == new[0]
        changed = (matches[0]["changed"] if matches[0]["kind"] == "cognition_committed"
                   else True) if matches else False
        assert type(changed) is bool
        return result, {"cognition_changed": changed}

    def update(self, proposal):
        return write_cognition(self.tx, self.case_id, self.actor, proposal,
                               snapshot=self.snapshot, material=self.material)

    def retract(self, proposal):
        return retract_relation(self.tx, self.case_id, self.actor, proposal)

    def public(self, result):
        from anthill.host.cognition_refs import public_refs
        state = load_task_graph(self.tx, self.case_id, self.actor)
        aliases = {ref: short for short, ref in state.communication_ids().items()}
        return public_refs(result, aliases)


def retract_relation(tx, case_id, actor, proposal):
    require_current_basis(tx, case_id, actor)
    state = load_task_graph(tx, case_id, actor)
    alias = proposal.relation_ref
    ref = state.relation_ids().get(alias)
    if ref not in material_delivered(tx, case_id, actor):
        raise ReferenceIssue("RELATION", "NOT_FOUND", "relation_ref", alias,
                             guidance=f"{alias} is not a delivered relation.")
    edge = next(r for r in state.relations if r.ref == ref)
    owner = edge.producer.instance_handle
    if owner != actor:
        role = edge.producer.role
        raise ReferenceIssue("RELATION", "OWNER_REQUIRED", "relation_ref", alias,
                             guidance=f"Only the originating {role} agent can retract {alias}. No change made.")
    turn = tx.instances(case_id)[actor]["turn"]
    owner, reply, finished = tx.turn(case_id, turn)
    ordinal = len(tx.actions(case_id, turn))
    assert owner == actor and reply and not finished and ordinal < len(reply["tool_calls"])
    call_id = reply["tool_calls"][ordinal]["id"]
    prior = [event for event in tx.cognition_events(case_id, state.task_id)
             if event["kind"] == "relation_retracted" and event.get("actor") == actor
             and event.get("turn") == turn and event.get("tool_call_id") == call_id]
    assert len(prior) <= 1
    if prior:
        assert prior[0]["relation_ref"] == ref and prior[0]["reason"] == proposal.reason
        return {"status": "RETRACTED"}
    changed = state.retract(ref, actor, proposal.reason)
    if changed:
        tx.record(case_id, kind="relation_retracted", task_id=state.task_id,
                  actor=actor, relation_ref=ref,
                  reason=proposal.reason, turn=turn, tool_call_id=call_id)
    return {"status": "RETRACTED" if changed else "UNCHANGED"}


def write_cognition(tx, case_id, actor, proposal: Proposal, *, snapshot, material):
    require_current_basis(tx, case_id, actor)
    return commit_cognition(
        tx, case_id, actor, proposal, material=material,
        topology_basis=lambda: snapshot(tx, case_id)[1].citation_basis(),
    )


def cognition_reference(error):
    return {
        "stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
        **({"reference": error.ref} if error.ref else {}),
        "message": error.guidance[:480], **{key: error.details[key] for key in (
            "allowed_fault_targets", "current_ref", "referenceable",
        ) if key in error.details},
    }


def cognition_rejection(feedback):
    errors = []
    for issue in feedback.get("detail") or ({"field_path": "$"},):
        field = issue.get("field_path") or "$"
        code = issue.get("code") or feedback["reason_code"]
        guidance = issue.get("next_step") or issue.get("message") or feedback.get("guidance") or (
            "Review the submitted fields and retry. Nothing from this batch was recorded."
        )
        if field.endswith(".reason") or issue.get("error_type") == "diagnosis_relation_reason_required":
            code, guidance = "RELATION_REASON_REQUIRED", "Explain why the finding supports or refutes the target."
        elif code.endswith("_STALE") and field in {"ref", "revise"}:
            code = "STALE_VERSION"
        elif code == "COGNITION_MATERIAL_NOT_DELIVERED":
            code = "SOURCE_UNAVAILABLE"
        errors.append({"field": field, "code": code, "guidance": guidance, **{
            key: issue[key] for key in ("allowed_fault_targets", "current_ref", "reference", "referenceable") if key in issue
        }})
    feedback["result"] = {
        "status": "REJECTED", "committed": False, "errors": errors,
        "message": "No changes from this call were recorded.",
    }


def _evidence_lines(tx, case_id, span):
    """Use only line selections attached to the committed Evidence receipt."""
    for event in tx.diagnosis_events(case_id):
        if event.get("kind") != "action" or event.get("name") != "record_evidence" or event.get("outcome") != "EXECUTED":
            continue
        result = event.get("feedback") or event.get("result") or {}
        if result.get("observation_id") != span.observation_id:
            continue
        refs = result.get("evidence_refs") or []
        if span.span_id not in refs:
            continue
        _, reply, _ = tx.turn(case_id, event["turn"])
        try:
            arguments = strict_json(reply["tool_calls"][event["ordinal"]]["function"]["arguments"])
            ranges = list(dict.fromkeys(tuple(item) for item in arguments["line_ranges"]))
            if (arguments.get("observation_id") != span.observation_id or len(refs) != len(ranges)
                    or any(len(row) != 2 or any(type(v) is not int for v in row)
                           or not 1 <= row[0] <= row[1] for row in ranges)):
                continue
            return [list(ranges[refs.index(span.span_id)])]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return None


def commit_cognition(tx, case_id, actor, proposal, *, material, topology_basis):
    capability = tx.instances(case_id)[actor]["capability"]
    producer = Producer(role=capability, instance_handle=actor)
    state = load_task_graph(tx, case_id, actor)
    if state is None:
        raise ContractViolation("DIAGNOSTIC_TASK_REQUIRED")
    delivered = material_delivered(tx, case_id, actor)
    versions = {}
    for pin in delivered:
        ref, sep, version = pin.rpartition("@")
        if ref.startswith(("hyp:", "claim:")) and sep and version.isdecimal():
            versions.setdefault(ref, set()).add(int(version))

    def bind_version(ref, field, expected, kind):
        try:
            return bind_delivered_version(
                ref, field, current=expected, delivered=versions, request={}, kind=kind,
            )
        except ReferenceIssue as error:
            candidate = f"{ref.partition('@')[0]}@{expected}"
            if error.code.endswith("_STALE") and candidate in delivered:
                error.details["current_ref"] = candidate
            raise

    topology_basis = cache(topology_basis)
    material = cache(material)

    def bound(ref, field):
        pin = bind_topology(tx, case_id, actor, ref, delivered, field=field)
        if pin:
            key, _, version = pin.rpartition("@")
            basis = topology_basis().get(key)
            if not basis or topology_version(basis) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, ref)
            return BoundRef(ref=key, version=version)
        return evidence(BoundRef(ref=ref, version=ref), field)

    def evidence(pin, field):
        ref = pin.ref
        if pin.version != ref or material(tx, case_id, ref) != ref:
            raise ReferenceIssue(
                "COGNITION_MATERIAL", "NOT_DELIVERED", field, ref,
                guidance=f"{ref} is unavailable. Use a current authorized Evidence ID or a delivered source.",
                details={"referenceable": False},
            )
        return pin

    def structure_version(ref):
        basis = topology_basis().get(ref)
        return topology_version(basis) if basis else None

    def validate_relations(commit, fields):
        check_directions(
            state, commit, fields, evidence, structure_version,
            partial(require_content, received_content(tx, case_id, actor)),
        )
        if not isinstance(proposal, UpdateClaim):
            return
        claims = {**state.claims, **{row.ref: row for row in commit.claims}}
        relations = (*state.active_relations, *(edge for edge in commit.relations
                      if edge.ref not in state.retracted))

        def factual(pin, seen):
            if pin in seen:
                return False
            claim = claims.get(pin.ref)
            if claim:
                if claim.version != pin.version:
                    return False
                return any(factual(edge.source, seen | {pin}) for edge in relations
                           if edge.target == pin and edge.relation == "GROUNDS")
            if topology_ref(pin.ref):
                return structure_version(pin.ref) == pin.version
            return pin.ref.startswith("E") and material(tx, case_id, pin.ref) == pin.version

        for edge in commit.relations:
            field = fields[edge]
            if (edge.relation == "GROUNDS" and edge.target.ref in {c.ref for c in commit.claims}
                    and edge.ref not in state.retracted and not factual(edge.source, set())):
                raise ReferenceIssue("CLAIM", "NO_EVIDENCE_BASIS", field, edge.source.ref,
                                     guidance="Use a current, valid factual source or grounded Claim.")
            if edge.relation in {"SUPPORTS", "REFUTES"} and not factual(edge.source, set()):
                raise ReferenceIssue("CLAIM", "NO_EVIDENCE_BASIS", field, edge.source.ref,
                                     guidance="Add a current factual source to this Claim before linking it.")

    def receipts(ref, field):
        if ref.startswith("E"):
            receipt = delivery_receipt(tx, case_id, actor, ref)
            return (receipt,) if receipt else ()
        return ()

    turn = tx.instances(case_id)[actor]["turn"]
    owner, reply, finished = tx.turn(case_id, turn)
    if owner != actor or finished or not reply:
        raise ContractViolation("INACTIVE_COGNITION_CALL")
    index = len(tx.actions(case_id, turn))
    call_identity = reply["tool_calls"][index]["id"]
    if isinstance(proposal, UpdateHypothesis):
        data = {"hypotheses": []}
        for row in proposal.hypotheses:
            item = row.model_dump(mode="json", exclude_unset=True)
            if "sources" in item:
                item["basis_refs"] = item.pop("sources")
            data["hypotheses"].append(item)
    elif isinstance(proposal, UpdateClaim):
        data = {"claims": [], "relations": []}
        inline = {}
        relation_paths = []
        for index, relation in enumerate(proposal.relations):
            if not fullmatch(r"(?:claim|hyp):[^@]+@[1-9][0-9]*", relation.target):
                raise ReferenceIssue("COGNITION_REF", "WRONG_TYPE", f"relations[{index}].target", relation.target,
                                     guidance="Use an exact delivered Claim or assigned Hypothesis version.")
            data["relations"].append({"source_ref": relation.source, "target_ref": relation.target,
                                      "relation": relation.relation, "reason": relation.reason})
            relation_paths.append(None)
        for index, row in enumerate(proposal.claims):
            for j, source in enumerate(row.sources):
                if source.startswith(("claim:", "hyp:")) and not fullmatch(r"claim:[^@]+@[1-9][0-9]*", source):
                    raise ReferenceIssue("CLAIM", "WRONG_TYPE", f"claims[{index}].sources[{j}]", source,
                                         guidance="Use an exact Claim version or factual evidence, not a hypothesis.")
            for j, relation in enumerate(row.relations):
                if not fullmatch(r"(?:claim|hyp):[^@]+@[1-9][0-9]*", relation.target):
                    raise ReferenceIssue("COGNITION_REF", "WRONG_TYPE", f"claims[{index}].relations[{j}].target", relation.target,
                                         guidance="Use an exact delivered Claim or assigned Hypothesis version.")
            item = row.model_dump(mode="json", exclude_unset=True, exclude={"relations"})
            if "sources" in item:
                item["basis_refs"] = item.pop("sources")
            if row.relations and "ref" not in item:
                item["ref"] = f"local:_update_claim_{index}"
            data["claims"].append(item)
            for j, relation in enumerate(row.relations):
                inline[len(data["relations"])] = index
                relation_paths.append((index, j))
                data["relations"].append({"source_ref": item["ref"], "target_ref": relation.target,
                                          "relation": relation.relation, "reason": relation.reason})
    else:
        data = compile_cognition(proposal)
    task = tx.get(case_id).task
    call = (turn, call_identity)
    previous = state.committed(call)
    if previous is not None and isinstance(proposal, (UpdateHypothesis, UpdateClaim)):
        events = tx.cognition_events(case_id, state.task_id)
        position = next(i for i, event in enumerate(events)
                        if event["kind"] == "cognition_committed"
                        and (event["payload"]["invocation"], event["payload"]["tool_call_id"]) == call)
        before = load_task_graph(tx, case_id, actor, events=events[:position])
    else:
        before = state
    prior = {ref: before.hypothesis(ref) for ref in before.hypothesis_refs}
    prior.update(before.claims)
    edges = before.relations
    reasons = {ref: before.explanation(ref, obj.version) for ref, obj in prior.items()
               if ref.startswith("hyp:")}
    try:
        commit = stage_cognition(
            state, data, producer=producer, tool_call=call,
            allowed_targets=task.allowed_fault_targets, resolve_material=bound,
            bind_version=bind_version, citation_receipts=receipts,
            assigned_hypotheses=assigned_hypotheses(tx, case_id, actor),
            inline_claim_sources=inline if isinstance(proposal, UpdateClaim) else inline_sources(proposal),
            validate_relations=validate_relations,
            strict_hypothesis_batch=isinstance(proposal, UpdateHypothesis),
            strict_claim_batch=isinstance(proposal, UpdateClaim),
        )
    except ReferenceIssue as error:
        if isinstance(proposal, UpdateClaim):
            if error.code == "EVIDENCE_CONTENT_REQUIRED":
                span = tx.span(case_id, error.ref)
                if span is not None:
                    error.details["observation_id"] = span.observation_id
                    if lines := _evidence_lines(tx, case_id, span):
                        error.details["line_ranges"] = lines
            error.field = error.field.replace(".basis_refs", ".sources")
            if error.field.startswith("relations["):
                number = int(error.field.partition("[")[2].partition("]")[0])
                suffix = error.field.split("].", 1)[1].removesuffix("_ref")
                if relation_paths[number] is None:
                    error.field = f"relations[{number}].{suffix}"
                else:
                    i, j = relation_paths[number]
                    error.field = f"claims[{i}].relations[{j}]" + (f".{suffix}" if suffix != "source" else "")
        else:
            if isinstance(proposal, UpdateHypothesis):
                error.field = error.field.replace(".basis_refs", ".sources")
                if match := fullmatch(r"hypotheses\[(\d+)\]\.fault_targets\[\d+\]", error.field):
                    targets = proposal.hypotheses[int(match[1])].fault_targets
                    if targets and error.ref in targets:
                        error.field = f"hypotheses[{match[1]}].fault_targets[{targets.index(error.ref)}]"
            else:
                error.field = proposal_field(proposal, error.field, error.ref)
        if (isinstance(proposal, RecordClaims) and error.field.startswith("relations[")
                and error.field.endswith((".source", ".target"))
                and sum(c.name == error.ref for c in proposal.claims) == 1):
            error.guidance = (
                f"{error.field} matches the local claim name '{error.ref}'. "
                f"Use 'local:{error.ref}' to reference that claim in this batch. "
                "No claims or relations were recorded."
            )
        raise
    if previous is None:
        changed = (
            any(prior.get(row.ref) != row for row in (*commit.hypotheses, *commit.claims))
            or edges != state.relations
            or any(reasons.get(ref) != reason for ref, reason in commit.explanations.items())
        )
        relations_added = len(set(state.relations) - set(edges))
        tx.record(case_id, kind="cognition_committed", task_id=state.task_id,
                  changed=changed,
                  relations_added=relations_added, payload=commit.model_dump(mode="json"))
    else:
        event = next(e for e in tx.cognition_events(case_id, state.task_id)
                     if e["kind"] == "cognition_committed"
                     and (e["payload"]["invocation"], e["payload"]["tool_call_id"]) == call)
        changed, relations_added = event["changed"], event.get("relations_added", 0)
    if isinstance(proposal, UpdateClaim):
        result = {"status": "RECORDED" if changed else "UNCHANGED",
                  "claims": [f"{row.ref}@{row.version}" for row in commit.claims],
                  "relations_added": relations_added}
        if any(edge.ref in before.retracted for edge in commit.relations):
            result["message"] = ("Previously retracted sources or links remain inactive. "
                                 "Add a different valid source or create a revised Claim if needed.")
        return result
    if isinstance(proposal, UpdateHypothesis):
        results = []
        for item, row in zip(proposal.hypotheses, commit.hypotheses):
            old = prior.get(row.ref)
            pin = f"{row.ref}@{row.version}"
            if item.ref is None and old:
                outcome = "UNCHANGED"
            elif not old:
                outcome = "CREATED"
            elif row.version != old.version:
                outcome = "REVISED"
            elif (reasons.get(row.ref) != commit.explanations.get(row.ref, reasons.get(row.ref))
                  or any(edge not in edges and edge.target.ref == row.ref for edge in commit.relations)):
                outcome = "UPDATED"
            else:
                outcome = "UNCHANGED"
            result = {"ref": pin, "outcome": outcome}
            if item.ref is None and old:
                result["message"] = "This hypothesis already exists; specify its current ref to update it."
            results.append(result)
        return {"status": "UPDATED" if any(r["outcome"] != "UNCHANGED" for r in results) else "UNCHANGED",
                "hypotheses": results}
    receipt = {
        "status": "RECORDED" if changed else "UNCHANGED",
        **({"relations_added": relations_added} if commit.claims or commit.relations else {}),
        "hypotheses": [f"{h.ref}@{h.version}" for h in commit.hypotheses],
        "claims": [f"{claim.ref}@{claim.version}" for claim in commit.claims],
    }
    if not changed:
        receipt.update(relations_added=0, message="Already recorded. No new knowledge was created.")
    if isinstance(proposal, ReviseHypothesis):
        [current] = receipt["hypotheses"]
        [row] = commit.hypotheses
        previous_pin = f"{row.ref}@{prior[row.ref].version}"
        confirmed = dict(delivered_messages(tx, case_id, actor))
        structure = topology_basis() if any(topology_ref(e.source.ref) for e in state.relations) else {}
        reviews = current_reports(
            tx, case_id, actor, state,
            topology_version=lambda ref: topology_version(structure[ref]) if ref in structure else None,
        )
        receipt.update(
            previous=previous_pin, current=current, relations_added=relations_added,
            applicable_reports=[mid for mid, pin in reviews
                                if pin == current and pin in confirmed.get(mid, ())],
            message=(f"{current} recorded. Reports bound to {previous_pin} do not transfer."
                     if current != previous_pin else f"{current} retained. No new version was created."),
        )
    if any(edge.ref in state.retracted for edge in commit.relations):
        receipt["message"] = "Previously retracted links remain inactive. " + receipt.get("message", "")
    return receipt


def recover_cognition(tx, case_id):
    """Audit original references without applying today's epochs or read grants."""

    events = tx.diagnosis_events(case_id)
    parties = tx.instances(case_id)
    agents = {row["task_id"]: actor for actor, row in parties.items() if row["task_id"]}
    for event in events:
        if event["kind"] not in {"cognition_committed", "relation_retracted"}:
            continue
        if event.get("task_id") not in agents:
            raise ContractViolation("COGNITION_PRODUCER_MISMATCH")
        if event["kind"] == "relation_retracted":
            continue
        commit = event["payload"]
        actor = commit["producer"]["instance_handle"]
        try:
            turn_actor, reply, _ = tx.turn(case_id, commit["invocation"])
        except KeyError:
            raise ContractViolation("COGNITION_CALL_MISSING") from None
        if turn_actor != actor or not reply or not any(
            call["id"] == commit["tool_call_id"] for call in reply["tool_calls"]
        ):
            raise ContractViolation("COGNITION_CALL_MISMATCH")
    states = {}
    for task_id, agent in agents.items():
        state = load_task_graph(tx, case_id, agent)
        _audit_sources(tx, case_id, state)
        states[task_id] = state
    return states


def _audit_sources(tx, case_id, state):
    for edge in state.relations:
        ref, version = edge.source.ref, edge.source.version
        if ref.startswith("claim:"):
            continue
        pin = ref if ref.startswith("E") else f"{ref}@{version}"
        actor = edge.producer.instance_handle
        if not ref.startswith("E") and pin not in material_delivered(tx, case_id, actor):
            raise ContractViolation("COGNITION_MATERIAL_NOT_DELIVERED")
        if topology_ref(ref):
            entity = tx.topology_at(case_id, pin)
            valid = (entity and entity_ref("edge" if isinstance(entity, Edge) else "node", entity.id) == ref
                     and topology_version(content(entity)) == version)
        else:
            span = tx.span(case_id, ref)
            row = tx.observation(case_id, span.observation_id) if span else None
            raw = next((r for r in row.raw_output_refs if r.stream == "stdout"
                        and r.digest == span.blob_digest), None) if row else None
            receipts = edge.citation_receipt_ids
            valid = (raw and ref == span.span_id == version and span.end_byte <= raw.captured_bytes
                     and (not receipts or receipts == (delivery_receipt(tx, case_id, actor, ref),)))
            if valid:
                data = span_bytes(tx.raw_outputs(case_id), raw, span)
                valid = sha256(data).hexdigest() == span.slice_digest
        if not valid:
            raise ContractViolation("COGNITION_SOURCE_CORRUPT")
