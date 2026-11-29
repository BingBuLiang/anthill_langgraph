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
from anthill.contracts.enums import EvidenceOrigin, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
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
    ("view", "peer", "truth", "history", "rejection"),
    [
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, None, None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "split-binding", None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "stale-binding", "C2_INVALID_FINDING"),
        ("loc_rib", None, TruthValue.TRUE, None, "C1_POLICY_INPUT_UNVERIFIED"),
        (
            "adj_rib_in_pre_policy",
            "192.0.2.19",
            TruthValue.TRUE,
            None,
            "C1_POLICY_INPUT_UNVERIFIED",
        ),
        ("adj_rib_in_post_policy", PEER, TruthValue.TRUE, None, "C1_POLICY_INPUT_UNVERIFIED"),
        ("adj_rib_in_pre_policy", PEER, TruthValue.UNKNOWN, None, "C1_POLICY_INPUT_UNVERIFIED"),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "processed", None),
        ("adj_rib_in_pre_policy", PEER, TruthValue.TRUE, "omitted", "C4_UNHANDLED_CONTRADICTION"),
    ],
)
def test_policy_conclusion_requires_exact_observed_input(view, peer, truth, history, rejection):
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
                    "finding_refs": refs,
                    "supported_findings": refs,
                    "evidence_refs": [entry.evidence_id],
                    "most_specific_localization": "IMPORT-UPLINK seq 5",
                }
            ],
            "critical_unknowns": [],
            "action": {
                "kind": "CONCLUDE",
                "selected_hypotheses": ["H"],
                "causal_adequacy": {
                    "finding_refs": refs,
                    "rationale": "Check the input and verdict.",
                },
                "explained_symptoms": ["symptom-1"],
                "anchors": [
                    {
                        "hypothesis_ref": "H",
                        "kind": "CONFIGURATION",
                        "device": DEVICE,
                        "subject_key": entry.subject_key,
                        "evidence_ref": entry.evidence_id,
                        "finding_refs": refs,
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
        available_findings={"f:policy": "TRUE", "f:route": truth.value}
        | {row.finding.finding_id: "TRUE" for row in relation_rows},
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
                            supported_findings=tuple(refs),
                            audits=(
                                HypothesisAssessmentAudit(
                                    revision=1,
                                    explanation_status="CONTRADICTED",
                                    conflicting_findings=("f:earlier",),
                                ),
                                HypothesisAssessmentAudit(
                                    revision=2,
                                    explanation_status="ADEQUATE",
                                    mechanism_changed=True,
                                    finding_delta=("f:policy", "f:route"),
                                    conflicting_findings=("f:earlier",),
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
                    "finding_ref": "f:earlier",
                    "disposition": "SUPERSEDED_BY_REVISION",
                    "finding_refs": ["f:policy", "f:route"],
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
    if history == "stale-binding":
        with pytest.raises(ContractViolation, match="INVALID_DECISION_FINDING"):
            admit_conclusion(case, turn, pack, EpistemicStateSummary(), precheck, records)
        return
    result = admit_conclusion(case, turn, pack, EpistemicStateSummary(), precheck, records)
    assert result.configuration_sources["H"] == entry.source_span
    assert result.evidence_ids == (entry.evidence_id,)
    assert result.config_epoch == EPOCHS.config_epoch
    rendered = render_diagnosis_result(result, case.task.output_spec)
    assert rendered == f"{DEVICE};{DESTINATION};import-policy"
    assert result.proposal.anchors[0].evidence_ref == entry.evidence_id

    # An anchor may cite a different current record than the hypothesis itself.
    anchor = turn.decision_proposal.anchors[0].model_copy(
        update={"evidence_ref": binding.evidence_id}
    )
    anchor_turn = turn.model_copy(update={
        "decision_proposal": turn.decision_proposal.model_copy(update={"anchors": (anchor,)})
    })
    anchored = admit_conclusion(case, anchor_turn, pack, EpistemicStateSummary(), precheck, records)
    assert anchored.proposal.anchors[0].evidence_ref == binding.evidence_id
    assert set(anchored.evidence_ids) == {entry.evidence_id, binding.evidence_id}
    assert anchored.evidence_versions[binding.evidence_id] == binding.version
    for changes in ({"active": False}, {"epoch_match": EpochMatch.MISMATCH}):
        summaries = tuple(
            row.model_copy(update=changes) if row.evidence_id == binding.evidence_id else row
            for row in pack.evidence_summary
        )
        # Remove findings that also refer to this evidence to isolate anchor validation.
        anchor_pack = pack.model_copy(update={"evidence_summary": summaries, "finding_summary": ()})
        proposal = anchor_turn.decision_proposal.model_copy(update={
            "causal_adequacy": None,
            "anchors": (anchor.model_copy(update={"finding_refs": ()}),),
            "contradictions": (),
        })
        with pytest.raises(ContractViolation, match="INVALID_ANCHOR_EVIDENCE"):
            admit_conclusion(
                case, anchor_turn.model_copy(update={"decision_proposal": proposal}),
                anchor_pack, EpistemicStateSummary(), precheck, records,
            )

    for refs, summaries, code in (
        ((), pack.evidence_summary, "HYPOTHESIS_EVIDENCE_REQUIRED"),
        (("ev:missing",), pack.evidence_summary, "INVALID_HYPOTHESIS_EVIDENCE"),
        (
            (entry.evidence_id,),
            tuple(row.model_copy(update={"active": False}) for row in pack.evidence_summary),
            "INVALID_HYPOTHESIS_EVIDENCE",
        ),
        (
            (entry.evidence_id,),
            tuple(
                row.model_copy(update={"epoch_match": EpochMatch.MISMATCH})
                for row in pack.evidence_summary
            ),
            "INVALID_HYPOTHESIS_EVIDENCE",
        ),
    ):
        invalid_turn = turn.model_copy(
            update={"hypotheses": (turn.hypotheses[0].model_copy(update={"evidence_refs": refs}),)}
        )
        with pytest.raises(ContractViolation, match=code):
            admit_conclusion(
                case,
                invalid_turn,
                pack.model_copy(update={"evidence_summary": summaries}),
                EpistemicStateSummary(),
                precheck,
                records,
            )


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
