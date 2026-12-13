"""Case result admission, separate from generic transport and terminal persistence."""

from functools import partial
from hashlib import sha256
from re import fullmatch

from anthill.case.decision import TERMINAL_PROPOSAL, candidate_for, evaluate_response
from anthill.case.decision_basis import index_cited_claims
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import DiagnosisBasisBinding
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.ctbench.output import scoring_line
from anthill.evidence.decision_basis import bind_source, evidence_version
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import (
    current_epochs,
    evidence_source,
    material_delivered,
    response_sources,
)
from anthill.host.report_authority import (
    current_evaluations,
    evaluation_delivered,
    require_selected_evaluations,
)
from anthill.reasoning.graph import EpistemicState


def admit_finish(tx, case_id, actor, content, pins, identity, *, topology_basis=None):
    """Check every citation, evidence anchor and dependency on the terminal write snapshot."""
    if tx.execution(case_id)[0] != actor:
        raise ContractViolation("FINISH_ROOT_REQUIRED")
    [proposal_ref, *extra] = [pin for pin in pins if pin.startswith("result:")] or [None]
    candidate = candidate_for(tx, case_id, proposal_ref)
    if extra or candidate is None or candidate["actor"] != actor:
        raise ContractViolation("FINISH_PROPOSAL_REQUIRED")
    action = TERMINAL_PROPOSAL.validate_python(candidate["proposal"])
    case = tx.get(case_id)
    scope = tx.scope(case_id)
    epochs = current_epochs(tx, case_id)
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    received = material_delivered(tx, case_id, actor)
    from anthill.reasoning.provenance import structural_dependencies, trace
    from anthill.reasoning.records import BoundRef
    from anthill.topology.versions import topology_version, topology_ref

    structures = topology_basis(tx) if topology_basis and any(
        topology_ref(e.source.ref) for e in state.relations
    ) else {}

    def structure_version(ref):
        return topology_version(structures[ref]) if ref in structures else None

    current = current_evaluations(tx, case_id, actor, state, topology_version=structure_version)
    delivered = {ref for ref in current if evaluation_delivered(tx, case_id, actor, ref)}
    finish_pins = set(pins)
    stamped_evidence = evidence_version(epochs, tx.evidence(case_id))

    def bind_version(ref, field, version, kind):
        key = ref.rsplit("@", 1)[0]
        if ref != f"{key}@{version}" or ref not in received:
            raise ContractViolation(f"{kind}_VERSION_NOT_CURRENT_OR_DELIVERED")
        return key

    def adopt_evaluation(ref, field):
        if ref not in delivered or ref not in finish_pins:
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

    def require_evaluations(target, refs):
        ref, version = target.rsplit("@", 1)
        for dependency in structural_dependencies(state, BoundRef(ref=ref, version=int(version))):
            if structure_version(dependency.ref) != dependency.version:
                raise ContractViolation("RCA_STRUCTURE_STALE")
        require_selected_evaluations(
            target, refs, current=current, delivered=delivered, finish_pins=finish_pins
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
        adopted = {ref for ref in finish_pins if ref.startswith("v:")}
        if adopted != set(proposal.evaluation_refs):
            raise ContractViolation("FINISH_EVALUATION_CITATIONS_MISMATCH")
        if proposal.relation_refs:
            valid = {edge.ref for edge in state.current_relations(material)}
            if not set(proposal.relation_refs) <= valid & received:
                raise ContractViolation("RCA_RELATION_NOT_CURRENT_OR_DELIVERED")
        versions = {
            source.evidence_id: source.version
            for source in (*bindings, *(row for item in basis for row in item.sources))
        }
        return DiagnosisResult(
            case_id=case_id,
            case_revision=case.revision + 1,
            action_identity=identity,
            action_digest=sha256(repr((content, tuple(pins))).encode()).hexdigest(),
            proposal=proposal,
            mechanisms={ref: row.mechanism for ref, row in chosen.items()},
            anchor_bindings=bindings,
            basis_bindings=index_cited_claims(basis),
            evidence_versions=versions,
            evidence_ids=tuple(sorted(versions)),
            config_epoch=epochs.config_epoch,
        )

    result, error = evaluate_response(
        action,
        case=case,
        state=state,
        scope_revision=scope.revision,
        evidence_version=stamped_evidence,
        bind_version=bind_version,
        sources=partial(response_sources, tx, case_id, actor, epochs, state, bind_version,
                        topology_version=structure_version),
        require_evaluations=require_evaluations,
        bind_evaluation=adopt_evaluation,
        check_output=scoring_line,
        assemble=assemble,
    )
    if error is not None:
        code = error.get("code", "")
        raise ContractViolation(
            code if fullmatch("[A-Z][A-Z0-9_]*", code) else "FINISH_ADMISSION_DENIED"
        )
    assert result is not None
    return result
