"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256
from json import dumps

from pydantic import ValidationError

from anthill.case.references import ReferenceIssue, resolve_evidence
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
    EpochMatch,
    HypothesisStateSummary,
)
from anthill.contracts.diagnosis import (
    DiagnosisDecisionProposal,
    DiagnosisResult,
    FaultAnchor,
    FaultAnchorBinding,
)
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceQuote, EvidenceSpan
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.contracts.goals import AssessmentRecord
from anthill.contracts.network import READ_CLI, STATIC_REPLAY_CONFIGURATION
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn, Hypothesis
from anthill.network.capabilities import READ_DEVICE_CONFIG


def evidence_version(
    epochs: ContextEpochs,
    evidence: Iterable[EvidenceRecord],
) -> str:
    snapshot = (
        epochs.model_dump(mode="json"),
        sorted((row.evidence_id, row.version.model_dump_json()) for row in evidence),
    )
    return "sha256:" + sha256(dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise ContractViolation(f"{code}: {detail}")


def validate_conclusion_selection(proposal: DiagnosisDecisionProposal) -> None:
    refuted = {
        alternative.hypothesis_ref for alternative in proposal.alternatives
        if alternative.disposition == "REFUTED"
    }
    rejected = sorted(refuted.intersection(proposal.selected_hypotheses))
    _require(
        not rejected,
        "SELECTED_HYPOTHESIS_REFUTED",
        f"Selected hypotheses also marked REFUTED: {rejected}. "
        "Continue investigating a supported alternative or use ABSTAIN if evidence is exhausted.",
    )


def require_independent_assessments(
    selected: Iterable[Hypothesis],
    records: Mapping[str, AssessmentRecord],
    delivered: Iterable[str],
    material: Mapping[str, tuple[str, ...]],
    bindings: Mapping[str, Mapping[str, tuple[str, frozenset[str]]]],
    binding_revisions: Mapping[str, Mapping[str, int]],
    projected: EpistemicStateSummary,
    interpretation_revisions: Mapping[str, int] | None = None,
) -> None:
    """Require a delivered, applicable positive HVA record explicitly supporting each candidate."""
    for hypothesis in selected:
        cited = {ref for link in hypothesis.supports for ref in link.basis_ids}
        eligible = independent_assessment_refs(
            hypothesis, records, delivered, material, bindings, binding_revisions, projected,
        )
        contested = contested_premises(
            hypothesis, records, projected, interpretation_revisions,
        )
        _require(not contested, "RCA_CONTESTED_PREMISE", ", ".join(sorted(contested)))
        _require(cited.intersection(eligible), "RCA_INDEPENDENT_HVA_ASSESSMENT_REQUIRED", hypothesis.ref)


def contested_premises(
    hypothesis: Hypothesis | HypothesisStateSummary,
    records: Mapping[str, AssessmentRecord],
    projected: EpistemicStateSummary,
    interpretation_revisions: Mapping[str, int] | None = None,
) -> set[str]:
    live_claims = {row.ref: row for row in projected.interpretations}
    dependencies = {
        hypothesis.ref, *hypothesis.interpretation_refs, *hypothesis.basis_refs,
        *(ref for link in hypothesis.supports for ref in link.basis_ids),
    } & (live_claims.keys() | records.keys() | {hypothesis.ref})
    pending = list(dependencies)
    while pending:
        ref = pending.pop()
        if claim := live_claims.get(ref):
            basis = claim.basis_refs
        elif (record := records.get(ref)) and record.argument:
            basis = record.argument.basis_refs
        else:
            continue
        new_refs = set(basis) - dependencies
        dependencies.update(new_refs)
        pending.extend(new_refs)
    binding = next((row for row in projected.hypotheses if row.ref == hypothesis.ref), None)
    reviewed = {
        ref for row in records.values() if row.argument and row.argument.observation_refs
        and not row.withdrawn and row.proposal.assessment == "SUPPORTED"
        for ref in row.argument.reviewed_conflict_refs
    }
    return {
        conflict.invalidated_ref
        for row in records.values()
        if row.argument and row.argument.observation_refs and not row.withdrawn
        and row.assessment_id not in reviewed
        and row.proposal.assessment == "REFUTED"
        and (conflict := row.argument.premise_conflict) is not None
        and conflict.invalidated_ref in dependencies
        and (
            interpretation_revisions is None or conflict.invalidated_ref not in live_claims
            or interpretation_revisions.get(conflict.invalidated_ref) == row.argument.conflict_revision
        )
        and (
            conflict.invalidated_ref != hypothesis.ref
            or binding is not None and mechanism_binding_current(
                binding, row.argument.conflict_revision
                if row.argument.conflict_revision is not None else row.case_revision,
            )
        )
    }


def mechanism_binding_current(hypothesis: HypothesisStateSummary, bound_revision: int) -> bool:
    """Citations may change while the assigned mechanism and attribution are still current."""
    return not any(
        audit.revision > bound_revision and (audit.mechanism_changed or audit.fault_targets_changed)
        for audit in hypothesis.audits
    )


def independent_assessment_refs(
    hypothesis: Hypothesis | HypothesisStateSummary,
    records: Mapping[str, AssessmentRecord],
    delivered: Iterable[str],
    material: Mapping[str, tuple[str, ...]],
    bindings: Mapping[str, Mapping[str, tuple[str, frozenset[str]]]],
    binding_revisions: Mapping[str, Mapping[str, int]],
    projected: EpistemicStateSummary,
) -> set[str]:
    history = next((row for row in projected.hypotheses if row.ref == hypothesis.ref), None)
    if history is None:
        return set()
    return {
        ref for ref in set(delivered) & records.keys() & material.keys()
        if material[ref]
        and (record := records[ref]).proposal.assessment == "SUPPORTED"
        and record.producer_ref == record.assignment_ref
        and record.direct_goal_answer
        and record.argument is not None
        and record.argument.coverage == "FULL_MECHANISM"
        and record.argument.subject_ref == hypothesis.ref
        and bindings.get(record.assignment_ref, {}).get(hypothesis.ref)
        == (" ".join(hypothesis.mechanism.split()), frozenset(hypothesis.fault_targets))
        and (bound_revision := binding_revisions.get(record.assignment_ref, {}).get(hypothesis.ref))
        is not None
        and record.argument.mechanism_revision == bound_revision
        and mechanism_binding_current(history, bound_revision)
    }


def bind_fault_anchor(
    anchor: FaultAnchor,
    row: EvidenceRecord,
    source: ObservationRecord,
    field: str,
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
) -> FaultAnchorBinding:
    """Bind source identity from Evidence already resolved for this diagnosis."""
    if anchor.kind == "CONFIGURATION":
        replay_config = (
            source.operation == READ_CLI
            and source.payload.get("command_family") == STATIC_REPLAY_CONFIGURATION
        )
        if source.device.casefold() != anchor.device.casefold():
            raise ReferenceIssue(
                "CONFIGURATION_ANCHOR", "DEVICE_MISMATCH",
                f"{field}.device", row.evidence_id,
            )
        if not (
            (row.origin is EvidenceOrigin.EXPLICIT_CONFIG and row.source_span is not None)
            or source.operation == READ_DEVICE_CONFIG
            or replay_config
            or (source.operation == READ_CLI
                and source.payload.get("command_family") == "running_config_daemon")
        ):
            raise ReferenceIssue("CONFIGURATION_ANCHOR", "WRONG_SOURCE", f"{field}.evidence_ref", row.evidence_id)
        if replay_config:
            _require(anchor.span_ref, "CONFIGURATION_ANCHOR_SPAN_REQUIRED", f"{field}.span_ref")
            if isinstance(projection := source.payload.get("capture_projection"), dict):
                interface = projection.get("interface")
                if anchor.fault_port is not None:
                    _require(
                        isinstance(interface, str)
                        and interface.casefold() == anchor.fault_port.casefold(),
                        "CONFIGURATION_ANCHOR_INTERFACE_MISMATCH", f"{field}.fault_port",
                    )
    span = None
    if anchor.span_ref is not None:
        span_field = f"{field}.span_ref"
        reference = (
            anchor.span_ref.source
            if isinstance(anchor.span_ref, EvidenceQuote)
            else anchor.span_ref
        )
        if resolve_span is None:
            raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", span_field, reference)
        span, origin = resolve_span(anchor.span_ref, span_field)
        if origin.observation_id != source.observation_id or span.stream != "stdout":
            raise ReferenceIssue("EVIDENCE_SPAN", "RANGE_MISMATCH", span_field, reference)
    return FaultAnchorBinding(
        evidence_id=row.evidence_id,
        observation_id=source.observation_id,
        subject_key=row.subject_key,
        origin=row.origin,
        operation=source.operation,
        version=row.version,
        config_path=row.source_span,
        source_config_digest=row.source_config_digest,
        stdout_digest=next((ref.digest for ref in source.raw_output_refs
                            if ref.stream == "stdout"), None),
        span=span,
    )


def admit_conclusion(
    case: CaseRecord,
    turn: DiagnosisTurn,
    context: ContextPack,
    projected: EpistemicStateSummary,
    decision_input: DiagnosisDecisionInput,
    evidence: Mapping[str, EvidenceRecord],
    observations: Mapping[str, ObservationRecord],
    *,
    is_active: Callable[[str], bool] = lambda _: True,
    permitted: Callable[[ObservationRecord], bool] = lambda _: True,
    delivered: Callable[[str], bool] = lambda _: True,
    claim_evidence: frozenset[str] = frozenset(),
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
) -> DiagnosisResult:
    """Accept current evidence references without judging the agent's causal interpretation."""
    proposal = turn.decision_proposal
    _require(proposal is not None, "MISSING_DECISION_PROPOSAL")
    assert proposal is not None
    hypotheses = {row.ref: row for row in turn.hypotheses}
    prior = {row.ref: row for row in context.epistemic_state.hypotheses}
    selected = set(proposal.selected_hypotheses)
    _require(
        bool(selected)
        and len(selected) == len(proposal.selected_hypotheses)
        and selected <= (hypotheses.keys() | prior.keys()),
        "UNKNOWN_SELECTED_HYPOTHESIS",
        str(sorted(selected - (hypotheses.keys() | prior.keys()))),
    )
    for ref in selected - hypotheses.keys():
        try:
            hypotheses[ref] = Hypothesis.model_validate(
                prior[ref].model_dump(include=set(Hypothesis.model_fields))
            )
        except ValidationError as exc:
            raise ContractViolation(f"INVALID_COMMITTED_HYPOTHESIS: {ref}") from exc
    chosen = tuple(hypotheses[ref] for ref in proposal.selected_hypotheses)
    current: dict[str, EvidenceRecord] = {}

    def resolve(ref: str, field: str, *, from_claim: bool = False):
        row = evidence.get(ref)
        row, source = resolve_evidence(
            case.case_id, field, ref, row, observations.get(row.observation_id) if row else None,
            active=context.target_epochs.config_epoch is not None and is_active(ref),
            epochs=context.target_epochs, strict_epochs=True, permitted=permitted,
            delivered=delivered(ref) or (from_claim and ref in claim_evidence),
        )
        current[ref] = row
        return row, source

    for index, row in enumerate(chosen):
        _require(bool(row.evidence_refs), "HYPOTHESIS_EVIDENCE_REQUIRED", row.ref)
        for ref in row.evidence_refs:
            resolve(ref, f"selected_hypotheses[{index}].evidence_refs", from_claim=True)
    validate_conclusion_selection(proposal)
    findings = {
        row.finding.finding_id: row.finding
        for row in context.finding_summary
        if row.epoch_match is EpochMatch.MATCH and not row.unavailable_evidence_refs
        and row.finding.assertion_truth.value in {"TRUE", "FALSE"}
    }
    judgments = [
        ("causal_adequacy", proposal.causal_adequacy),
        *((f"alternatives[{i}]", row) for i, row in enumerate(proposal.alternatives)),
        *((f"contradictions[{i}]", row) for i, row in enumerate(proposal.contradictions)),
    ]
    cited_evidence = set()
    cited_findings = set()
    for field, judgment in judgments:
        if judgment is not None:
            for ref in judgment.evidence_refs:
                resolve(ref, f"action.{field}.evidence_refs")
                cited_evidence.add(ref)
    cited_findings.update(ref for row in proposal.contradictions for ref in row.finding_refs)
    for index, alternative in enumerate(proposal.alternatives):
        if alternative.anchor_evidence_ref:
            resolve(alternative.anchor_evidence_ref, f"action.alternatives[{index}].anchor_evidence_ref")
            cited_evidence.add(alternative.anchor_evidence_ref)
    _require(
        cited_findings <= findings.keys(), "INVALID_DECISION_FINDING",
        str(sorted(cited_findings - findings.keys())),
    )
    anchors = {anchor.hypothesis_ref: anchor for anchor in proposal.anchors}
    anchor_counts: dict[str, int] = {}
    for anchor in proposal.anchors:
        anchor_counts[anchor.hypothesis_ref] = anchor_counts.get(anchor.hypothesis_ref, 0) + 1
    missing = sorted(selected - anchors.keys())
    duplicate = sorted(ref for ref, count in anchor_counts.items() if count > 1)
    unexpected = sorted(anchors.keys() - selected)
    details = [
        f"selected_hypotheses {list(proposal.selected_hypotheses)} "
        "requires exactly one anchor per hypothesis"
    ]
    if missing:
        details.append(f"missing anchor for {missing}")
    if duplicate:
        details.append(f"duplicate anchors for {duplicate}")
    if unexpected:
        details.append(f"anchors for unselected hypotheses {unexpected}")
    if missing:
        remaining = [ref for ref in proposal.selected_hypotheses if ref not in missing]
        if remaining:
            details.append(f"Either select only {remaining} or provide an anchor for each")
        else:
            details.append("Provide an anchor for each selected hypothesis")
    _require(
        not (missing or duplicate or unexpected),
        "C3_MISSING_OR_DUPLICATE_FAULT_ANCHOR",
        ". ".join(details) + ".",
    )
    anchor_evidence = {anchor.evidence_ref for anchor in proposal.anchors}
    bindings = {}
    for index, anchor in enumerate(proposal.anchors):
        field = f"action.anchors[{index}].evidence_ref"
        row, source = resolve(anchor.evidence_ref, field)
        bindings[anchor.hypothesis_ref] = bind_fault_anchor(
            anchor, row, source, f"action.anchors[{index}]", resolve_span,
        )
    for ref in cited_findings:
        for basis in findings[ref].evidence_refs:
            resolve(basis, "action.contradictions.finding_refs", from_claim=True)
    used_evidence = (
        {ref for row in chosen for ref in row.evidence_refs} | cited_evidence | anchor_evidence
        | {ref for finding in cited_findings for ref in findings[finding].evidence_refs}
    )
    return DiagnosisResult(
        case_id=case.case_id,
        case_revision=case.revision + 1,
        proposal=proposal.model_copy(update={"anchors": tuple(
            anchor.model_copy(update={"span_ref": bindings[anchor.hypothesis_ref].span.span_id})
            if isinstance(anchor.span_ref, EvidenceQuote) else anchor for anchor in proposal.anchors
        )}),
        localization={
            row.ref: anchors[row.ref].localization if anchors[row.ref].kind == "CONFIGURATION"
            else row.most_specific_localization or anchors[row.ref].localization
            for row in chosen
        },
        mechanisms={row.ref: row.mechanism for row in chosen},
        configuration_sources={
            ref: binding.config_path for ref, binding in bindings.items()
            if anchors[ref].kind == "CONFIGURATION" and binding.config_path is not None
        },
        anchor_bindings=bindings,
        fault_reasons={
            anchor.hypothesis_ref: reason
            for anchor in anchors.values()
            if (reason := anchor.fault_reason or (
                {"bgp_import": "import-policy", "bgp_export": "export-policy"}.get(
                    str(record.fact.get("stage"))
                )
                if (record := evidence.get(anchor.evidence_ref)) is not None
                and record.fact.get("kind") == "route_map_sequence" else None
            ))
        },
        evidence_versions={ref: current[ref].version for ref in sorted(used_evidence)},
        evidence_ids=tuple(sorted(used_evidence)),
        config_epoch=context.target_epochs.config_epoch,
    )
