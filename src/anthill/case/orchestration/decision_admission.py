"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Callable, Iterable, Mapping
from hashlib import sha256
from json import dumps


from anthill.case.policies.fault_targets import ensure_decision_fault_target, ensure_hypothesis_fault_targets
from anthill.case.orchestration.cognition import topology_ref
from anthill.case.presentation import scoring_line
from anthill.case.references import ReferenceIssue, canonical_ref, resolve_evidence
from anthill.contracts.case import CaseRecord
from anthill.contracts.cognition import BoundRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
)
from anthill.contracts.diagnosis import (
    DiagnosisBasisBinding,
    DiagnosisDecisionProposal,
    DiagnosisResult,
    FaultAnchor,
    FaultAnchorBinding,
)
from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceQuote, EvidenceSpan
from anthill.contracts.network import READ_CLI, STATIC_REPLAY_CONFIGURATION
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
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


def bind_fault_anchor(
    anchor: FaultAnchor,
    row: EvidenceRecord,
    source: ObservationRecord,
    field: str,
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
) -> FaultAnchorBinding:
    """Bind source identity from Evidence already resolved for this diagnosis."""
    if source.device.casefold() != anchor.device.casefold():
        raise ReferenceIssue(
            "CONFIGURATION_ANCHOR", "DEVICE_MISMATCH",
            f"{field}.device", row.evidence_id,
            guidance="Use evidence from the device named in this anchor.",
        )
    if anchor.kind == "CONFIGURATION":
        replay_config = (
            source.operation == READ_CLI
            and source.payload.get("command_family") == STATIC_REPLAY_CONFIGURATION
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
    return bind_source(row, source, span)


def bind_source(
    row: EvidenceRecord, source: ObservationRecord, span: EvidenceSpan | None = None,
) -> FaultAnchorBinding:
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


def bind_decision_basis(
    projector, reference: str, field: str, *, allow_claim: bool = True,
) -> DiagnosisBasisBinding:
    """Bind direct citations through the same material and version gates as cognition."""
    session = projector.session
    state = session.epistemic
    pending = [(reference, None)]
    claims: dict[str, BoundRef] = {}
    sources: dict[str, FaultAnchorBinding] = {}
    observations = {row.observation_id: row for row in session.committed_observations}
    while pending:
        ref, version = pending.pop()
        direct = version is None
        key = canonical_ref(ref)
        if allow_claim and (claim := state.claims.get(key)) is not None:
            if direct:
                session.bind_cognition_version(ref, field, claim.version, "CLAIM")
            elif version != claim.version:
                raise ReferenceIssue("CLAIM", "STALE", field, reference)
            if key in claims:
                continue
            pin = claims[key] = BoundRef(ref=key, version=claim.version)
            pending.extend((row.source.ref, row.source.version)
                           for row in state.relations.values() if row.target == pin)
            pending.extend((source.ref, source.version)
                           for row in state.claim_evaluations.values() if row.subject == pin
                           for source in row.basis)
            continue
        if not direct and topology_ref(ref):
            if projector.cognition_material(ref, field) != version:
                raise ReferenceIssue("STRUCTURE", "STALE", field, reference)
            continue
        if ref.startswith("span:") and session.access is not None:
            span, source = session.access.resolve_span(ref, field, delivered=direct)
            if not session.permits_general_source(source):
                raise ReferenceIssue("EVIDENCE_SPAN", "OUTSIDE_SCOPE", field, ref)
            if not direct and version != span.span_id:
                raise ReferenceIssue("EVIDENCE_SPAN", "STALE", field, ref)
            row = session.resolve_general_evidence(
                f"ev:{source.observation_id}:raw-cli", field, require_delivery=False,
            )
            sources[ref] = bind_source(row, source, span)
        elif ref.startswith("ev:"):
            pin = projector.cognition_material(ref, field, delivered=direct)
            if not direct and pin != version:
                raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
            row = session.resolve_general_evidence(ref, field, require_delivery=direct)
            if not row.fact:
                raise ReferenceIssue("EVIDENCE", "WRONG_TYPE", field, ref)
            sources[ref] = bind_source(row, observations[row.observation_id])
        else:
            raise ReferenceIssue("DIAGNOSIS_BASIS", "WRONG_TYPE", field, ref)
    if not sources:
        raise ReferenceIssue(
            "CLAIM", "NO_EVIDENCE_BASIS", field, reference,
            guidance="Cite a current Claim grounded in substantive evidence.",
        )
    return DiagnosisBasisBinding(
        reference=reference, claims=tuple(claims.values()), sources=tuple(sources.values()),
    )


def admit_conclusion(
    case: CaseRecord,
    turn: DiagnosisTurn,
    context: ContextPack,
    evidence: Mapping[str, EvidenceRecord],
    observations: Mapping[str, ObservationRecord],
    *,
    is_active: Callable[[str], bool] = lambda _: True,
    permitted: Callable[[ObservationRecord], bool] = lambda _: True,
    delivered: Callable[[str], bool] = lambda _: True,
    resolve_span: Callable[[str | EvidenceQuote, str], tuple[EvidenceSpan, ObservationRecord]]
    | None = None,
    resolve_basis: Callable[[str, str], DiagnosisBasisBinding] | None = None,
) -> DiagnosisResult:
    """Accept current evidence references without judging the agent's causal interpretation."""
    proposal = turn.decision_proposal
    _require(proposal is not None, "MISSING_DECISION_PROPOSAL")
    assert proposal is not None
    hypotheses = {row.ref: row for row in context.epistemic_state.hypotheses}
    selected = set(proposal.selected_hypotheses)
    _require(
        selected and len(selected) == len(proposal.selected_hypotheses)
        and selected <= hypotheses.keys(),
        "UNKNOWN_SELECTED_HYPOTHESIS", str(sorted(selected - hypotheses.keys())),
    )
    chosen = tuple(hypotheses[ref] for ref in proposal.selected_hypotheses)
    for row in chosen:
        ensure_hypothesis_fault_targets(case.task, row.fault_targets, hypothesis_id=row.ref)
    expected = {row.symptom_id for row in case.task.goal.symptoms}
    _require(
        set(proposal.explained_symptoms) == expected,
        "RCA_UNEXPLAINED_SYMPTOMS",
        f"Expected symptom refs: {sorted(expected)}. Use partial diagnosis for material gaps.",
    )
    current: dict[str, EvidenceRecord] = {}

    def resolve(ref: str, field: str):
        row = evidence.get(ref)
        row, source = resolve_evidence(
            case.case_id, field, ref, row, observations.get(row.observation_id) if row else None,
            active=context.target_epochs.config_epoch is not None and is_active(ref),
            epochs=context.target_epochs, strict_epochs=True, permitted=permitted,
            delivered=delivered(ref),
        )
        current[ref] = row
        return row, source

    validate_conclusion_selection(proposal)
    judgments = [
        ("causal_adequacy", proposal.causal_adequacy),
        *((f"alternatives[{i}]", row) for i, row in enumerate(proposal.alternatives)),
        *((f"contradictions[{i}]", row) for i, row in enumerate(proposal.contradictions)),
    ]
    cited_evidence = set()
    basis_bindings = []

    def cite(ref: str, field: str) -> None:
        if resolve_basis is None:
            resolve(ref, field)
            cited_evidence.add(ref)
            return
        binding = resolve_basis(ref, field)
        basis_bindings.append(binding)
        for source in binding.sources:
            current[source.evidence_id] = evidence[source.evidence_id]
            cited_evidence.add(source.evidence_id)

    for field, judgment in judgments:
        if judgment is not None:
            for index, ref in enumerate(judgment.evidence_refs):
                cite(ref, f"action.{field}.evidence_refs[{index}]")
    for index, alternative in enumerate(proposal.alternatives):
        if alternative.anchor_evidence_ref:
            cite(alternative.anchor_evidence_ref, f"action.alternatives[{index}].anchor_evidence_ref")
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
        ensure_decision_fault_target(case.task, anchor.device.upper())
        row, source = resolve(anchor.evidence_ref, field)
        bindings[anchor.hypothesis_ref] = bind_fault_anchor(
            anchor, row, source, f"action.anchors[{index}]", resolve_span,
        )
        subject = hypotheses[anchor.hypothesis_ref]
        _require(
            anchor.device.upper() in {device.upper() for device in subject.fault_targets},
            "RCA_ANCHOR_OUTSIDE_MECHANISM_FAULT_TARGETS", f"action.anchors[{index}].device",
        )
        if case.task.output_spec is not None and case.task.output_spec.fault_reasons_by_locator:
            scoring_line(anchor, case.task.output_spec, f"action.anchors[{index}]")
    used_evidence = cited_evidence | anchor_evidence
    return DiagnosisResult(
        case_id=case.case_id,
        case_revision=case.revision + 1,
        proposal=proposal.model_copy(update={"anchors": tuple(
            anchor.model_copy(update={"span_ref": bindings[anchor.hypothesis_ref].span.span_id})
            if isinstance(anchor.span_ref, EvidenceQuote) else anchor for anchor in proposal.anchors
        )}),
        localization={
            row.ref: anchors[row.ref].localization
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
        basis_bindings=tuple(basis_bindings),
        config_epoch=context.target_epochs.config_epoch,
    )
