"""Case result admission, separate from generic transport and terminal persistence."""

from functools import partial
from hashlib import sha256
from re import fullmatch
from secrets import token_urlsafe

from pydantic import ValidationError

from anthill.case.decision import TERMINAL_PROPOSAL, candidate_for, evaluate_response
from anthill.case.decision_basis import index_cited_claims
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import (
    DiagnosisBasisBinding, DiagnosisDecision, DiagnosisDecisionProposal, SymptomExplanation,
)
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.ctbench.output import scoring_line
from anthill.evidence.decision_basis import bind_source, evidence_version
from anthill.evidence.references import ReferenceIssue, evidence_pin
from anthill.evidence.epochs import current_epochs
from anthill.host.decision_sources import evidence_source, response_sources
from anthill.host.history import material_delivered
from anthill.host.report_authority import (
    current_evaluations,
    evaluation_delivered,
    require_selected_evaluations,
)
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.provenance import structural_dependencies, trace
from anthill.reasoning.records import BoundRef
from anthill.topology.versions import topology_ref, topology_version


def _structure_version(tx, state, topology_basis):
    structures = topology_basis(tx) if topology_basis and any(
        topology_ref(e.source.ref) for e in state.relations
    ) else {}

    def structure_version(ref):
        return topology_version(structures[ref]) if ref in structures else None

    return structure_version


def _version_binder(received):
    def bind_version(ref, field, version, kind):
        key = ref.rsplit("@", 1)[0]
        if ref != f"{key}@{version}" or ref not in received:
            raise ContractViolation(f"{kind}_VERSION_NOT_CURRENT_OR_DELIVERED")
        return key

    return bind_version


