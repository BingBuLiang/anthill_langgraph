"""Case result admission, separate from generic transport and terminal persistence."""

from functools import partial
from hashlib import sha256
from json import dumps
from re import fullmatch
from secrets import token_urlsafe

from pydantic import ValidationError

from anthill.case.decision import TERMINAL_PROPOSAL, candidate_for, evaluate_response
from anthill.case.decision_basis import freeze_result_sources
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import (
    DiagnosisBasisBinding, DiagnosisDecision, DiagnosisDecisionProposal, SymptomExplanation,
)
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.ctbench.output import scoring_line
from anthill.evidence.decision_basis import bind_source, evidence_version
from anthill.evidence.references import ReferenceIssue, canonical_ref, evidence_pin
from anthill.evidence.epochs import current_epochs
from anthill.host.decision_sources import response_sources, source_is_current, validation_sources
from anthill.host.history import delivered_messages, material_delivered
from anthill.host.report_authority import (
    current_reports, full_support,
    require_selected_reports,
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


def source_identity(bindings):
    """Stable exact citation identity; raw delivery is revalidated separately."""
    sources, index = freeze_result_sources(bindings)
    if not sources:
        return None
    source_ids = {
        key: source.model_dump(mode="json", include={
            "evidence_id", "observation_id", "origin", "version", "stdout_digest",
            "source_config_digest", "config_path", "span",
        }, exclude={"span": {"retained_by", "receipt_id"}})
        for key, source in sources.items()
    }
    refs = {entry.reference: entry.model_dump(mode="json") for entry in index}
    return sha256(dumps([source_ids, refs], sort_keys=True).encode()).hexdigest()


def propose_result(tx, case_id, actor, action, *, topology_basis=None):
    """Publish one validated proposal without ending the task."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(action)
    validated, _, bindings = _validate(tx, case_id, actor, action, topology_basis)
    pinned = source_identity(bindings)
    proposal = action.model_dump(mode="json")
    if validated.decision == DiagnosisDecision.CONCLUDE:
        proposal["reports"] = list(validated.report_refs)
    for row in tx.diagnosis_events(case_id):
        if (
            row["kind"] == "result_proposed" and row["actor"] == actor
            and row["proposal"] == proposal and row.get("source_identity") == pinned
        ):
            return row["ref"]
    ref = f"result:{token_urlsafe(9)}"
    tx.record(case_id, kind="result_proposed", actor=actor, ref=ref, proposal=proposal,
              source_identity=pinned)
    return ref


def _report_guidance(target, current, delivered):
    """Explain a failed save using only applicable sources and disclosed HVA judgments."""
    key = canonical_ref(target)
    visible = [
        review for (mid, pin), review in current.items()
        if pin in delivered.get(mid, ()) and canonical_ref(pin) == key
    ]
    exact = [review for review in visible if review["target_ref"] == target]
    if not exact:
        if visible:
            return (
                "The delivered REPORT concerns a different version of this hypothesis. "
                "Request fresh HVA review of the current version; old reviews cannot transfer."
            )
        return (
            "No applicable independent HVA REPORT has been delivered for this hypothesis. "
            "Request verification of its exact version and wait for the REPORT. "
            "A HANDOFF is not a REPORT."
        )
    if all(review["coverage"] == "PARTIAL" and review["verdict"] != "REFUTED" for review in exact):
        return (
            "The delivered REPORT coverage for this version is only PARTIAL. "
            "Investigate gaps and request reassessment, or save a grounded PARTIAL diagnosis "
            "with unresolved issues. CONCLUDE requires FULL_MECHANISM support."
        )
    return "Select a delivered FULL_MECHANISM, SUPPORTED REPORT for this version or reassess."


def _validate(tx, case_id, actor, action, topology_basis, result_ref=None, *, validation=None):
    """Bind one RCA on the caller's snapshot, without requiring whole-task coverage."""
    case = tx.get(case_id)
    epochs = current_epochs(tx, case_id)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    received = material_delivered(tx, case_id, actor)

    structure_version = _structure_version(tx, state, topology_basis)
    validation = validation if validation is not None else validation_sources(tx, case_id, epochs)
    lookup, _ = validation
    current = current_reports(
        tx, case_id, actor, state, topology_version=structure_version,
        source_current=lambda pin: source_is_current(tx, case_id, pin, lookup=lookup),
    )
    delivered = dict(delivered_messages(tx, case_id, actor))
    if action.kind == "CONCLUDE" and not action.reports:
        # Only a new proposal may resolve an omitted selection. FINISH never reselects.
        matches = [
            mid for (mid, target), review in current.items()
            if target == action.hypothesis and target in delivered.get(mid, ())
            and full_support(review)
        ]
        if result_ref is not None or len(matches) != 1:
            raise ReferenceIssue(
                "RCA", "INDEPENDENT_HVA_REPORT_REQUIRED", "reports", "",
                guidance=(
                    _report_guidance(action.hypothesis, current, delivered)
                    if result_ref is None and action.hypothesis in received
                    else "Select delivered full support for this exact mechanism."
                ),
            )
        action = action.model_copy(update={"reports": tuple(matches)})
    stamped_evidence = evidence_version(epochs, tx.evidence(case_id))

    bind_version = _version_binder(received)

    def adopt_report(ref, target, field):
        if target not in delivered.get(ref, ()) or (ref, target) not in current:
            raise ContractViolation("RCA_REPORT_NOT_CITED_OR_DELIVERED")
        report = current[ref, target]
        key = target.rsplit("@", 1)[0]
        subject = state.hypothesis(key) or state.claims.get(key)
        version = getattr(subject, "version", None)
        if target != f"{key}@{version}":
            raise ContractViolation("RCA_REPORT_TARGET_MISMATCH")
        if report["source_pins"]:
            return DiagnosisBasisBinding(
                reference=ref,
                sources=tuple(
                    bind_source(*lookup(source))
                    for source in report["source_pins"]
                ),
            )
        return None

    def material(ref):
        if topology_ref(ref):
            return structure_version(ref)
        if not ref.startswith(("ev:", "span:")):
            return None
        try:
            record, _, span = lookup(ref)
        except DomainError:
            return None
        return span.span_id if span else evidence_pin(record)

    def require_reports(target, refs, field):
        ref, version = target.rsplit("@", 1)
        for dependency in structural_dependencies(state, BoundRef(ref=ref, version=int(version))):
            if structure_version(dependency.ref) != dependency.version:
                raise ContractViolation("RCA_STRUCTURE_STALE")
        require_selected_reports(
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

    def assemble(proposal, chosen, basis):
        if proposal.relation_refs:
            valid = {edge.ref for edge in state.current_relations(material)} & received
            for i, ref in enumerate(proposal.relation_refs):
                if ref not in valid:
                    raise ReferenceIssue(
                        "RCA", "RELATION_NOT_CURRENT_OR_DELIVERED", f"relation_refs[{i}]", "",
                        guidance="Use a current delivered relation in save_diagnosis.",
                    )
        return proposal, chosen, basis

    result, error = evaluate_response(
        action,
        case=case,
        state=state,
        evidence_version=stamped_evidence,
        bind_version=bind_version,
        sources=partial(response_sources, tx, case_id, actor, epochs, state, bind_version,
                        topology_version=structure_version, validation=validation),
        require_reports=require_reports,
        bind_report=adopt_report,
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
    guidance = "Correct this Result field with save_diagnosis and select the saved Result in FINISH."
    if code == "CLAIM_SOURCE_NOT_DELIVERED":
        repair = "reasoning"
        guidance = "Check the Claim grounding or submit a different lawful basis with save_diagnosis."
    elif code == "DIAGNOSIS_BASIS_NOT_DELIVERED":
        message = "The cited evidence was not delivered to the current GDA."
        guidance = (
            "Obtain authorized delivery or submit a corrected save_diagnosis with a delivered basis. "
            "Repeating FINISH or editing finish.results alone cannot repair this Result."
        )
    elif code == "CTBENCH_ANSWER_FIELDS":
        guidance = "Correct the output selection with save_diagnosis. Changing finish.note cannot change it."
    elif result_ref is None and action.kind == "CONCLUDE" and code in {
        "RCA_REPORT_TARGET_MISMATCH", "RCA_REPORT_NOT_CITED_OR_DELIVERED",
        "RCA_INDEPENDENT_HVA_REPORT_REQUIRED",
    }:
        repair = "reasoning"
        guidance = _report_guidance(action.hypothesis, current, delivered)
    elif code.startswith(("HYPOTHESIS_", "CLAIM_", "RCA_REPORT_", "RCA_INDEPENDENT_",
                          "RCA_STRUCTURE_", "RCA_CONTESTED_", "RCA_DECISIVE_")):
        repair = "reasoning"
        guidance = (
            "Review current versions, evidence, independent REPORTs and objections. "
            "Resolve the indicated issue before resubmitting with save_diagnosis or select a valid Result."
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
    selections = set()
    for p in proposals:
        if p.decision == DiagnosisDecision.CONCLUDE:
            if selections.intersection(p.selected_hypotheses):
                conflict("Select only one revision of each RCA in finish.results.")
            selections.update(p.selected_hypotheses)
        for target, reports in p.reports_by_target.items():
            mechanisms[target] = tuple(dict.fromkeys((*mechanisms.get(target, ()), *reports)))
    if any(row.ref in selections for row in distinct("alternative_hypotheses")):
        conflict("A selected RCA is also an alternative. Choose consistent Results or revise with save_diagnosis.")
    partial = DiagnosisDecision.PARTIAL in decisions
    missing = {s.symptom_id for s in task.goal.symptoms} - set(distinct("explained_symptoms"))
    if missing and not partial:
        raise ReferenceIssue(
            "RCA", "UNEXPLAINED_SYMPTOMS", "references", "",
            guidance="Investigate the remaining symptoms, select another valid Result, or save an explicit partial diagnosis.",
            details={"unexplained_symptoms": sorted(missing)},
        )
    if len(proposals) == 1:
        return proposals[0]
    explanations = {}
    locations = []
    output_selections = []
    locations_by_target = {}
    for p in proposals:
        offset = len(locations)
        locations.extend(p.locations)
        locations_by_target.update({
            target: tuple(offset + index for index in indices)
            for target, indices in p.locations_by_target.items()
        })
        output_selections.extend(selection.model_copy(
            update={"location_index": offset + selection.location_index}
        ) for selection in p.output_selections)
        for item in p.symptom_explanations:
            explanations.setdefault(item.symptom, []).append(item)
    return DiagnosisDecisionProposal(
        decision=DiagnosisDecision.PARTIAL if partial else DiagnosisDecision.CONCLUDE,
        case_revision=proposals[0].case_revision, evidence_version=proposals[0].evidence_version,
        summary="\n".join(dict.fromkeys(p.summary for p in proposals)),
        follow_up="\n".join(dict.fromkeys(p.follow_up for p in proposals if p.follow_up)) or None,
        reports_by_target=mechanisms,
        locations=tuple(locations), locations_by_target=locations_by_target,
        output_selections=tuple(output_selections),
        symptom_explanations=tuple(SymptomExplanation(
            symptom=symptom,
            explanation="\n".join(dict.fromkeys(item.explanation for item in items)),
            hypotheses=tuple(ref for item in items for ref in item.hypotheses),
        ) for symptom, items in explanations.items()),
        **{key: distinct(key) for key in (
            "selected_hypotheses", "hypothesis_bindings", "basis", "report_refs", "relation_refs",
            "alternative_hypotheses", "explained_symptoms", "limitations", "unresolved",
        )},
    )


def admit_finish(tx, case_id, actor, content, result_ids, identity, *, topology_basis=None):
    """Revalidate each selected Result and its joint coverage on the terminal snapshot."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    case = tx.get(case_id)
    validation = validation_sources(tx, case_id, current_epochs(tx, case_id))
    proposals, basis, mechanisms, refs = [], [], {}, set()
    for index, ref in enumerate(result_ids):
        if ref in refs:
            continue
        candidate = candidate_for(tx, case_id, ref)
        if candidate is None or candidate["actor"] != actor:
            raise ReferenceIssue(
                "FINISH", "PROPOSAL_REQUIRED", f"references[{index}]", "",
                guidance="Use only your saved Result IDs in finish.results.",
            )
        try:
            action = TERMINAL_PROPOSAL.validate_python(candidate["proposal"])
        except ValidationError as error:
            raise ReferenceIssue(
                "RESULT", "INVALID_STRUCTURE", f"references[{index}]", "",
                guidance="Resubmit each RCA separately with save_diagnosis and select the new Results.",
                details={"repair": "Result", "result_ref": ref},
            ) from error
        proposal, chosen, sources = _validate(
            tx, case_id, actor, action, topology_basis, ref, validation=validation,
        )
        if candidate.get("source_identity") != source_identity(sources):
            raise ReferenceIssue(
                "RESULT", "SOURCE_IDENTITY_CHANGED", f"references[{index}]", "",
                guidance="Sources for this saved Result changed or were not pinned. Submit a current Result.",
                details={"repair": "Result", "result_ref": ref},
            )
        refs.add(ref)
        proposals.append(proposal)
        mechanisms.update({key: row.mechanism for key, row in chosen.items()})
        basis.extend(sources)
    if not proposals:
        raise ReferenceIssue(
            "FINISH", "PROPOSAL_REQUIRED", "references", "",
            guidance="Select at least one Result saved by save_diagnosis in finish.results.",
        )
    try:
        proposal = _combine(proposals, case.task)
    except ValidationError as error:
        issue = error.errors(include_input=False)[0]
        field = ".".join(map(str, issue["loc"]))
        raise ReferenceIssue(
            "FINISH", "INCOMPATIBLE_RESULTS", "references", "",
            guidance="Choose compatible Results or resubmit more concise text with save_diagnosis.",
            details={"message": f"Combined {field}: {issue['msg']}"},
        ) from error
    sources, index = freeze_result_sources(basis)
    versions = {source.evidence_id: source.version for source in sources.values()}
    return DiagnosisResult(
        case_id=case_id, case_revision=case.revision + 1, action_identity=identity,
        action_digest=sha256(repr((content, tuple(result_ids))).encode()).hexdigest(),
        proposal=proposal, mechanisms=mechanisms, source_bindings=sources,
        basis_bindings=index, evidence_versions=versions,
        evidence_ids=tuple(sorted(versions)), config_epoch=current_epochs(tx, case_id).config_epoch,
    )
