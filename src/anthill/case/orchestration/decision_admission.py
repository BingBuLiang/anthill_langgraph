"""Deterministic admission of a Diagnosis Agent's version-bound conclusion."""

from collections.abc import Iterable, Mapping
from hashlib import sha256
from ipaddress import ip_address, ip_network
from json import dumps

from pydantic import ValidationError

from anthill.case.orchestration.explanation_graph import decisive_finding_ids
from anthill.case.policies.fault_targets import ensure_decision_fault_target
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
    FindingSummary,
)
from anthill.contracts.diagnosis import DiagnosisResult, FaultAnchor
from anthill.contracts.enums import EvidenceOrigin, ObjectType, PredicateName, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn, Hypothesis
from anthill.verification.objects import BgpRouteIdentity, default_route_query_semantics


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


def _observed_route(
    row: FindingSummary,
    identity: BgpRouteIdentity,
    evidence: Mapping[str, EvidenceRecord],
    *,
    present: bool,
) -> bool:
    semantics = default_route_query_semantics(identity.prefix)
    domain = identity.proof_domain(semantics)
    prefix = str(identity.prefix)
    for ref in row.finding.evidence_refs:
        record = evidence[ref]
        if (
            record.origin is not EvidenceOrigin.OBSERVED_STATE
            or record.coverage.domain != domain
            or record.fact.get("present") is not present
        ):
            continue
        if not present:
            # The current L3 Finding already checked the closed absence proof.
            return True
        observed = record.fact.get("observed_prefixes")
        if isinstance(observed, list):
            if prefix in observed:
                return True
        elif semantics.value == "exact_prefix" and record.fact.get("prefix") == prefix:
            return True
    return False


def _policy_input_witness(
    anchor: FaultAnchor,
    record: EvidenceRecord,
    basis: tuple[FindingSummary, ...],
    evidence: Mapping[str, EvidenceRecord],
) -> None:
    """Route-map evaluation is about a hypothetical input. Check the observed input separately."""
    stage = record.fact.get("stage")
    view = {"bgp_import": "adj_rib_in_pre_policy", "bgp_export": "loc_rib"}.get(str(stage))
    _require(view, "C3_UNSUPPORTED_POLICY_STAGE", anchor.evidence_ref)
    matched_evaluation = False
    confirmed_binding = False
    for row in basis:
        finding, claim = row.finding, row.claim
        if (
            claim.predicate is not PredicateName.POLICY_EVALUATES_TO
            or finding.policy_sequence != record.fact.get("sequence")
            or not finding.policy_action
            or finding.predicate_truth is not TruthValue.TRUE
            or not finding.evaluation.semantics_profile_digest
            or anchor.evidence_ref not in finding.evidence_refs
        ):
            continue
        matched_evaluation = True
        policy = claim.subject.identity
        binding_refs = {
            ref
            for relation in basis
            if relation.claim.predicate is PredicateName.RELATION_EXISTS
            and relation.claim.subject.object_type is ObjectType.BGP_PEER
            and relation.finding.predicate_truth is TruthValue.TRUE
            and relation.claim.args.get("relation_type") == "ROUTE_MAP_BOUND_TO_PEER"
            and relation.claim.args.get("policy") == {
                "object_type": ObjectType.ROUTING_POLICY.value, "identity": policy,
            }
            for ref in relation.finding.evidence_refs
            if evidence[ref].source_config_digest == record.source_config_digest
        }
        peers = {
            evidence[ref].fact.get("peer")
            for ref in {*finding.evidence_refs, *binding_refs}
            if evidence[ref].fact.get("kind") == "peer_policy_binding"
            and evidence[ref].fact.get("device") == anchor.device
            and evidence[ref].fact.get("policy") == record.fact.get("route_map")
            and evidence[ref].fact.get("direction") == ("in" if stage == "bgp_import" else "out")
        }
        if not peers:
            continue
        confirmed_binding = True
        prefix = claim.args.get("input_prefix")
        if not isinstance(prefix, str):
            continue
        if anchor.destination:
            try:
                matches = ip_address(anchor.destination) in ip_network(prefix)
            except ValueError:
                matches = False
            _require(matches, "C3_DESTINATION_OUTSIDE_POLICY_INPUT", anchor.destination)
        input_seen = False
        export_effect_seen = False
        for runtime in basis:
            route = runtime.claim.subject.identity
            if (
                runtime.claim.subject.object_type is not ObjectType.BGP_ROUTE
                or runtime.claim.predicate is not PredicateName.EXISTS
                or route.get("device") != anchor.device
                or route.get("vrf") != policy.get("vrf")
                or route.get("afi_safi") != policy.get("afi_safi")
                or route.get("prefix") != prefix
            ):
                continue
            identity = BgpRouteIdentity.model_validate(route)
            if (
                route.get("table") == view
                and (stage == "bgp_export" or route.get("peer") in peers)
                and runtime.finding.predicate_truth is TruthValue.TRUE
                and _observed_route(runtime, identity, evidence, present=True)
            ):
                input_seen = True
            expected_present = finding.policy_action == "PERMIT"
            if (
                stage == "bgp_export"
                and route.get("table") == "adj_rib_out"
                and route.get("peer") in peers
                and runtime.finding.predicate_truth
                is (TruthValue.TRUE if expected_present else TruthValue.FALSE)
                and _observed_route(runtime, identity, evidence, present=expected_present)
            ):
                export_effect_seen = True
        if input_seen and (stage == "bgp_import" or export_effect_seen):
            return
    detail = "No verified evaluation applies to the matched rule."
    if matched_evaluation:
        detail = (
            "The matched rule and its peer binding are verified. "
            f"A current Finding for actual input in {view} is missing or inapplicable. "
            "Use VERIFY_FORMAL for a factual question asking whether the exact prefix is "
            f"present in {view} on the applicable device and peer; set Tier 1 if classifying it."
            if confirmed_binding else
            "The matched rule is verified. Its applicable peer-policy binding is missing. "
            "Use VERIFY_FORMAL to verify the peer-policy binding as a factual question."
        )
    raise ContractViolation(f"C1_POLICY_INPUT_UNVERIFIED: {anchor.evidence_ref}. {detail}")


