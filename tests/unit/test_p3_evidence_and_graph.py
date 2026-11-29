"""Unit tests for SDO-P3 structure-aware chunking, candidate interpretations, and E-C-H Graph."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.case.orchestration.explanation_graph import build_explanation_graph
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import CandidateInterpretation
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.explanation import ExplanationEdgeKind
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.diagnosis.general_diagnosis.supervisor import AbstainAction, DiagnosisTurn, Hypothesis
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState


def _setup_access(tmp_path: Path, raw_bytes: bytes) -> tuple[EvidenceAccess, str]:
    store = SQLiteDomainStore(tmp_path / "p3.db")
    case = CaseRecord(
        case_id="case-p3-unit",
        task=TaskContract(
            question="Inspect OSPF config",
            goal=DiagnosisGoal(
                symptoms=(ReportedSymptom(symptom_id="s1", description="OSPF down"),)
            ),
            readable_devices=("CE",),
            allowed_operations=(READ_CLI,),
        ),
    )
    with store.transaction(write=True) as tx:
        tx.create(case)
    digest = store.raw_outputs(case.case_id).put(raw_bytes)
    req = ReadRequest(
        case_id=case.case_id,
        request_id="req-1",
        device="CE",
        operation=READ_CLI,
        args={"command": "show running-config ospfd"},
    )
    obs = ObservationRecord(
        observation_id="obs-p3-1",
        request_id=req.request_id,
        case_id=case.case_id,
        device="CE",
        operation=READ_CLI,
        status=ObservationStatus.SUCCEEDED,
        collected_at=datetime.now(UTC),
        raw_archive_status="AVAILABLE",
        raw_output_refs=(
            RawOutputRef(
                stream="stdout",
                digest=digest,
                captured_bytes=len(raw_bytes),
                capture_complete=True,
            ),
        ),
        normalization_status="UNSUPPORTED",
        normalization_error="RAW_CLI_UNPARSED",
        request=req,
    )
    with store.transaction(write=True) as tx:
        tx.append_observation(obs)
    budget = BudgetLedger({
        BudgetResource.EVIDENCE_ACCESS: 20,
        BudgetResource.ARCHIVE_SCAN_BYTES: 100_000,
        BudgetResource.MODEL_RAW_BYTES: 100_000,
    })
    trace = DiagnosisTrace(case.case_id, store=store)
    access = EvidenceAccess(
        store=store,
        case=lambda: case,
        actor="diagnosis.general",
        allow_text=True,
        budget=budget,
        trace=trace,
        epochs=ContextEpochs(),
        remaining_seconds=lambda: 60.0,
        persist_budget=lambda _tx: None,
    )
    return access, obs.observation_id


def test_epistemic_state_and_explanation_graph_candidate_isolation() -> None:
    state = EpistemicState(case_id="case-p3-graph")
    skill_state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"ospf"}),
        max_total_chars=2500,
    )
    skill_state.load("diagnostic.ospf")
    # Force eviction of diagnostic.ospf by loading another slice under tight budget
    skill_state.load("vendor.frr", "ospf")
    assert len(skill_state.historical_slices()) == 2  # Historical identity preserved!

    turn = DiagnosisTurn(
        hypotheses=(
            Hypothesis(
                ref="h_mtu",
                mechanism="MTU mismatch on CE-ISP link",
                assessment="PROPOSED",
                rationale="Combined span readings",
                span_refs=("span:1", "span:2"),
                knowledge_refs=("diagnostic.ospf",),
                interpretation_refs=("i_comb",),
                fault_targets=("CE",),
            ),
        ),
        candidate_interpretations=(
            CandidateInterpretation(
                ref="i_ce",
                kind="DIRECT_READING",
                claim_text="CE eth0 MTU is 1500",
                target_objects=("CE:eth0",),
                evidence_refs=("ev:ce",),
                span_refs=("span:1",),
                knowledge_refs=("vendor.frr:ospf",),
                hypothesis_refs=("h_mtu",),
                relation_to_hypothesis="INDICATES",
            ),
            CandidateInterpretation(
                ref="i_comb",
                kind="COMBINATION_INFERENCE",
                claim_text="CE MTU 1500 != ISP MTU 1400",
                span_refs=("span:2",),
                depends_on_interpretations=("i_ce",),
                knowledge_refs=("diagnostic.ospf",),
                hypothesis_refs=("h_mtu",),
                relation_to_hypothesis="INDICATES",
                unresolved_preconditions=("Verify whether mtu-ignore is configured",),
            ),
        ),
        critical_unknowns=(),
        action=AbstainAction(reason="Unverified without OSPF Checker."),
    )
    state.record_turn(turn, revision=1)
    summary = state.summary()

    # Two spans from the SAME observation must count as 1 physical observation (anti-collusion)
    spans = [
        {
            "span_id": "span:1",
            "observation_id": "obs:shared",
            "stream": "stdout",
            "start_byte": 0,
            "end_byte": 20,
            "slice_digest": "a" * 64,
        },
        {
            "span_id": "span:2",
            "observation_id": "obs:shared",
            "stream": "stdout",
            "start_byte": 20,
            "end_byte": 40,
            "slice_digest": "b" * 64,
        },
    ]
    graph = build_explanation_graph(
        case_id="case-p3-graph",
        revision=1,
        evidence_version="sha256:test",
        hypotheses=[
            {**h.model_dump(mode="json"), "knowledge_refs": ["diagnostic.ospf"]}
            for h in summary.hypotheses
        ],
        critical_unknowns=[],
        findings=[
            {
                "finding_id": "f_unk",
                "assertion_truth": "UNKNOWN",
                "evidence_refs": [],
                "epoch_match": "MATCH",
                "unavailable_evidence_refs": [],
            }
        ],
        evidence=[{"evidence_id": "ev:ce", "observation_id": "obs:shared"}],
        spans=spans,
        interpretations=state.interpretations(),
        knowledge_slices=[ks.model_dump(mode="json") for ks in skill_state.historical_slices()],
        knowledge_resolver=skill_state.resolve_knowledge_ref,
    )

    assert graph.source_observation_count == 1
    assert any(n.kind == "candidate_interpretation" and n.id == "i_comb" for n in graph.nodes)
    assert any(n.kind == "knowledge_slice" for n in graph.nodes)
    assert any(n.kind == "evidence_span" and n.id == "span:1" for n in graph.nodes)
    assert any(
        e.kind is ExplanationEdgeKind.DERIVED_FROM and e.source == "i_ce"
        and e.target_kind == "evidence" and e.target == "ev:ce"
        for e in graph.edges
    )

    # Candidate interpretations NEVER produce SUPPORTS / WEAKENS / GROUNDED_IN edges
    assert not any(
        e.kind in {
            ExplanationEdgeKind.SUPPORTS,
            ExplanationEdgeKind.WEAKENS,
            ExplanationEdgeKind.GROUNDED_IN,
        }
        for e in graph.edges
    )
    assert any(
        e.kind is ExplanationEdgeKind.INDICATES and e.source == "i_comb" and e.target == "h_mtu"
        for e in graph.edges
    )
    assert any(
        e.kind is ExplanationEdgeKind.DERIVED_FROM and e.source == "i_comb" and e.target == "i_ce"
        for e in graph.edges
    )
    assert any(
        e.kind is ExplanationEdgeKind.INFORMED_BY and e.source == "i_ce"
        for e in graph.edges
    )