def propose_result(tx, case_id, actor, action, *, topology_basis=None):
    """Publish the Agent's structured anchors and reasoning without ending the task."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(action)
    _validate(tx, case_id, actor, action, topology_basis)
    proposal = action.model_dump(mode="json")
    for row in tx.diagnosis_events(case_id):
        if row["kind"] == "result_proposed" and row["actor"] == actor and row["proposal"] == proposal:
            return row["ref"]
    ref = f"result:{token_urlsafe(9)}"
    tx.record(case_id, kind="result_proposed", actor=actor, ref=ref, proposal=proposal)
    return ref


def _validate(tx, case_id, actor, action, topology_basis, result_ref=None):
    """Bind one RCA on the caller's snapshot, without requiring whole-task coverage."""
    case = tx.get(case_id)
    epochs = current_epochs(tx, case_id)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    received = material_delivered(tx, case_id, actor)

    structure_version = _structure_version(tx, state, topology_basis)
    current = current_evaluations(tx, case_id, actor, state, topology_version=structure_version)
    delivered = {ref for ref in current if evaluation_delivered(tx, case_id, actor, ref)}
    stamped_evidence = evidence_version(epochs, tx.evidence(case_id))

    bind_version = _version_binder(received)

    def adopt_evaluation(ref, field):
        if ref not in delivered:
            raise ContractViolation("RCA_EVALUATION_NOT_CITED_OR_DELIVERED")
        evaluation = current[ref]
        target = evaluation["target_ref"]
        key = target.rsplit("@", 1)[0]
        subject = state.hypothesis(key) or state.claims.get(key)
        version = getattr(subject, "version", None)
        if target != f"{key}@{version}":
            raise ContractViolation("RCA_EVALUATION_TARGET_MISMATCH")
        if evaluation["source_pins"]:
            return DiagnosisBasisBinding(
                reference=ref,
                sources=tuple(
                    bind_source(*evidence_source(tx, case_id, source, epochs=epochs))
                    for source in evaluation["source_pins"]
                ),
            )
        return None

    def material(ref):
        if topology_ref(ref):
            return structure_version(ref)
        if not ref.startswith(("ev:", "span:")):
            return None
        try:
            record, _, span = evidence_source(tx, case_id, ref, epochs=epochs)
        except DomainError:
            return None
        return span.span_id if span else evidence_pin(record)

    def require_evaluations(target, refs, field):
        ref, version = target.rsplit("@", 1)
        for dependency in structural_dependencies(state, BoundRef(ref=ref, version=int(version))):
            if structure_version(dependency.ref) != dependency.version:
                raise ContractViolation("RCA_STRUCTURE_STALE")
        require_selected_evaluations(
            target, refs, field, current=current, delivered=delivered
        )
        for edge in state.relations:
            if edge.relation != "REFUTES" or f"{edge.target.ref}@{edge.target.version}" != target:
                continue
            source = state.claims.get(edge.source.ref)
            if (source.version if source else material(edge.source.ref)) != edge.source.version:
                continue
            if source:
                historical = trace(state, edge.source, historical=True, include_refutations=False)
                live = trace(state, edge.source, material=material, include_refutations=False)
                # A withdrawn sole basis no longer contests. Preserve independent live
                # objections, including ungrounded objections and hidden REPORTs.
                if historical.evidence and not live.evidence:
                    continue
            raise ContractViolation("RCA_CONTESTED_MECHANISM")

    def assemble(proposal, chosen, anchors, bindings, basis):
        if proposal.relation_refs:
            valid = {edge.ref for edge in state.current_relations(material)} & received
            for i, ref in enumerate(proposal.relation_refs):
                if ref not in valid:
                    raise ReferenceIssue(
                        "RCA", "RELATION_NOT_CURRENT_OR_DELIVERED", f"relation_refs[{i}]", "",
                        guidance="Use a current delivered relation in propose_result.",
                    )
        return proposal, chosen, bindings, basis

    result, error = evaluate_response(
        action,
        case=case,
        state=state,
        evidence_version=stamped_evidence,
        bind_version=bind_version,
        sources=partial(response_sources, tx, case_id, actor, epochs, state, bind_version,
                        topology_version=structure_version),
        require_evaluations=require_evaluations,
        bind_evaluation=adopt_evaluation,
        check_output=scoring_line,
        assemble=assemble,
    )
    if error is None:
        return result
    issues = error["errors"]
    issue = next((i for i in issues if i["code"] == "CTBENCH_ANSWER_FIELDS"), issues[0])
    code = issue["code"]
    if not fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", code):
        code = "RESULT_ADMISSION_DENIED"
    kind, _, problem = code.partition("_")
    field = issue["field"]
    message = issue["message"]
    repair = "Result"
    guidance = "Correct this Result field with propose_result and select the saved Result in FINISH."
    if code == "CLAIM_SOURCE_NOT_DELIVERED":
        repair = "reasoning"
        guidance = "Check the Claim grounding or submit a different lawful basis with propose_result."
    elif code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
        if field.endswith("]") and ".anchors[" in field:
            field += ".evidence"
        message = "The cited evidence was not delivered to the current GDA."
        guidance = (
            "Obtain authorized delivery or submit a corrected propose_result with a delivered basis. "
            "Repeating FINISH or editing finish.references alone cannot repair this Result."
        )
    elif code == "CTBENCH_ANSWER_FIELDS":
        guidance = "Correct the Result anchor with propose_result. Changing finish.content cannot change anchors."
    elif code.startswith(("HYPOTHESIS_", "CLAIM_", "RCA_EVALUATION_", "RCA_INDEPENDENT_",
                          "RCA_STRUCTURE_", "RCA_CONTESTED_", "RCA_DECISIVE_")):
        repair = "reasoning"
        guidance = (
            "Review current versions, evidence, independent REPORTs and objections. "
            "Resolve the indicated issue before resubmitting with propose_result or select a valid Result."
        )
    raise ReferenceIssue(
        kind, problem, field, "", guidance=guidance,
        details={"message": message, "repair": repair, **({"result_ref": result_ref} if result_ref else {})},
    )


