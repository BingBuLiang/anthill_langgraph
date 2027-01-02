"""Admit cognition writes and audit committed sources during recovery."""

from dataclasses import dataclass
from functools import cache, partial
from re import fullmatch

from pydantic import TypeAdapter, ValidationError
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue, bind_delivered_version
from anthill.evidence.sources import evidence_source, validation_sources
from anthill.host.grounding import content_receipt, require_content
from anthill.host.history import (
    assigned_hypotheses,
    delivered_messages,
    delivery_receipt,
    material_delivered,
)
from anthill.host.policy import bind_topology, device_id, require_current_basis
from anthill.host.report_authority import current_reports
from anthill.reasoning.claim_batch import ClaimBatch
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.proposals import (
    HypothesisUpdate, Proposal, RecordClaims, RetractRelation, ReviseHypothesis,
    UpdateClaim, UpdateHypothesis, compile_cognition, inline_sources, proposal_field,
)
from anthill.tools.feedback import ToolFeedback
from anthill.reasoning.provenance import check_directions
from anthill.reasoning.records import BoundRef, Producer
from anthill.topology.pool import Edge, content
from anthill.topology.versions import entity_ref, topology_ref, topology_version


class UpdateClaimTool:
    name = "update_claim"
    input_model = UpdateClaim
    description = (
        "Create or update up to 8 Claims. Check each factual detail against the cited sources. "
        "Narrow the Claim or add sources if any part lacks support. Omit unused fields. "
        "Reuse prior findings by exact version. Split only independently useful judgments. "
        "Use local:name within this call only. Retry only failed or blocked items, replacing successful "
        "local references with returned versions. For a failed link alone use the returned ref.\n"
        'Evidence: {"claims":[{"statement":"Port is down.","sources":["E1"]}]}\n'
        'Claim: {"claims":[{"statement":"Port cannot forward.","sources":["C1@1"]}]}\n'
        'Combined: {"claims":[{"statement":"Neither uplink forwards.","sources":["C1@1","C2@1"]},'
        '{"statement":"Backup is also down.","sources":["C1@1","E2"]}]}\n'
        'Chain: {"claims":[{"name":"a","statement":"Port disabled.","sources":["E1"]},'
        '{"name":"b","statement":"Link unavailable.","sources":["local:a"]},'
        '{"statement":"Only path unavailable.","sources":["local:b","E2"],"relations":['
        '{"target":"H1@1","relation":"SUPPORTS","reason":"No alternate path."}]}]}\n'
        'Revise: {"claims":[{"ref":"C1@1","statement":"Port is up.","sources":["E3"]}]}\n'
        'Link only: {"claims":[{"ref":"C1@1","relations":[{"target":"H1@1","relation":"REFUTES",'
        '"reason":"Port is up."}]}]}\n'
        'Direct Evidence: {"relations":[{"source":"E1","target":"H1@1","relation":"SUPPORTS",'
        '"reason":"Port disabled."}]}'
    )
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        return context.effect(lambda: self._validate_and_execute(arguments, context))

    def _validate_and_execute(self, arguments, context):
        try:
            batch = ClaimBatch(arguments)
        except ValueError as error:
            return {"status": "FAILED", "errors": [{"path": "$", "message": str(error)}]}
        if not batch.rows and not batch.links:
            feedback = batch.feedback()
            return context.public(feedback) if any("reference" in e for e in batch.errors) else feedback
        return context.public(context.update(batch))


class UpdateHypothesisTool:
    name = "update_hypothesis"
    input_model = UpdateHypothesis
    description = (
        "Create or revise exactly one fault hypothesis per call. A hypothesis is a working explanation, "
        "not a final diagnosis. Omit unused fields; never pass null.\n"
        "Create: provide a non-empty mechanism and omit ref. All other fields are optional.\n"
        '{"hypotheses":[{"mechanism":"A firewall rule may block DNS replies, causing lookups to time out."}]}\n'
        "Update: copy the exact current ref from the tool result and supply at least one edit: "
        "mechanism, rationale, fault_targets, or sources. A ref alone is not enough. "
        "If supplied, mechanism and rationale must be non-empty.\n"
        '{"hypotheses":[{"ref":"H1@1","rationale":"DNS requests reach the server, but replies never reach the client."}]}'
    )
    foldable = True
    resident_fields = ()

    def execute(self, arguments, context):
        return context.effect(lambda: self._validate_and_execute(arguments, context))

    def _validate_and_execute(self, arguments, context):
        try:
            proposal = self.input_model.model_validate(arguments)
        except ValidationError as error:
            rows = arguments.get("hypotheses") if isinstance(arguments, dict) else None
            errors = _hypothesis_input_errors(rows, error)
            if not isinstance(rows, (list, tuple)) or not any(
                isinstance(row, dict) and row.keys() & {"ref", "fault_targets", "sources"}
                for row in rows
            ):
                return {"status": "FAILED", "errors": errors}
            # Check independent references even when another field failed schema validation.
            proposal = _InvalidHypothesis(rows, errors)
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


