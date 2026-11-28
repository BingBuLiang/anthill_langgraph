"""Plan 02.5-P1 Part B tests: question protocol, closure relevance, material refs, duplicate reads."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from gda_fixtures import validate_scripted_turn
import pytest
from test_diagnose_entry import PREFIX, inspect_row, scenario, write_dotenv

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.decision_admission import admit_conclusion
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.case.orchestration.explanation_graph import build_decision_input
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import (
    ContextPack,
    EpochMatch,
    EpistemicStateSummary,
    FindingSummary,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.enums import (
    CaseStatus,
    EvidenceOrigin,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal, DiagnosisTurn
from anthill.network.environment import LabEnvironment


def _admission_fixture() -> tuple[
    CaseRecord, ContextPack, dict[str, EvidenceRecord], dict[str, FindingSummary],
]:
    now = datetime.now(UTC)
    task = TaskContract(
        question="BGP peer is down.",
        goal=DiagnosisGoal.model_validate({"symptoms": [{"symptom_id": "S1", "description": "BGP down"}]}),
        readable_devices=frozenset({"CE"}),
        allowed_operations=frozenset({"READ_BGP_PEER"}),
    )
    case = CaseRecord(case_id="case:partb", revision=1, task=task, status=CaseStatus.RUNNING)
    ev = EvidenceRecord(
        evidence_id="ev:1",
        observation_id="obs:1",
        case_id="case:partb",
        subject_key="CE/bgp_peer/192.0.2.6",
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability="READ_BGP_PEER",
        parser_version="frr-1.0",
        fact={"peer": "192.0.2.6", "session_state": "Active"},
        coverage=Coverage(domain="bgp-peer", completeness="COMPLETE", negative_proof="CLOSED_WORLD"),
        version=VersionAnchor(observed_at=now, config_epoch="cfg1", state_epoch="st1"),
    )
    claim = AtomicClaim.model_validate({
        "predicate": PredicateName.EQUALS,
        "subject": {
            "object_type": ObjectType.BGP_PEER,
            "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6"},
        },
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4"},
        "args": {"attribute": "session_state", "expected": "Established"},
    })
    finding = VerificationFinding(
        finding_id="vf-1",
        claim_id="claim:1",
        predicate_truth=TruthValue.FALSE,
        assertion_truth=TruthValue.FALSE,
        evaluation=EvaluationContext(
            target_time=now,
            config_epoch="cfg1",
            state_epoch="st1",
            checker_model_version="1.0",
        ),
        evidence_refs=("ev:1",),
        checker_id="bgp-peer",
        checker_version="1.0",
    )
    fs = FindingSummary(claim=claim, finding=finding, epoch_match=EpochMatch.MATCH)
    ctx = ContextPack.model_construct(
        case_id="case:partb",
        question=task.question,
        diagnosis_goal=task.goal,
        finding_summary=(fs,),
        epistemic_state=EpistemicStateSummary(),
        evidence_summary=(),
    )
    return case, ctx, {"ev:1": ev}, {"vf-1": fs}


@pytest.mark.parametrize(
    "scenario", [
        "current", "committed", "insufficient", "override", "invalid", "unknown",
        "stale_support", "unresolved", "multiple_blockers", "blocking_unknown", "duplicate",
    ],
)
def test_closure_skips_historical_ordinary_questions_without_backfill(scenario: str) -> None:
    case, ctx, evidence, _ = _admission_fixture()
    state = EpistemicState(case_id="case:partb")
    state.record_turn({
        "hypotheses": [
            {"ref": "H1", "assessment": "PROPOSED", "mechanism": "Session Active.", "rationale": "Check CE."},
            {"ref": "H2", "assessment": "PROPOSED", "mechanism": "Hold timer expired.", "rationale": "Check timer."},
        ],
        "critical_unknowns": [
            {"ref": "Q-hist-h2", "hypothesis_refs": ["H2"], "question": "What is hold timer on H2?"},
            {"ref": "Q-ans-h1", "hypothesis_refs": ["H1"], "question": "Was BGP config checked?"},
            {"ref": "Q-drop-h1", "hypothesis_refs": ["H1"], "question": "Are interface counters clean?"},
        ],
        "question_dispositions": [
            {"question_ref": "Q-ans-h1", "outcome": "ANSWERED", "reason": "Confirmed.", "answer": "Yes", "basis_refs": ["ev:1"]},
            {"question_ref": "Q-drop-h1", "outcome": "DROPPED", "reason": "Irrelevant once Active observed."},
        ],
    }, revision=0)
    state.record_turn({
        "hypotheses": [
            {
                "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
                "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
                "finding_refs": ["vf-1"], "supported_findings": ["vf-1"],
                "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            },
            {
                "ref": "H2", "assessment": "WEAKENED", "mechanism": "Hold timer expired.",
                "rationale": "Refuted.", "fault_targets": ["CE"],
                "conflicting_findings": ["vf-1"], "explanation_status": "CONTRADICTED",
            },
        ],
    }, revision=1)
    projected = state.summary()
    resolved_turn = DiagnosisTurn.model_validate({
        "hypotheses": [
            {
                "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
                "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
                "finding_refs": ["vf-1"], "supported_findings": ["vf-1"],
                "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            },
            {
                "ref": "H2", "assessment": "WEAKENED", "mechanism": "Hold timer expired.",
                "rationale": "Refuted.", "fault_targets": ["CE"],
                "conflicting_findings": ["vf-1"], "explanation_status": "CONTRADICTED",
            },
        ],
        "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H1"],
            "explained_symptoms": ["S1"],
            "causal_adequacy": {"finding_refs": ["vf-1"], "rationale": "Session Active."},
            "anchors": [{
                "hypothesis_ref": "H1", "kind": "NON_CONFIGURATION", "device": "CE",
                "subject_key": "CE/bgp_peer/192.0.2.6", "evidence_ref": "ev:1",
                "finding_refs": ["vf-1"], "contribution": "Peer Active.",
            }],
            "alternatives": [{"hypothesis_ref": "H2", "disposition": "REFUTED", "finding_refs": ["vf-1"], "rationale": "Contradicted by vf-1."}],
        },
    })
    resolved_turn = resolved_turn.model_copy(update={
        "decision_proposal": resolved_turn.action.to_decision_proposal(
            case_revision=1, scope_revision=0, evidence_version="sha256:0",
        ),
    })
    ready = build_decision_input(
        case_id=case.case_id, scope_revision=0, evidence_version="sha256:0",
        hypotheses=[row.model_dump(mode="json") for row in projected.hypotheses],
        critical_unknowns=[row.model_dump(mode="json") for row in projected.critical_unknowns],
        available_findings={"vf-1": "FALSE"}, budget_used={}, budget_limits={}, constraints=(),
        decision_category="CONCLUDE", selected_refs=frozenset({"H1"}),
        grounded_anchor_refs=frozenset({"H1"}),
    )
    assert projected.hypotheses[0].explanation_status == "ADEQUATE"
    assert ready.conclude_eligible is True
    if scenario != "current":
        committed = projected.hypotheses[0]
        if scenario == "insufficient":
            committed = committed.model_copy(update={"explanation_status": "INSUFFICIENT"})
        elif scenario == "invalid":
            committed = committed.model_copy(update={"assessment": "INVALID"})
        elif scenario == "unresolved":
            committed = committed.model_copy(update={"unresolved_preconditions": ("Q-missing",)})
        ctx = ctx.model_copy(update={"epistemic_state": projected.model_copy(update={
            "hypotheses": (committed, *projected.hypotheses[1:]),
        })})
        if scenario == "override":
            revised = resolved_turn.hypotheses[0].model_copy(update={
                "explanation_status": "INSUFFICIENT",
            })
            resolved_turn = resolved_turn.model_copy(update={"hypotheses": (revised,)})
        elif scenario != "multiple_blockers":
            resolved_turn = resolved_turn.model_copy(update={"hypotheses": ()})
        if scenario == "multiple_blockers":
            first = resolved_turn.hypotheses[0].model_copy(update={
                "unresolved_preconditions": ("peer established", "route present"),
            })
            second = resolved_turn.hypotheses[1].model_copy(update={
                "unresolved_preconditions": ("timer verified",),
                "explanation_status": "INSUFFICIENT",
            })
            resolved_turn = resolved_turn.model_copy(update={
                "hypotheses": (first, second),
                "decision_proposal": resolved_turn.decision_proposal.model_copy(update={
                    "selected_hypotheses": ("H1", "H2"),
                    "blocking_unknown_refs": ("Q-block",),
                }),
            })
        elif scenario == "blocking_unknown":
            resolved_turn = resolved_turn.model_copy(update={
                "decision_proposal": resolved_turn.decision_proposal.model_copy(update={
                    "blocking_unknown_refs": ("Q-block",),
                }),
            })
        if scenario == "unknown":
            ctx = ctx.model_copy(update={"epistemic_state": EpistemicStateSummary()})
        elif scenario == "stale_support":
            ctx = ctx.model_copy(update={"finding_summary": ()})
        elif scenario == "duplicate":
            proposal = resolved_turn.decision_proposal.model_copy(update={
                "selected_hypotheses": ("H1", "H1"),
            })
            resolved_turn = resolved_turn.model_copy(update={"decision_proposal": proposal})
        error = {
            "insufficient": "C1_UNRESOLVED_PRECONDITION",
            "override": "C1_UNRESOLVED_PRECONDITION",
            "invalid": "INVALID_COMMITTED_HYPOTHESIS",
            "unknown": "UNKNOWN_SELECTED_HYPOTHESIS",
            "duplicate": "UNKNOWN_SELECTED_HYPOTHESIS",
            "stale_support": "C2_INVALID_FINDING",
            "unresolved": "C1_UNRESOLVED_PRECONDITION",
            "multiple_blockers": "C1_UNRESOLVED_PRECONDITION",
            "blocking_unknown": "C1_UNRESOLVED_PRECONDITION",
        }.get(scenario)
        if error:
            with pytest.raises(ContractViolation, match=error) as exc_info:
                admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence)
            detail = str(exc_info.value)
            if scenario == "unresolved":
                assert "H1" in detail and "Q-missing" in detail
                assert "only when supported by current evidence" in detail
                assert "add new supporting Findings" in detail
            if scenario in {"insufficient", "override"}:
                assert "H1" in detail and "INSUFFICIENT" in detail
            if scenario == "multiple_blockers":
                assert all(value in detail for value in (
                    "H1", "peer established", "route present", "H2", "timer verified",
                    "INSUFFICIENT", "Q-block",
                ))
            if scenario == "blocking_unknown":
                assert "Q-block" in detail and "Selected hypotheses" not in detail
            return
    result = admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence)
    assert result.proposal.selected_hypotheses == ("H1",)


def test_open_question_on_selected_and_necessary_superseded_cannot_bypass() -> None:
    case, ctx, evidence, _ = _admission_fixture()
    state = EpistemicState(case_id="case:partb")
    state.record_turn({
        "hypotheses": [{
            "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
            "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
            "finding_refs": ["vf-1"], "supported_findings": ["vf-1"],
            "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            "necessary_unknown_refs": ["Q-nec"],
        }],
        "critical_unknowns": [
            {"ref": "Q-open", "hypothesis_refs": ["H1"], "question": "Unassessed open question?"},
            {"ref": "Q-nec", "hypothesis_refs": ["H1"], "question": "Necessary formal check?"},
        ],
    }, revision=0)
    # Superseding Q-nec and dropping Q-open still cannot bypass C1_NECESSARY_UNKNOWN_OPEN.
    state.record_turn({
        "hypotheses": [],
        "critical_unknowns": [
            {"ref": "Q-nec-2", "hypothesis_refs": ["H1"], "question": "Rephrased?", "supersedes_ref": "Q-nec"},
        ],
        "question_dispositions": [
            {"question_ref": "Q-open", "outcome": "DROPPED", "reason": "No longer needed."},
            {"question_ref": "Q-nec-2", "outcome": "ANSWERED", "reason": "Answered informally.", "answer": "Yes", "basis_refs": ["ev:1"]},
        ],
    }, revision=1)
    projected = state.summary()
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
    resolved_turn = DiagnosisTurn.model_validate({
        "hypotheses": [{
            "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
            "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
            "finding_refs": ["vf-1"], "supported_findings": ["vf-1"],
            "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
        }],
        "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H1"],
            "explained_symptoms": ["S1"],
            "causal_adequacy": {"finding_refs": ["vf-1"], "rationale": "Session Active."},
            "anchors": [{
                "hypothesis_ref": "H1", "kind": "NON_CONFIGURATION", "device": "CE",
                "subject_key": "CE/bgp_peer/192.0.2.6", "evidence_ref": "ev:1",
                "finding_refs": ["vf-1"], "contribution": "Peer Active.",
            }],
        },
    })
    resolved_turn = resolved_turn.model_copy(update={
        "decision_proposal": resolved_turn.action.to_decision_proposal(
            case_revision=1, scope_revision=0, evidence_version="sha256:0",
        ),
    })
    ready = build_decision_input(
        case_id=case.case_id, scope_revision=0, evidence_version="sha256:0",
        hypotheses=[row.model_dump(mode="json") for row in projected.hypotheses],
        critical_unknowns=[row.model_dump(mode="json") for row in projected.critical_unknowns],
        available_findings={"vf-1": "FALSE"}, budget_used={}, budget_limits={}, constraints=(),
        decision_category="CONCLUDE", selected_refs=frozenset({"H1"}),
        grounded_anchor_refs=frozenset({"H1"}),
    )
    assert ready.conclude_eligible is False
    with pytest.raises(ContractViolation, match="C1_NECESSARY_UNKNOWN_OPEN"):
        admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence)


@pytest.mark.asyncio
async def test_obs_basis_resolves_unique_rejects_ambiguous_and_resolves_reworded_formal_cu(
    tmp_path: Path, fake_docker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify: (1) unique delivered obs: resolves deterministically, (2) reworded VERIFY_FORMAL resolves CU, (3) duplicate read carries rich metadata."""
    peer = "192.0.2.6"
    selector = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer}
    fake_docker.configure(scenario(present=False) | {
        "exec": {"stdout": json.dumps({peer: {"bgpState": "Active"}})},
    })
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "partb.sqlite")
    case_id = "case:partb-obs"

    class Model:
        async def propose(self, role: str, instructions: str, payload: object, schema: type[Any]) -> Any:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE",
                        "relevance": "Check peer session state.",
                        "addresses_refs": ["Q-peer"],
                        "claim": {
                            "predicate": "EQUALS",
                            "subject": {"object_type": "BGP_PEER", "identity": selector},
                            "scope": {"device": "CE"},
                            "args": {"attribute": "session_state", "expected": "Established"},
                        },
                    }],
                }})
            rev = payload["diagnosis_revision"]
            ctx = payload["context_pack"]
            if rev == 0:
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{
                        "ref": "H1", "mechanism": "Peer session down.",
                        "rationale": "Check peer.", "fault_targets": ["CE"],
                    }],
                    "critical_unknowns": [{
                        "ref": "Q-peer",
                        "question": "Is CE BGP peer 192.0.2.6 in Established state?",
                        "hypothesis_refs": ["H1"],
                    }],
                    "action": {
                        "kind": "READ_NETWORK",
                        "investigate_question": "Q-peer",
                        "request": {
                            "device": "CE", "operation": "READ_BGP_PEER",
                            "scope": {"vrf": "default", "afi_safi": "ipv4"},
                            "args": {"peer": peer},
                            "purpose": "Inspect CE peer state.",
                        },
                    },
                })
            if rev == 1:
                assert ctx.get("read_feedback") is not None
                obs_id = ctx["read_feedback"]["observation_id"]
                # Cite obs:... (unique delivered Evidence) AND duplicate read to inspect enriched feedback!
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [],
                    "question_dispositions": [{
                        "question_ref": "Q-peer",
                        "outcome": "ANSWERED",
                        "answer": "Peer is in Active state.",
                        "reason": "Observed peer state.",
                        "basis_refs": [obs_id],
                    }],
                    "action": {
                        "kind": "READ_NETWORK",
                        "request": {
                            "device": "CE", "operation": "READ_BGP_PEER",
                            "scope": {"vrf": "default", "afi_safi": "ipv4"},
                            "args": {"peer": peer},
                            "purpose": "Duplicate check.",
                        },
                    },
                })
            if rev == 2 and payload.get("admission_feedback"):
                fb = payload["admission_feedback"]
                assert fb["code"] == "DIAGNOSIS_READ_ALREADY_OBSERVED"
                assert fb["new_observation"] is False
                assert fb["existing_observation_id"].startswith("obs:")
                assert fb["existing_evidence"]
                # Verify formally with REWORDED question (no exact string equality required!)
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{
                        "ref": "H1", "mechanism": "Peer session down.",
                        "rationale": "Check formally.", "fault_targets": ["CE"],
                        "unknowns": ["Is CE BGP peer 192.0.2.6 in Established state?"],
                    }],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_BGP_PEER",
                        "targets": [selector],
                        "question": "Formally verify whether CE peer 192.0.2.6 is Established.",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_ref": "H1",
                        "investigate_question": "Q-peer",
                    },
                })
            # Reached after VERIFY_FORMAL: Q-peer must now be RESOLVED despite reworded question!
            q_peer = next(row for row in ctx["epistemic_state"]["critical_unknowns"] if row["ref"] == "Q-peer")
            assert q_peer["status"] == "RESOLVED"
            assert q_peer["latest_investigation"]["status"] == "ANSWERED"
            assert all(ref.startswith("ev:") for ref in q_peer["latest_investigation"]["evidence_refs"])
            assert q_peer["latest_investigation"]["finding_refs"]
            return validate_scripted_turn(schema, payload, {
                "action": {"kind": "ABSTAIN", "reason": "Verified CU resolution and basis resolution."},
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="partb-obs",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"},
    ))
    assert outcome.status is CaseStatus.ABSTAINED, outcome.rendered_answer