def _anchor_admission(
    case: CaseRecord,
    anchor: FaultAnchor,
    findings: Mapping[str, FindingSummary],
    evidence: Mapping[str, EvidenceRecord],
) -> None:
    ensure_decision_fault_target(case.task, anchor.device)
    record = evidence.get(anchor.evidence_ref)
    basis = tuple(findings[ref] for ref in anchor.finding_refs)
    _require(
        record is not None
        and (
            record.fact.get("device") == anchor.device
            or (
                anchor.kind == "NON_CONFIGURATION"
                and any(
                    row.claim.subject.identity.get("device") == anchor.device
                    and anchor.evidence_ref in row.finding.evidence_refs
                    for row in basis
                )
            )
        )
        and record.subject_key == anchor.subject_key,
        "C3_INVALID_FAULT_ANCHOR",
        anchor.evidence_ref,
    )
    assert record is not None
    linked = any(anchor.evidence_ref in row.finding.evidence_refs for row in basis)
    if anchor.kind == "CONFIGURATION" and record.fact.get("kind") == "route_map_sequence":
        _require(
            any(
                row.claim.predicate is PredicateName.POLICY_EVALUATES_TO
                and anchor.evidence_ref in row.finding.evidence_refs
                for row in basis
            ),
            "C3_POLICY_EVALUATION_REQUIRED",
            f"Verify the configured action and matched rule for anchor {anchor.evidence_ref}. "
            "Route-view Findings establish membership only.",
        )
    _require(linked, "C3_INVALID_FAULT_ANCHOR", anchor.evidence_ref)
    if anchor.kind == "CONFIGURATION":
        _require(
            record.origin is EvidenceOrigin.EXPLICIT_CONFIG
            and record.source_span
            and record.source_config_digest,
            "C3_CONFIGURATION_SOURCE_MISSING",
            anchor.evidence_ref,
        )
        if record.fact.get("kind") in {"peer_policy_binding", "prefix_list", "route_map_sequence"}:
            _require(
                record.fact.get("kind") == "route_map_sequence",
                "C3_POLICY_ENTRY_REQUIRED",
                anchor.evidence_ref,
            )
            _policy_input_witness(anchor, record, basis, evidence)
            return
        _require(
            any(
                evidence[ref].origin is EvidenceOrigin.OBSERVED_STATE
                for row in basis
                for ref in row.finding.evidence_refs
            ),
            "C1_RUNTIME_CONTRIBUTION_BASIS_MISSING",
            anchor.evidence_ref,
        )
    else:
        _require(
            record.origin is EvidenceOrigin.OBSERVED_STATE
            and any(
                row.claim.predicate is not PredicateName.EXISTS
                and anchor.evidence_ref in row.finding.evidence_refs
                for row in basis
            ),
            "C3_INVALID_NON_CONFIGURATION_ANCHOR",
            anchor.evidence_ref,
        )


