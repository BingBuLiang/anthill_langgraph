"""Synthetic L5 component tests for policy scope and presentation."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.context import initial_case_context
from anthill.case.context_pack import build_context_pack
from anthill.case.orchestration.decision_admission import admit_conclusion
from anthill.case.orchestration.explanation_graph import build_decision_input
from anthill.case.presentation import render_diagnosis_result
from anthill.case.scoping import initialize_scope
from anthill.contracts.case import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import (
    ContextEpochs,
    EpistemicStateSummary,
    EpochMatch,
    EvidenceSummary,
    FindingSummary,
    HypothesisAssessmentAudit,
    HypothesisStateSummary,
)
from anthill.contracts.enums import EvidenceOrigin, ObservationStatus, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.context import initial_network_context
from anthill.verification.objects import BgpRouteIdentity, default_route_query_semantics

DEVICE = "edge-a"
PREFIX = "198.51.100.0/24"
DESTINATION = "198.51.100.10"
PEER = "192.0.2.18"
POLICY = {
    "device": DEVICE,
    "vrf": "default",
    "afi_safi": "ipv4",
    "stage": "bgp_import",
    "policy_name": "IMPORT-UPLINK",
}
EPOCHS = ContextEpochs(config_epoch="cfg:test", state_epoch="state:test")
VERSION = VersionAnchor(**EPOCHS.model_dump(), observed_at=datetime(2026, 11, 26, tzinfo=UTC))


@pytest.mark.parametrize(
    ("view", "peer", "truth", "history"),
    [
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "split-binding"),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "stale-binding"),
        ("loc_rib", None, TruthValue.TRUE, None),
        ("adj_rib_in_pre_policy", "192.0.2.19", TruthValue.TRUE, None),
        ("adj_rib_in_post_policy", PEER, TruthValue.TRUE, None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.UNKNOWN, None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "processed"),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "omitted"),
    ],
)
def test_policy_conclusion_uses_structural_evidence_checks(view, peer, truth, history):
    case = CaseRecord(
        case_id="case:synthetic-policy",
        task=TaskContract(
            question="Destination unreachable at edge-a.",
            goal=DiagnosisGoal.single_symptom("Destination unreachable at edge-a."),
            readable_devices=frozenset({DEVICE}),
            output_spec=OutputSpec(
                format="LINE_RECORDS",
                delimiter=";",
                fields=("fault-node", "destination-IP", "fault-reason"),
                allowed_fault_reasons=("import-policy",),
            ),
        ),
    )

    def evidence(ref, subject, fact, *, config=False):
        return EvidenceRecord(
            evidence_id=ref,
            observation_id=f"obs:{ref}",
            case_id=case.case_id,
            subject_key=subject,
            fact=fact,
            version=VERSION,
            parser_version="fixture",
            coverage=Coverage(domain=subject, completeness="COMPLETE", negative_proof="OPEN_WORLD"),
            origin=EvidenceOrigin.EXPLICIT_CONFIG if config else EvidenceOrigin.OBSERVED_STATE,
            source_span=ConfigPath(
                blocks=("route-map IMPORT-UPLINK deny 5",),
                section="bgp",
                view="running",
                line_start=3,
                line_end=4,
                raw_line_start=3,
                raw_line_end=4,
            )
            if config
            else None,
            source_config_digest="sha256:" + "1" * 64 if config else None,
        )

    def summary(claim, ref, verdict, evidence_refs, **kwargs):
        return FindingSummary(
            claim=AtomicClaim.model_validate(claim),
            epoch_match=EpochMatch.MATCH,
            finding=VerificationFinding(
                finding_id=ref,
                claim_id=f"claim:{ref}",
                evaluation=VERSION.model_dump(include={"config_epoch", "state_epoch"})
                | {
                    "checker_model_version": "fixture",
                    "semantics_profile_id": "fixture-profile",
                    "semantics_profile_digest": "sha256:" + "2" * 64,
                },
                assertion_truth=verdict,
                predicate_truth=verdict,
                evidence_refs=evidence_refs,
                checker_version="test",
                **kwargs,
            ),
        )

    entry = evidence(
        "ev:seq5",
        "routing-policy:edge-a/import",
        {
            **POLICY,
            "kind": "route_map_sequence",
            "route_map": POLICY["policy_name"],
            "sequence": 5,
        },
        config=True,
    )
    binding = evidence(
        "ev:binding",
        "peer-policy-binding:edge-a",
        {
            "kind": "peer_policy_binding",
            "device": DEVICE,
            "peer": PEER,
            "direction": "in",
            "policy": POLICY["policy_name"],
        },
        config=True,
    )
    evaluation = summary(
        {
            "predicate": "POLICY_EVALUATES_TO",
            "subject": {"object_type": "ROUTING_POLICY", "identity": POLICY},
            "args": {
                "policy_name": POLICY["policy_name"],
                "expected_action": "DENY",
                "input_prefix": PREFIX,
            },
            "scope": {"device": DEVICE},
        },
        "f:policy",
        TruthValue.TRUE,
        [entry.evidence_id, binding.evidence_id],
        policy_action="DENY",
        policy_sequence=5,
    )
    route = BgpRouteIdentity(
        device=DEVICE,
        vrf="default",
        afi_safi="ipv4",
        prefix=PREFIX,
        table=view,
        peer=peer,
    )
    observed = evidence(
        "ev:route",
        route.proof_domain(default_route_query_semantics(route.prefix)),
        {"present": True, "prefix": PREFIX, "observed_prefixes": [PREFIX]},
    )
    runtime = summary(
        {
            "predicate": "EXISTS",
            "subject": {
                "object_type": "BGP_ROUTE",
                "identity": route.model_dump(mode="json", exclude_none=True),
            },
            "scope": {"device": DEVICE},
            "args": {"selection": "selected"},
        },
        "f:route",
        truth,
        [observed.evidence_id],
    )
    relation_rows = ()
    if history in {"split-binding", "stale-binding"}:
        evaluation = evaluation.model_copy(
            update={
                "finding": evaluation.finding.model_copy(
                    update={"evidence_refs": [entry.evidence_id]}
                ),
            }
        )
        relation = summary(
            {
                "predicate": "RELATION_EXISTS",
                "subject": {
                    "object_type": "BGP_PEER",
                    "identity": {
                        "device": DEVICE,
                        "vrf": "default",
                        "afi_safi": "ipv4",
                        "peer": PEER,
                    },
                },
                "scope": {"device": DEVICE},
                "args": {
                    "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
                    "policy": {"object_type": "ROUTING_POLICY", "identity": POLICY},
                },
            },
            "f:binding",
            TruthValue.TRUE,
            [binding.evidence_id],
        )
        if history == "stale-binding":
            relation = relation.model_copy(update={"epoch_match": EpochMatch.MISMATCH})
        relation_rows = (relation,)
    records = {row.evidence_id: row for row in (entry, binding, observed)}
    ledger = InMemoryEvidenceLedger()
    for row in records.values():
        ledger.append_once(row)
    scope = initialize_scope(task=case.task, case_id=case.case_id, known_topology=(DEVICE,))
    pack = build_context_pack(
        case=case,
        scope=scope,
        context=initial_case_context(case_id=case.case_id, scope=scope),
        network_view=initial_network_context(case.case_id),
        ledger=ledger,
        capabilities=containerlab_capabilities(),
        budget=BudgetLedger({}),
        budget_stage="VERIFICATION",
        epochs=EPOCHS,
    ).model_copy(
        update={
            "finding_summary": (evaluation, runtime, *relation_rows),
            "evidence_summary": tuple(
                EvidenceSummary(
                    **row.model_dump(
                        include={
                            "evidence_id",
                            "observation_id",
                            "subject_key",
                            "origin",
                            "coverage",
                            "version",
                            "parser_version",
                            "semantic_model_version",
                            "fact",
                        }
                    ),
                    epoch_match=EpochMatch.MATCH,
                    active=True,
                )
                for row in records.values()
            ),
        }
    )
    refs = ["f:policy", "f:route"] if truth is TruthValue.TRUE else ["f:policy"]
    refs += [row.finding.finding_id for row in relation_rows]
    turn = DiagnosisTurn.model_validate(
        {
            "hypotheses": [
                {
                    "ref": "H",
                    "mechanism": "Import policy rejects the received prefix.",
                    "rationale": "Policy runs on the route received from the bound peer.",
                    "explanation_status": "ADEQUATE",
                    "fault_targets": [DEVICE],
                    "supports": [{"meaning": "Local policy analysis", "basis_ids": refs}],
                    "evidence_refs": [entry.evidence_id],
                    "most_specific_localization": "IMPORT-UPLINK seq 5",
                }
            ],
            "critical_unknowns": [],
            "action": {
                "kind": "CONCLUDE",
                "selected_hypotheses": ["H"],
                "causal_adequacy": {
                    "evidence_refs": [entry.evidence_id],
                    "rationale": "Check the input and verdict.",
                },
                "explained_symptoms": ["symptom-1"],
                "anchors": [
                    {
                        "hypothesis_ref": "H",
                        "kind": "CONFIGURATION",
                        "device": DEVICE,
                        "localization": "route-map IMPORT-UPLINK deny 5",
                        "evidence_ref": entry.evidence_id,
                        "contribution": "The entry rejects the peer's prefix.",
                        "destination": DESTINATION,
                    }
                ],
            },
        }
    )
    precheck = build_decision_input(
        case_id=case.case_id,
        scope_revision=0,
        evidence_version="test",
        hypotheses=[row.model_dump(mode="json") for row in turn.hypotheses],
        critical_unknowns=[],
        budget_used={},
        budget_limits={},
        constraints=(),
        selected_refs=frozenset({"H"}),
        grounded_anchor_refs=frozenset({"H"}),
    )
    if history in {"processed", "omitted"}:
        peer_record = evidence(
            "ev:peer",
            "bgp-peer:edge-a",
            {
                "peer": PEER,
                "session_state": "Established",
            },
        )
        records[peer_record.evidence_id] = peer_record
        historical = summary(
            {
                "predicate": "EQUALS",
                "subject": {
                    "object_type": "BGP_PEER",
                    "identity": {
                        "device": DEVICE,
                        "vrf": "default",
                        "afi_safi": "ipv4",
                        "peer": PEER,
                    },
                },
                "scope": {"device": DEVICE},
                "args": {"attribute": "session_state", "expected": "Established"},
            },
            "f:earlier",
            TruthValue.TRUE,
            [peer_record.evidence_id],
        )
        pack = pack.model_copy(
            update={
                "finding_summary": (*pack.finding_summary, historical),
                "evidence_summary": (*pack.evidence_summary, EvidenceSummary(
                    **peer_record.model_dump(include={
                        "evidence_id", "observation_id", "subject_key", "origin", "coverage",
                        "version", "parser_version", "semantic_model_version", "fact",
                    }),
                    epoch_match=EpochMatch.MATCH, active=True,
                )),
                "epistemic_state": EpistemicStateSummary(
                    hypotheses=(
                        HypothesisStateSummary(
                            ref="H",
                            assessment="SUPPORTED",
                            mechanism=turn.hypotheses[0].mechanism,
                            last_revision=2,
                            audits=(
                                HypothesisAssessmentAudit(
                                    revision=1,
                                    explanation_status="CONTRADICTED",
                                ),
                                HypothesisAssessmentAudit(
                                    revision=2,
                                    explanation_status="ADEQUATE",
                                    mechanism_changed=True,
                                ),
                            ),
                        ),
                    )
                ),
            }
        )
        if history == "processed":
            payload = turn.model_dump(mode="json")
            payload["action"]["contradictions"] = [
                {
                    "disposition": "SUPERSEDED_BY_REVISION",
                    "evidence_refs": [peer_record.evidence_id],
                    "rationale": "The session is established. The revised mechanism is filtering.",
                }
            ]
            turn = DiagnosisTurn.model_validate(payload)

    turn = turn.model_copy(
        update={
            "decision_proposal": turn.action.to_decision_proposal(
                case_revision=case.revision,
                scope_revision=scope.revision,
                evidence_version="test",
            )
        }
    )
    observations = {row.observation_id: ObservationRecord(
        observation_id=row.observation_id, request_id="request:fixture", case_id=row.case_id,
        device=DEVICE, operation="READ_CLI", status="SUCCEEDED", collected_at=row.version.observed_at,
    ) for row in records.values()}
    result = admit_conclusion(case, turn, pack, EpistemicStateSummary(), precheck, records, observations)
    assert result.configuration_sources["H"] == entry.source_span
    expected_evidence = {entry.evidence_id, *({"ev:peer"} if history == "processed" else set())}
    assert set(result.evidence_ids) == expected_evidence
    assert result.config_epoch == EPOCHS.config_epoch
    rendered = render_diagnosis_result(result, case.task.output_spec)
    assert rendered == f"{DEVICE};{DESTINATION};import-policy"
    assert result.proposal.anchors[0].evidence_ref == entry.evidence_id

    second = turn.hypotheses[0].model_copy(update={"ref": "H2"})
    original_anchor = turn.decision_proposal.anchors[0]
    for anchors, expected in (
        ((original_anchor,), "missing anchor for ['H2']"),
        ((original_anchor, original_anchor, original_anchor.model_copy(update={"hypothesis_ref": "H2"})),
         "duplicate anchors for ['H']"),
        ((original_anchor, original_anchor.model_copy(update={"hypothesis_ref": "H3"})),
         "anchors for unselected hypotheses ['H3']"),
    ):
        invalid = turn.model_copy(update={
            "hypotheses": (*turn.hypotheses, second),
            "decision_proposal": turn.decision_proposal.model_copy(update={
                "selected_hypotheses": ("H", "H2"), "anchors": anchors,
            }),
        })
        with pytest.raises(ContractViolation) as error:
            admit_conclusion(case, invalid, pack, EpistemicStateSummary(), precheck, records, observations)
        assert "C3_MISSING_OR_DUPLICATE_FAULT_ANCHOR" in str(error.value)
        assert "selected_hypotheses ['H', 'H2']" in str(error.value)
        assert expected in str(error.value)
        if "missing" in expected:
            assert "Either select only ['H'] or provide an anchor for each" in str(error.value)

    # An anchor may cite a different current record than the hypothesis itself.
    anchor = turn.decision_proposal.anchors[0].model_copy(
        update={"evidence_ref": binding.evidence_id, "localization": "BGP neighbor import binding"}
    )
    anchor_turn = turn.model_copy(update={
        "decision_proposal": turn.decision_proposal.model_copy(update={"anchors": (anchor,)})
    })
    anchored = admit_conclusion(case, anchor_turn, pack, EpistemicStateSummary(), precheck, records, observations)
    assert anchored.proposal.anchors[0].evidence_ref == binding.evidence_id
    assert set(anchored.evidence_ids) == expected_evidence | {binding.evidence_id}
    assert anchored.evidence_versions[binding.evidence_id] == binding.version
    assert anchored.anchor_bindings["H"].subject_key == binding.subject_key
    assert anchored.anchor_bindings["H"].config_path == binding.source_span
    assert anchored.localization["H"] == "BGP neighbor import binding"
    anchor_only_turn = anchor_turn.model_copy(update={"decision_proposal":
        anchor_turn.decision_proposal.model_copy(update={"contradictions": ()})})
    for gate, code in (
        ({"delivered": lambda ref: ref != binding.evidence_id}, "EVIDENCE_NOT_DELIVERED"),
        ({"is_active": lambda ref: ref != binding.evidence_id}, "EVIDENCE_STALE"),
        ({"permitted": lambda source: source.observation_id != binding.observation_id},
         "EVIDENCE_OUTSIDE_SCOPE"),
    ):
        with pytest.raises(ContractViolation, match=code) as error:
            admit_conclusion(case, anchor_only_turn, pack, EpistemicStateSummary(), precheck,
                             records, observations, **gate)
        assert error.value.feedback()["field_path"] == "action.anchors[0].evidence_ref"
    wrong_device = anchor.model_copy(update={"device": "unrelated"})
    mismatched = anchor_only_turn.model_copy(update={"decision_proposal":
        anchor_only_turn.decision_proposal.model_copy(update={"anchors": (wrong_device,)})})
    with pytest.raises(ContractViolation, match="CONFIGURATION_ANCHOR_DEVICE_MISMATCH") as error:
        admit_conclusion(case, mismatched, pack, EpistemicStateSummary(), precheck,
                         records, observations)
    assert error.value.feedback()["field_path"] == "action.anchors[0].device"
    for invalid_records, invalid_observations in (
        ({key: value for key, value in records.items() if key != binding.evidence_id}, observations),
        (records, {key: value for key, value in observations.items() if key != binding.observation_id}),
        (records | {binding.evidence_id: binding.model_copy(update={
            "version": binding.version.model_copy(update={"config_epoch": "old"}),
        })}, observations),
        (records, observations | {binding.observation_id: observations[binding.observation_id].model_copy(
            update={"status": ObservationStatus.FAILED},
        )}),
    ):
        with pytest.raises(ContractViolation, match="EVIDENCE_(NOT_FOUND|SOURCE_UNAVAILABLE|STALE)"):
            admit_conclusion(case, anchor_only_turn, pack, EpistemicStateSummary(), precheck,
                             invalid_records, invalid_observations)

    for refs, code in (
        ((), "HYPOTHESIS_EVIDENCE_REQUIRED"),
        (("ev:missing",), "EVIDENCE_NOT_FOUND"),
    ):
        invalid_turn = turn.model_copy(
            update={"hypotheses": (turn.hypotheses[0].model_copy(update={"evidence_refs": refs}),)}
        )
        with pytest.raises(ContractViolation, match=code):
            admit_conclusion(case, invalid_turn, pack, EpistemicStateSummary(), precheck,
                             records, observations)


def test_conclude_cannot_delegate_or_omit_causal_basis() -> None:
    payload = {
        "hypotheses": [{"ref": "H", "mechanism": "Example", "rationale": "Example"}],
        "critical_unknowns": [],
        "action": {
            "kind": "CONCLUDE",
            "case_revision": 0,
            "scope_revision": 0,
            "evidence_version": "test",
        },
    }
    with pytest.raises(ValidationError, match="Field required"):
        DiagnosisTurn.model_validate(payload)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(
            {
                "hypotheses": payload["hypotheses"],
                "critical_unknowns": [],
                "action": {**payload["action"], "reason": "Mixed actions"},
            }
        )