@dataclass(frozen=True)
class _InvalidHypothesis:
    rows: list | tuple
    errors: list


def _hypothesis_input_errors(rows, error):
    issues = error.errors()
    errors = []
    if isinstance(rows, (list, tuple)):
        # Tuple length checks count successfully parsed rows and may hide later errors.
        issues = [issue for issue in issues if issue["loc"][:1] != ("hypotheses",)]
        if len(rows) != 1:
            errors.append({"path": "hypotheses", "message": "Submit one hypothesis per call."})
        try:
            TypeAdapter(tuple[HypothesisUpdate, ...]).validate_python(rows)
        except ValidationError as item_error:
            for issue in item_error.errors():
                issues.append(dict(issue, loc=("hypotheses", *issue["loc"])))
        for i, row in enumerate(rows):
            if not isinstance(row, dict) or any(e["loc"] == ("hypotheses", i) for e in issues):
                continue
            if "ref" not in row and "mechanism" not in row:
                errors.append({"path": f"hypotheses[{i}]",
                               "message": "Supply a mechanism to create a hypothesis."})
            elif not row.keys() & {"mechanism", "rationale", "fault_targets", "sources"}:
                errors.append({"path": f"hypotheses[{i}]",
                               "message": "Include at least one edit with the hypothesis ref."})
    for issue in issues:
        loc = issue["loc"]
        message = issue["msg"]
        if loc[-1:] == ("ref",) and issue["type"] != "extra_forbidden":
            message = "Copy the current ref (H1@1) from the result or omit ref to create."
        elif issue["type"] == "extra_forbidden":
            message = "Remove this unsupported field."
        errors.append({"path": _input_path(loc), "message": message})
    return errors