def admit_conclusion(
    case: CaseRecord,
    turn: DiagnosisTurn,
    context: ContextPack,
    projected: EpistemicStateSummary,
    decision_input: DiagnosisDecisionInput,
    evidence: Mapping[str, EvidenceRecord],
) -> DiagnosisResult:
    proposal = turn.decision_proposal
    assert proposal is not None and proposal.causal_adequacy is not None
    # Recover committed snapshots using only fields in the Hypothesis contract. A
    # same-ref declaration in this turn is the complete replacement, not a merge.
    hypotheses = {row.ref: row for row in turn.hypotheses}
    selected = set(proposal.selected_hypotheses)
    prior = {row.ref: row for row in context.epistemic_state.hypotheses}
    _require(
        len(selected) == len(proposal.selected_hypotheses)
        and selected <= (hypotheses.keys() | prior.keys()),
        "UNKNOWN_SELECTED_HYPOTHESIS",
        str(sorted(selected - (hypotheses.keys() | prior.keys()))),
    )
    for ref in selected - hypotheses.keys():
        row = prior[ref]
        data = row.model_dump(include=set(Hypothesis.model_fields))
        try:
            hypotheses[ref] = Hypothesis.model_validate(data)
        except ValidationError as exc:
            raise ContractViolation(f"INVALID_COMMITTED_HYPOTHESIS: {ref}") from exc
    # 判据与 E–C–H 投影共用（SDO-P0.3 / 审计 R-02）：`decisive_finding_ids()`
    # 是"当前适用且终结"的唯一定义处。本处在此基础上**再加一条**只属于结案准入
    # 的条件——引用证据必须真的存在于本 Case 证据集（那是证据集条件，不是
    # Finding 自身条件，所以留在这一层）。
    decisive_ids = decisive_finding_ids(context.finding_summary)
    finding_refs = {
        row.finding.finding_id: row
        for row in context.finding_summary
        if row.finding.finding_id in decisive_ids
        and set(row.finding.evidence_refs) <= evidence.keys()
    }
    chosen = tuple(hypotheses[ref] for ref in proposal.selected_hypotheses)
    supports = {ref for row in chosen for ref in row.supported_findings}
    blockers = []
    for row in chosen:
        reasons = []
        if row.unresolved_preconditions:
            reasons.append(f"unresolved preconditions: {list(row.unresolved_preconditions)}")
        status_allowed = (
            row.explanation_status == "ADEQUATE"
            or (
                row.explanation_status == "INCOMPLETE"
                and row.supported_findings
                and any(row.ref in item.hypothesis_refs for item in projected.critical_unknowns)
            )
            or (row.explanation_status == "CONTRADICTED" and row.conflicting_findings)
        )
        if not status_allowed:
            reasons.append(f"inadmissible explanation status: {row.explanation_status}")
            if row.explanation_status == "INCOMPLETE" and not row.supported_findings:
                reasons.append(
                    "no current supporting Findings; raw Evidence IDs are not Findings. "
                    "Use VERIFY_FORMAL to verify the relevant route and policy claims, "
                    "then associate the returned Finding IDs with the hypothesis supports"
                )
        if reasons:
            blockers.append(f"{row.ref}: {'; '.join(reasons)}")
    details = []
    if blockers:
        details.append("Selected hypotheses: " + " | ".join(blockers))
    if proposal.blocking_unknown_refs:
        details.append(f"Blocking unknown refs: {list(proposal.blocking_unknown_refs)}")
    if any(row.unresolved_preconditions for row in chosen):
        details.append(
            "Clear a precondition only when supported by current evidence; for a previously "
            "committed precondition, add new supporting Findings. Necessary unknowns must "
            "also be resolved with valid Findings. Otherwise retain the precondition."
        )
    _require(not blockers and not proposal.blocking_unknown_refs, "C1_UNRESOLVED_PRECONDITION", ". ".join(details))
    expected_symptoms = {symptom.symptom_id for symptom in case.task.goal.symptoms}
    unexplained = expected_symptoms - set(proposal.explained_symptoms)
    unexpected = set(proposal.explained_symptoms) - expected_symptoms
    unassociated = set(proposal.causal_adequacy.finding_refs) - supports
    _require(
        not (unexplained or unexpected or unassociated), "C1_INCOMPLETE_CAUSAL_BASIS",
        f"Missing symptoms {sorted(unexplained)}, unknown symptoms {sorted(unexpected)}, "
        f"Findings without selected hypothesis support {sorted(unassociated)}.",
    )
    proposal_findings = {
        *proposal.causal_adequacy.finding_refs,
        *(ref for anchor in proposal.anchors for ref in anchor.finding_refs),
        *(ref for item in proposal.alternatives for ref in item.finding_refs),
        *(ref for item in proposal.contradictions for ref in item.finding_refs),
    }
    _require(
        proposal_findings <= finding_refs.keys(),
        "C2_INVALID_FINDING",
        str(sorted(proposal_findings - finding_refs.keys())),
    )
    for row in chosen:
        previous = prior.get(row.ref)
        if previous and previous.unresolved_preconditions:
            _require(
                set(row.supported_findings) - set(previous.supported_findings),
                "C1_CLEARED_PRECONDITION_WITHOUT_NEW_SUPPORT",
                row.ref,
            )
        for target in row.fault_targets:
            ensure_decision_fault_target(case.task, target)

    unknowns = {
        row.ref: row
        for row in projected.critical_unknowns
        if row.status != "RESOLVED"
        or not row.resolutions
        or not row.resolutions[-1].finding_refs
        or not set(row.resolutions[-1].finding_refs) <= finding_refs.keys()
    }
    required_refs = {
        ref
        for row in projected.hypotheses
        if row.ref in selected
        for ref in row.necessary_unknown_refs
    }
    necessary_labels = {
        condition
        for row in chosen
        if row.ref in prior
        for condition in prior[row.ref].unresolved_preconditions
    }
    blocking_refs = required_refs.intersection(unknowns) | {
        ref
        for ref, row in unknowns.items()
        if ref in necessary_labels or row.question in necessary_labels
    }
    blocking_refs |= required_refs - {row.ref for row in projected.critical_unknowns}
    _require(not blocking_refs, "C1_NECESSARY_UNKNOWN_OPEN", str(sorted(blocking_refs)))
    anchors = {anchor.hypothesis_ref: anchor for anchor in proposal.anchors}
    _require(
        anchors.keys() == selected and len(anchors) == len(proposal.anchors),
        "C3_MISSING_OR_DUPLICATE_FAULT_ANCHOR",
    )
    for row in chosen:
        _require(
            set(row.fault_targets) == {anchors[row.ref].device}
            and set(anchors[row.ref].finding_refs) <= set(row.supported_findings),
            "C3_ATTRIBUTION_OR_BASIS_MISMATCH",
            row.ref,
        )

    for anchor in anchors.values():
        _require(
            set(anchor.finding_refs) <= finding_refs.keys(), "C2_INVALID_FINDING",
            str(sorted(set(anchor.finding_refs) - finding_refs.keys())),
        )
        _anchor_admission(case, anchor, finding_refs, evidence)
    unassessed = {
        ref: row
        for ref, row in unknowns.items()
        if (row.disposition == "OPEN" or (row.status == "OPEN" and ref in required_refs))
        and selected.intersection(row.hypothesis_refs)
    }
    if unassessed:
        details = "; ".join(
            f"{ref} ({row.status}): {row.question}"
            for ref, row in sorted(unassessed.items())
        )
        _require(False, "DECISION_RELEVANCE_UNASSESSED", details)

    conflicts = {ref for row in chosen for ref in row.conflicting_findings}
    previous_conflicts = {
        row.ref: {ref for audit in prior[row.ref].audits for ref in audit.conflicting_findings}
        | set(prior[row.ref].conflicting_findings)
        for row in chosen
        if row.ref in prior
    }
    conflicts.update(
        ref for refs in previous_conflicts.values() for ref in refs if ref in finding_refs
    )
    judgments = {item.finding_ref: item for item in proposal.contradictions}
    _require(
        len(judgments) == len(proposal.contradictions)
        and conflicts == judgments.keys()
        and not conflicts & supports,
        "C4_UNHANDLED_CONTRADICTION",
        str(sorted(conflicts - judgments.keys())),
    )
    conflict_revision: dict[tuple[str, str], int] = {}
    known_decisive = set()
    for row in chosen:
        if row.ref not in prior:
            continue
        for audit in prior[row.ref].audits:
            for ref in audit.conflicting_findings:
                conflict_revision.setdefault((row.ref, ref), audit.revision)
                if audit.explanation_status == "CONTRADICTED":
                    conflict_revision[row.ref, ref] = audit.revision
                    known_decisive.add(ref)
    for ref, item in judgments.items():
        _require(
            item.disposition != "DECISIVE"
            and set(item.finding_refs) <= supports
            and (ref not in known_decisive or item.disposition == "SUPERSEDED_BY_REVISION"),
            "C4_DECISIVE_OR_UNGROUNDED_CONTRADICTION",
            ref,
        )
        if item.disposition == "SUPERSEDED_BY_REVISION":
            _require(
                any(
                    row.ref in prior
                    and ref in previous_conflicts[row.ref]
                    and (
                        (
                            row.mechanism != prior[row.ref].mechanism
                            and set(item.finding_refs) - set(prior[row.ref].supported_findings)
                        )
                        or any(
                            audit.mechanism_changed
                            and audit.revision > conflict_revision.get((row.ref, ref), -1)
                            and audit.revision <= prior[row.ref].last_revision
                            and set(item.finding_refs).intersection(audit.finding_delta)
                            for audit in prior[row.ref].audits
                        )
                    )
                    for row in chosen
                ),
                "C4_UNGROUNDED_REVISION",
                ref,
            )

    candidates = {row.ref: row for row in projected.hypotheses if row.ref not in selected}
    alternatives = {item.hypothesis_ref: item for item in proposal.alternatives}
    _require(
        alternatives.keys() == candidates.keys()
        and len(alternatives) == len(proposal.alternatives),
        "C5_MISSING_ALTERNATIVE_JUDGMENT",
        str(sorted(candidates.keys() - alternatives.keys())),
    )
    for ref, item in alternatives.items():
        candidate = candidates[ref]
        if item.disposition == "REFUTED":
            _require(
                candidate.explanation_status == "CONTRADICTED"
                and set(item.finding_refs) <= set(candidate.conflicting_findings),
                "C5_UNGROUNDED_REFUTATION",
                ref,
            )
        elif item.disposition in {"SAME_RCA", "COEXISTS"}:
            shared = next(
                (a for a in anchors.values() if a.evidence_ref == item.anchor_evidence_ref), None
            )
            _require(
                shared is not None
                and set(candidate.fault_targets) == {shared.device}
                and set(item.finding_refs) <= set(candidate.supported_findings)
                and any(
                    item.anchor_evidence_ref in finding_refs[f].finding.evidence_refs
                    for f in item.finding_refs
                    if f in finding_refs
                ),
                "C5_INTERNAL_ANCHOR_EQUIVALENCE_UNGROUNDED",
                ref,
            )
        else:
            raise ContractViolation(f"C5_ALTERNATIVE_COULD_CHANGE_RCA: {ref}")

    used = supports | conflicts
    for item in (
        *proposal.contradictions,
        *proposal.alternatives,
    ):
        used.update(item.finding_refs)
    _require(
        used <= finding_refs.keys(), "C2_INVALID_FINDING", str(sorted(used - finding_refs.keys()))
    )
    supported_predicates = {
        finding_refs[ref].claim.model_dump_json(exclude={"polarity"}): finding_refs[
            ref
        ].finding.predicate_truth
        for ref in supports
    }
    for row in finding_refs.values():
        key = row.claim.model_dump_json(exclude={"polarity"})
        expected = supported_predicates.get(key)
        _require(
            expected is None or expected is row.finding.predicate_truth,
            "C4_CONFLICTING_CURRENT_FACT",
            row.finding.finding_id,
        )
    _require(decision_input.conclude_eligible, "DECISION_READY_PRECHECK_FAILED")

    used_evidence = {
        ref for finding_ref in used for ref in finding_refs[finding_ref].finding.evidence_refs
    }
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
            a.hypothesis_ref: span
            for a in anchors.values()
            if (span := evidence[a.evidence_ref].source_span) is not None
        },
        fault_reasons={
            a.hypothesis_ref: reason
            for a in anchors.values()
            if evidence[a.evidence_ref].fact.get("kind") == "route_map_sequence"
            and (
                reason := {"bgp_import": "import-policy", "bgp_export": "export-policy"}.get(
                    str(evidence[a.evidence_ref].fact.get("stage"))
                )
            )
        },
        finding_refs=tuple(sorted(used)),
        supporting_findings=tuple(sorted(supports)),
        conflicting_findings=tuple(sorted(conflicts)),
        evidence_versions={ref: evidence[ref].version for ref in sorted(used_evidence)},
        semantic_profile_digests=tuple(
            sorted(
                {
                    digest
                    for ref in used
                    if (digest := finding_refs[ref].finding.evaluation.semantics_profile_digest)
                }
            )
        ),
    )