@pytest.mark.asyncio
async def test_obs_basis_rejects_ambiguous_config_and_lists_candidates(
    tmp_path: Path, fake_docker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one observation produces multiple delivered Evidence IDs, obs: rejects with candidate list."""
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "partb-ambig.sqlite")
    case_id = "case:partb-ambig"
    seen_candidates: list[str] = []

    class Model:
        async def propose(self, role: str, instructions: str, payload: object, schema: type[Any]) -> Any:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            rev = payload["diagnosis_revision"]
            ctx = payload["context_pack"]
            if rev == 0:
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{"ref": "H1", "mechanism": "Import filter drops route.", "rationale": "Check config.", "fault_targets": ["CE"]}],
                    "critical_unknowns": [{"ref": "Q-cfg", "question": "Does CE bind an import policy?", "hypothesis_refs": ["H1"]}],
                    "action": {
                        "kind": "READ_NETWORK",
                        "investigate_question": "Q-cfg",
                        "request": {
                            "device": "CE", "operation": "READ_DEVICE_CONFIG",
                            "args": {"section": "bgp"}, "purpose": "Inspect BGP config.",
                        },
                    },
                })
            if rev == 1 and not payload.get("admission_feedback"):
                read_feedback = ctx["read_feedback"]
                obs_id = read_feedback["observation_id"]
                groups = [row for row in ctx["evidence_summary"]
                          if row.get("group_type") == "shared_config_evidence"
                          and row["common"]["observation_id"] == obs_id]
                assert groups, "Expected the real config read to be shown as a group"
                evidence_ids = [entry["evidence_id"] for group in groups
                                for entry in group["evidence"]]
                assert len(evidence_ids) > 1
                return validate_scripted_turn(schema, payload, {
                    "question_dispositions": [{
                        "question_ref": "Q-cfg",
                        "outcome": "ANSWERED",
                        "answer": "Policy bound.",
                        "reason": "Config read shows multiple rules.",
                        "basis_refs": [obs_id],
                    }],
                    "action": {"kind": "ABSTAIN", "reason": "Test ambiguous obs."},
                })
            fb = payload["admission_feedback"]
            assert fb["code"] == "INVALID_QUESTION_ANSWER_BASIS"
            assert "multiple delivered current references" in fb["reason"]
            obs_id = ctx["read_feedback"]["observation_id"]
            evidence_ids = [entry["evidence_id"] for row in ctx["evidence_summary"]
                            if row.get("group_type") == "shared_config_evidence"
                            and row["common"]["observation_id"] == obs_id
                            for entry in row["evidence"]]
            assert len(evidence_ids) > 1
            assert any(evidence_id in fb["reason"] for evidence_id in evidence_ids)
            seen_candidates.append(fb["reason"])
            return validate_scripted_turn(schema, payload, {
                "question_dispositions": [{
                    "question_ref": "Q-cfg",
                    "outcome": "ANSWERED",
                    "answer": "Policy bound.",
                    "reason": "Cited specific Evidence ID.",
                    "basis_refs": [evidence_ids[0]],
                }],
                "action": {"kind": "ABSTAIN", "reason": "Finished after resolving exact ref."},
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="partb-ambig",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"},
    ))
    assert outcome.status is CaseStatus.ABSTAINED, outcome.rendered_answer
    assert len(seen_candidates) == 1