def _hypothesis_errors(rows, state, producer, allowed, bind_version, bound):
    errors = []

    def report(path, message, **details):
        errors.append({"path": path, "message": message, **details})

    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        path = f"hypotheses[{i}]"
        ref = row.get("ref")
        old = None
        if isinstance(ref, str) and fullmatch(r"hyp:[^@]+@[1-9][0-9]*", ref):
            old = state.hypothesis(ref.partition("@")[0])
            if not old or old.producer != producer:
                old = None
                report(path + ".ref", "Copy a current ref (H1@1) you created in this task.")
            else:
                try:
                    bind_version(ref, path + ".ref", old.version, "HYPOTHESIS")
                except ReferenceIssue as error:
                    current = error.details.get("current_ref")
                    report(error.field, "Copy the current delivered hypothesis version.",
                           **({"current_ref": current} if current else {}))
                    old = None

        targets = row.get("fault_targets")
        if isinstance(targets, (list, tuple)):
            for j, target in enumerate(targets):
                if isinstance(target, str) and target and device_id(target, allowed) not in allowed:
                    report(f"{path}.fault_targets[{j}]",
                           f"{target} is outside the fault scope. Remove it."
                           + (" Allowed devices: " + ", ".join(sorted(allowed)) if allowed else ""))

        if old:
            mechanism = row.get("mechanism", old.mechanism)
            devices = row.get("fault_targets", old.fault_targets)
            if (isinstance(mechanism, str) and isinstance(devices, (list, tuple))
                    and all(isinstance(d, str) and d in allowed for d in devices)):
                desired = (mechanism.strip(), tuple(sorted(set(devices))))
                for key in state.hypothesis_refs:
                    other = state.hypothesis(key)
                    if key != old.ref and (other.mechanism, other.fault_targets) == desired:
                        report(path, "This edit duplicates an existing hypothesis. Reuse that "
                               "hypothesis or distinguish the mechanism or fault targets.")
                        break

        sources = row.get("sources")
        if not isinstance(sources, (list, tuple)):
            continue
        for j, source in enumerate(sources):
            if not isinstance(source, str) or not source or len(source) > 400:
                continue
            field = f"{path}.sources[{j}]"
            if fullmatch(r"O[0-9]+", source):
                report(field, f"{source} is an Observation ID. Use record_evidence with "
                       "observation_id and global line_ranges, then cite the returned Evidence ID. "
                       "You can omit sources when creating a hypothesis.")
                continue
            if source.startswith(("hyp:", "local:")) or fullmatch(r"H[0-9]+(@[0-9]+)?", source):
                report(field, "Invalid hypothesis source. Cite an Evidence ID (E1), "
                       "a delivered Claim version (C1@1), or a delivered topology ID.")
                continue
            try:
                if source.startswith("claim:"):
                    claim = state.claims.get(source.partition("@")[0])
                    if not claim:
                        report(field, "Copy an exact delivered Claim version (C1@1).")
                        continue
                    bind_version(source, field, claim.version, "CLAIM")
                else:
                    bound(source, f"{path}.basis_refs[{j}]")
            except ReferenceIssue as error:
                message = error.guidance
                if error.code == "COGNITION_MATERIAL_NOT_DELIVERED":
                    message = (f"{source} is unavailable. Use search_evidence to find an "
                               "Evidence ID, or copy a delivered Claim version or topology ID.")
                current = error.details.get("current_ref")
                report(field, message, **({"current_ref": current} if current else {}))
    return errors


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
    receipt_for = content_receipt(tx, case_id, actor)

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

    def received(ref, result_ref=None):
        return receipt_for(ref, result_ref) is not None

    def validate_relations(commit, fields):
        check_directions(
            state, commit, fields, evidence, structure_version,
            partial(require_content, received,
                    lookup=validation_sources(tx, case_id)),
        )
        if not isinstance(proposal, ClaimBatch):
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
            receipt = receipt_for(ref, None)
            return (receipt,) if receipt else ()
        return ()

    turn = tx.instances(case_id)[actor]["turn"]
    owner, reply, finished = tx.turn(case_id, turn)
    if owner != actor or finished or not reply:
        raise ContractViolation("INACTIVE_COGNITION_CALL")
    index = len(tx.actions(case_id, turn))
    call_identity = reply["tool_calls"][index]["id"]
    if isinstance(proposal, UpdateClaim):
        proposal = ClaimBatch(proposal.model_dump(mode="json", exclude_unset=True))
    if isinstance(proposal, ClaimBatch):
        call = (turn, call_identity)
        if state.committed(call):
            event = next(e for e in tx.cognition_events(case_id, state.task_id)
                         if e["kind"] == "cognition_committed" and e["payload"]["invocation"] == turn
                         and e["payload"]["tool_call_id"] == call_identity)
            if event.get("batch_digest") != proposal.digest:
                raise ContractViolation("COGNITION_CALL_CONFLICT")
            return event["batch_feedback"]

        def content_details(ref):
            _, span = evidence_source(tx, case_id, ref)
            return dict(observation_id=span.observation_id, line_ranges=[[span.start_line, span.end_line]])

        stage = partial(stage_cognition, state, producer=producer, tool_call=call,
                        allowed_targets=(), resolve_material=bound,
                        citation_receipts=receipts, assigned_hypotheses=assigned_hypotheses(tx, case_id, actor))
        prior, edges = dict(state.claims), state.relations
        commit = proposal.stage(state, stage, validate_relations, content_details, bind_version)
        result = proposal.feedback(commit, prior, edges, state.retracted)
        if commit:
            changed = bool(result["relations_added"] or any(prior.get(c.ref) != c for c in commit.claims))
            tx.record(case_id, kind="cognition_committed", task_id=state.task_id, changed=changed,
                      relations_added=result["relations_added"], payload=commit.model_dump(mode="json"),
                      batch_digest=proposal.digest, batch_feedback=result)
        return result

    task = tx.get(case_id).task
    call = (turn, call_identity)
    previous = state.committed(call)
    if isinstance(proposal, _InvalidHypothesis):
        errors = _hypothesis_errors(proposal.rows, state, producer, task.allowed_fault_targets,
                                    bind_version, bound)
        return {"status": "FAILED", "errors": errors + proposal.errors}
    if isinstance(proposal, UpdateHypothesis):
        data = proposal.model_dump(mode="json", exclude_unset=True)
        for item in data["hypotheses"]:
            if "fault_targets" in item:
                item["fault_targets"] = [device_id(d, task.allowed_fault_targets)
                                         for d in item["fault_targets"]]
        if previous is None:
            bound = cache(bound)
            errors = _hypothesis_errors(data["hypotheses"], state, producer,
                                        task.allowed_fault_targets, bind_version, bound)
            if errors:
                return {"status": "FAILED", "errors": errors}
        for item in data["hypotheses"]:
            if "sources" in item:
                item["basis_refs"] = item.pop("sources")
    else:
        data = compile_cognition(proposal)
    if previous is not None and isinstance(proposal, UpdateHypothesis):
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
            inline_claim_sources=inline_sources(proposal),
            validate_relations=validate_relations,
            strict_hypothesis_batch=isinstance(proposal, UpdateHypothesis),
        )
    except ReferenceIssue as error:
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
            try:
                _, span = evidence_source(tx, case_id, ref)
                receipts = edge.citation_receipt_ids
                valid = (ref == span.span_id == version
                         and (not receipts or receipts == (delivery_receipt(tx, case_id, actor, ref),)))
            except (DomainError, KeyError):
                valid = False
        if not valid:
            raise ContractViolation("COGNITION_SOURCE_CORRUPT")