def _combine(proposals, task):
    """Project only the chosen, freshly validated Results into the single Case decision."""
    def distinct(key):
        return tuple(dict.fromkeys(value for p in proposals for value in getattr(p, key)))

    def conflict(message):
        raise ReferenceIssue("FINISH", "INCOMPATIBLE_RESULTS", "references", "", guidance=message)

    decisions = {p.decision for p in proposals}
    if DiagnosisDecision.ABSTAIN in decisions:
        if len(proposals) != 1:
            conflict("Select ABSTAIN alone, or select the supported Results without ABSTAIN.")
        return proposals[0]
    mechanisms = {}
    for p in proposals:
        for target, evaluations in p.evaluations_by_hypothesis.items():
            if target in mechanisms:
                conflict("Select only one revision of each RCA in finish.references.")
            mechanisms[target] = evaluations
    if any(row.ref in mechanisms for row in distinct("alternative_hypotheses")):
        conflict("A selected RCA is also an alternative. Choose consistent Results or revise with propose_result.")
    partial = DiagnosisDecision.PARTIAL in decisions
    missing = {s.symptom_id for s in task.goal.symptoms} - set(distinct("explained_symptoms"))
    if missing and not partial:
        raise ReferenceIssue(
            "RCA", "UNEXPLAINED_SYMPTOMS", "references", "",
            guidance=f"Select Results covering {sorted(missing)} or submit an explicit PARTIAL with unresolved symptoms.",
        )
    if len(proposals) == 1:
        return proposals[0]
    explanations = {}
    for p in proposals:
        for item in p.symptom_explanations:
            explanations.setdefault(item.symptom, []).append(item)
    return DiagnosisDecisionProposal(
        decision=DiagnosisDecision.PARTIAL if partial else DiagnosisDecision.CONCLUDE,
        case_revision=proposals[0].case_revision, evidence_version=proposals[0].evidence_version,
        summary="\n".join(dict.fromkeys(p.summary for p in proposals)),
        follow_up="\n".join(dict.fromkeys(p.follow_up for p in proposals if p.follow_up)) or None,
        evaluations_by_hypothesis=mechanisms,
        anchors=tuple(anchor for p in proposals for anchor in p.anchors),
        symptom_explanations=tuple(SymptomExplanation(
            symptom=symptom,
            explanation="\n".join(dict.fromkeys(item.explanation for item in items)),
            hypotheses=tuple(ref for item in items for ref in item.hypotheses),
        ) for symptom, items in explanations.items()),
        **{key: distinct(key) for key in (
            "selected_hypotheses", "hypothesis_bindings", "basis", "evaluation_refs", "relation_refs",
            "alternative_hypotheses", "explained_symptoms", "limitations", "unresolved",
        )},
    )


def admit_finish(tx, case_id, actor, content, pins, identity, *, topology_basis=None):
    """Revalidate each selected Result and its joint coverage on the terminal snapshot."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    case = tx.get(case_id)
    proposals, bindings, basis, mechanisms, refs = [], [], [], {}, []
    for index, ref in enumerate(pins):
        if ref.startswith("v:") or ref in refs:
            continue
        candidate = candidate_for(tx, case_id, ref)
        if candidate is None or candidate["actor"] != actor:
            raise ReferenceIssue(
                "FINISH", "PROPOSAL_REQUIRED", f"references[{index}]", "",
                guidance="Use your own saved Result ID in finish.references.",
            )
        try:
            action = TERMINAL_PROPOSAL.validate_python(candidate["proposal"])
        except ValidationError as error:
            raise ReferenceIssue(
                "RESULT", "INVALID_STRUCTURE", f"references[{index}]", "",
                guidance="Resubmit each RCA separately with propose_result and select the new Results.",
                details={"repair": "Result", "result_ref": ref},
            ) from error
        proposal, chosen, anchors, sources = _validate(tx, case_id, actor, action, topology_basis, ref)
        refs.append(ref)
        proposals.append(proposal)
        mechanisms.update({key: row.mechanism for key, row in chosen.items()})
        bindings.extend(anchors)
        basis.extend(sources)
    if not proposals:
        raise ReferenceIssue(
            "FINISH", "PROPOSAL_REQUIRED", "references", "",
            guidance="Select at least one Result saved by propose_result in finish.references.",
        )
    try:
        proposal = _combine(proposals, case.task)
    except ValidationError as error:
        issue = error.errors(include_input=False)[0]
        field = ".".join(map(str, issue["loc"]))
        raise ReferenceIssue(
            "FINISH", "INCOMPATIBLE_RESULTS", "references", "",
            guidance="Choose compatible Results or resubmit more concise text with propose_result.",
            details={"message": f"Combined {field}: {issue['msg']}"},
        ) from error
    if {ref for ref in pins if ref.startswith("v:")} != set(proposal.evaluation_refs):
        raise ReferenceIssue(
            "FINISH", "EVALUATION_CITATIONS_MISMATCH", "references", "",
            guidance="Use exactly the union of selected[].evaluations and PARTIAL evaluations in finish.references.",
            details={"message": f"Evaluation citations do not match the selected Results {refs}."},
        )
    versions = {source.evidence_id: source.version
                for source in (*bindings, *(row for item in basis for row in item.sources))}
    return DiagnosisResult(
        case_id=case_id, case_revision=case.revision + 1, action_identity=identity,
        action_digest=sha256(repr((content, tuple(pins))).encode()).hexdigest(),
        proposal=proposal, mechanisms=mechanisms, anchor_bindings=tuple(bindings),
        basis_bindings=index_cited_claims(basis), evidence_versions=versions,
        evidence_ids=tuple(sorted(versions)), config_epoch=current_epochs(tx, case_id).config_epoch,
    )
