"""Structural admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Iterable, Mapping
from hashlib import sha256
from json import dumps

from pydantic import ValidationError

from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
    EpochMatch,
)
from anthill.contracts.diagnosis import DiagnosisDecisionProposal, DiagnosisResult
from anthill.contracts.enums import EvidenceOrigin, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn, Hypothesis
from anthill.network.capabilities import READ_DEVICE_CONFIG


def evidence_version(
    epochs: ContextEpochs,
    evidence: Iterable[EvidenceRecord],
    finding_ids: Iterable[str],
) -> str:
    snapshot = (
        epochs.model_dump(mode="json"),
        sorted((row.evidence_id, row.version.model_dump_json()) for row in evidence),
        sorted(finding_ids),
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


def admit_conclusion(
    case: CaseRecord,
    turn: DiagnosisTurn,
    context: ContextPack,
    projected: EpistemicStateSummary,
    decision_input: DiagnosisDecisionInput,
    evidence: Mapping[str, EvidenceRecord],
    observations: Mapping[str, ObservationRecord],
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
    current = {
        ref: row for ref, row in evidence.items()
        if row.case_id == case.case_id
        and context.target_epochs.config_epoch is not None
        and row.version.config_epoch == context.target_epochs.config_epoch
        and (source := observations.get(row.observation_id)) is not None
        and source.case_id == case.case_id and source.status is ObservationStatus.SUCCEEDED
    }
    for row in chosen:
        _require(bool(row.evidence_refs), "HYPOTHESIS_EVIDENCE_REQUIRED", row.ref)
        _require(
            set(row.evidence_refs) <= current.keys(),
            "INVALID_HYPOTHESIS_EVIDENCE",
            f"{row.ref}: {sorted(set(row.evidence_refs) - current.keys())}",
        )
    validate_conclusion_selection(proposal)
    findings = {
        row.finding.finding_id: row.finding
        for row in context.finding_summary
        if row.epoch_match is EpochMatch.MATCH and not row.unavailable_evidence_refs
        and row.finding.assertion_truth.value in {"TRUE", "FALSE"}
        and set(row.finding.evidence_refs) <= current.keys()
    }
    judgments = (proposal.causal_adequacy, *proposal.alternatives, *proposal.contradictions)
    cited_evidence = set()
    cited_findings = set()
    for judgment in judgments:
        if judgment is not None:
            cited_evidence.update(judgment.evidence_refs)
    cited_findings.update(ref for row in proposal.contradictions for ref in row.finding_refs)
    for alternative in proposal.alternatives:
        if alternative.anchor_evidence_ref:
            cited_evidence.add(alternative.anchor_evidence_ref)
    cited_findings.update(row.finding_ref for row in proposal.contradictions)
    _require(
        cited_evidence <= current.keys(), "INVALID_DECISION_EVIDENCE",
        str(sorted(cited_evidence - current.keys())),
    )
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
    _require(
        anchor_evidence <= current.keys(),
        "INVALID_ANCHOR_EVIDENCE",
        str(sorted(anchor_evidence - current.keys())),
    )
    for anchor in proposal.anchors:
        if anchor.kind == "CONFIGURATION":
            row = current[anchor.evidence_ref]
            source = observations[row.observation_id]
            _require(
                source.device.casefold() == anchor.device.casefold() and row.subject_key == anchor.subject_key
                and (
                    row.origin is EvidenceOrigin.EXPLICIT_CONFIG
                    or source.operation == READ_DEVICE_CONFIG
                    or (source.operation == READ_CLI
                        and source.payload.get("command_family") == "running_config_daemon")
                ),
                "CONFIGURATION_ANCHOR_SOURCE_REQUIRED",
                "Cite current configuration evidence from the anchored device and its evidence subject.",
            )
    used_evidence = (
        {ref for row in chosen for ref in row.evidence_refs} | cited_evidence | anchor_evidence
    )
    return DiagnosisResult(
        case_id=case.case_id,
        case_revision=case.revision + 1,
        proposal=proposal,
        localization={
            row.ref: row.most_specific_localization or anchors[row.ref].subject_key
            for row in chosen
        },
        mechanisms={row.ref: row.mechanism for row in chosen},
        configuration_sources={
            anchor.hypothesis_ref: record.source_span
            for anchor in anchors.values()
            if (record := evidence.get(anchor.evidence_ref)) is not None
            and record.source_span is not None
        },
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
        finding_refs=tuple(sorted({ref for row in chosen for ref in row.finding_refs})),
        supporting_findings=tuple(
            sorted({ref for row in chosen for ref in row.supported_findings})
        ),
        conflicting_findings=tuple(
            sorted({ref for row in chosen for ref in row.conflicting_findings})
        ),
        evidence_versions={ref: current[ref].version for ref in sorted(used_evidence)},
        evidence_ids=tuple(sorted(used_evidence)),
        config_epoch=context.target_epochs.config_epoch,
    )
