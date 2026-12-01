r"""L4-P3 验收：E–C–H 投影 / 解释审计 / L5 输入准备（宿主侧、确定性、无 LLM）。

**背景**：gap 对照分析 §10 的三条建议里，`models.ReasoningState` 长期零生产引用，
`explanation_status` 没有“落地容器”，L5 的 `Decide(...)` 输入没有结构化来源。
本文件钉死 P3 的四个确定性闭环：

1. **`models.ReasoningState` 接线**（§10.2 第 2 项）：把 `diagnosis_turn` /
   `verification_report` / `diagnosis_progress` 事件流回放成 `ReasoningState`
   （零新增事件、无新 DB），词汇桥 `assessment_to_epistemic` 把在用 5 词档位
   有损投影进休眠 7 值 `Epistemic`；
2. **E–C–H 投影 `ExplanationGraphSummary`**（§5.8 $G_t^D$）：Evidence / Finding /
   Hypothesis / CriticalUnknown 节点与 SUPPORTS / WEAKENS / ALTERNATIVE_TO /
   GROUNDED_IN / DEPENDS_ON 边；GROUNDED_IN 权威在 Runtime，其余在 Agent；
   同源观测如实聚合（INV-10），Missing ref 只跳过不伪造。
3. **L5 输入准备 `DiagnosisDecisionInput`**（§6.5）：候选解释折影、竞争对去重、
   未决关键未知、预算/约束；DecisionReady C1–C5 中宿主可检查部分填确定性布尔
   （C2 引用有效 / C3 锚点存在 / C4 反证点名），C1/C5 标 `AGENT_JUDGMENT` 不越权；
   `decision_category` 恒为 `ABSTAIN`（主循环强制末轮弃权），`conclude_eligible`
   是“宿主硬前置是否满足”的保守推断，二者分离。
4. **空/缺引用安全**：无数假设、缺 finding/evidence、重复 alternative 对都安全。

**负向约束**：所有 fixture 用中性占位值（`rtr-1` / `POL-1` / `198.51.100.0/24`），
不硬编码真实设备/策略/IP。
"""

from anthill.case.orchestration.explanation_graph import (
    assessment_to_epistemic,
    build_decision_input,
    build_explanation_graph,
    build_reasoning_state,
    reasoning_state_projection,
)
from anthill.contracts.explanation import DiagnosisDecisionInput, ExplanationGraphSummary
from anthill.diagnosis.general_diagnosis.models import Epistemic

_RTR = "rtr-1"
_POL = "POL-1"
_PREFIX = "198.51.100.0/24"
_CASE = "case:p3"


# --------------------------------------------------------------------------- #
# 1. 词汇桥：在用 5 词档位 -> 休眠 7 值 Epistemic（有损、确定性）
# --------------------------------------------------------------------------- #
def test_assessment_vocabulary_bridge_is_lossy_and_deterministic() -> None:
    assert (
        assessment_to_epistemic("PROPOSED"),
        assessment_to_epistemic("RETAINED"),
        assessment_to_epistemic("WEAKENED"),
        assessment_to_epistemic("STRENGTHENED"),
        assessment_to_epistemic("SUPPORTED"),
    ) == (
        Epistemic.PROPOSED,
        Epistemic.CONDITIONAL,
        Epistemic.UNKNOWN,
        Epistemic.SUPPORTED,
        Epistemic.VERIFIED,
    )
    # 未知档位回落到 UNKNOWN，不抛错。
    assert assessment_to_epistemic("NOT-A-STATUS") is Epistemic.UNKNOWN


_H1 = {
    "ref": "H1",
    "evidence_refs": ("ev:1",),
    "assessment": "SUPPORTED",
    "rationale": f"{_POL} drops {_PREFIX} at seq5",
    "explanation_status": "ADEQUATE",
    "supports": ({"meaning": "Declared basis", "basis_ids": ("finding:f1",)},),
    "conflicts": ({"meaning": "Declared basis", "basis_ids": ()},),
    "unresolved_preconditions": (),
    "most_specific_localization": f"{_RTR}/config/{_POL}/seq5",
    "alternative_to": ("H2",),
    "last_revision": 3,
}
_H2 = {
    "ref": "H2",
    "assessment": "WEAKENED",
    "rationale": "export drop at origin",
    "explanation_status": "INCOMPLETE",
    "supports": ({"meaning": "Declared basis", "basis_ids": ()},),
    "conflicts": ({"meaning": "Declared basis", "basis_ids": ("finding:f3",)},),
    "unresolved_preconditions": ("needs-peer-state",),
    "most_specific_localization": None,
    "alternative_to": ("H1",),
    "last_revision": 3,
}
_CU_OPEN = {
    "ref": "CU1",
    "question": f"does {_POL} filter {_PREFIX}?",
    "status": "OPEN",
    "hypothesis_refs": ("H1",),
    "resolutions": (),
}
_FINDINGS = [
    {"finding_id": "finding:f1", "assertion_truth": "TRUE", "evidence_refs": ["ev:a"]},
    {"finding_id": "finding:f2", "assertion_truth": "FALSE", "evidence_refs": ["ev:b"]},
    {"finding_id": "finding:f3", "assertion_truth": "TRUE", "evidence_refs": ["ev:a"]},
]
_EVIDENCE = [
    {"evidence_id": "ev:a", "observation_id": "obs:1", "subject_key": f"{_RTR} / bgp-route"},
    {"evidence_id": "ev:b", "observation_id": "obs:1", "subject_key": f"{_RTR} / config"},
]
_TRACE = [
    {
        "kind": "diagnosis_turn",
        "recorded_at": "2026-11-26T00:00:01",
        "payload": {
            "diagnosis_revision": 0,
            "hypotheses": [
                {"ref": "H1", "mechanism": "m1", "assessment": "PROPOSED"},
                {"ref": "H2", "mechanism": "m2", "assessment": "PROPOSED"},
            ],
        },
    },
    {
        "kind": "verification_report",
        "recorded_at": "2026-11-26T00:00:02",
        "payload": {"goal_id": "goal:1", "answer": "GOAL_ANSWERED", "evidence_refs": ["ev:a"]},
    },
    {
        "kind": "diagnosis_progress",
        "recorded_at": "2026-11-26T00:00:03",
        "payload": {"outcome": "NEW_FINDING_RESULT"},
    },
]


# --------------------------------------------------------------------------- #
# 2. models.ReasoningState 接线（G_t^R 回放）
# --------------------------------------------------------------------------- #
def test_reasoning_state_replays_event_stream() -> None:
    state = build_reasoning_state(
        case_id=_CASE,
        config_epoch="config:1",
        trace_events=_TRACE,
        hypotheses=(_H1, _H2),
    )
    assert len(state.events) == 3
    activities = [event.activity.value for event in state.events]
    assert activities == ["HYPOTHESIZE", "VERIFY", "REFLECT"]
    assert state.events[1].outcome == "SUCCESS"  # GOAL_ANSWERED -> SUCCESS
    assert state.events[2].decision_summary.startswith("diagnosis progress")
    projection = reasoning_state_projection(state)
    assert projection["event_count"] == 3
    assert projection["claim_count"] == 2
    assert projection["scope"]["agent_instance_id"] == "host:general-diagnosis"
    assert projection["claim_statuses"] == {"H1": "VERIFIED", "H2": "UNKNOWN"}


def test_reasoning_state_ignores_non_replay_kinds_and_rejected_turns() -> None:
    events = [
        {"kind": "diagnosis_turn_rejected", "recorded_at": "t", "payload": {}},
        {"kind": "llm_started", "recorded_at": "t", "payload": {}},
        {"kind": "diagnosis_turn", "recorded_at": "t",
         "payload": {"diagnosis_revision": 1, "hypotheses": []}},
    ]
    state = build_reasoning_state(
        case_id=_CASE, config_epoch="c", trace_events=events, hypotheses=()
    )
    assert len(state.events) == 1


def test_reasoning_state_claims_projection_carries_explanation_basis() -> None:
    state = build_reasoning_state(
        case_id=_CASE, config_epoch="config:1", trace_events=_TRACE, hypotheses=(_H1,)
    )
    (claim,) = state.claims.values()
    assert claim.claim_type.value == "HYPOTHESIS"
    assert claim.assumption_refs == ()
    assert claim.structured_predicate == "hypothesis.assessment=SUPPORTED"


# --------------------------------------------------------------------------- #
# 3. E–C–H 投影（G_t^D）
# --------------------------------------------------------------------------- #
def test_graph_does_not_mark_finding_with_missing_evidence_as_support() -> None:
    graph = build_explanation_graph(
        case_id=_CASE, revision=1, evidence_version="v1", hypotheses=(_H1,),
        critical_unknowns=(), findings=_FINDINGS, evidence=(),
    )
    node = next(item for item in graph.nodes if item.id == "finding:f1")
    assert node.payload["terminal"] is False
    assert not any(edge.kind.value == "SUPPORTS" for edge in graph.edges)


def test_partially_missing_evidence_does_not_support_or_weaken() -> None:
    finding = {
        "finding_id": "finding:partial", "assertion_truth": "TRUE",
        "evidence_refs": ["ev:a", "ev:missing"],
    }
    hypothesis = {
        "ref": "H-partial", "supports": ({"meaning": "Declared basis", "basis_ids": ("finding:partial",)},),
        "conflicts": ({"meaning": "Declared basis", "basis_ids": ("finding:partial",)},),
    }
    graph = build_explanation_graph(
        case_id=_CASE, revision=1, evidence_version="v1", hypotheses=(hypothesis,),
        critical_unknowns=(), findings=(finding,), evidence=_EVIDENCE,
    )
    node = next(item for item in graph.nodes if item.id == "finding:partial")
    assert node.payload["terminal"] is False
    assert not any(edge.kind.value in {"SUPPORTS", "WEAKENS"} for edge in graph.edges)
    assert any(edge.kind.value == "GROUNDED_IN" and edge.target == "ev:a"
               and edge.applicability == "HISTORICAL" for edge in graph.edges)


def test_explanation_graph_builds_nodes_and_edges_with_authority() -> None:
    graph = build_explanation_graph(
        case_id=_CASE,
        revision=3,
        evidence_version="config:1@state:1",
        hypotheses=(_H1, _H2),
        critical_unknowns=(_CU_OPEN,),
        findings=_FINDINGS,
        evidence=_EVIDENCE,
    )
    kinds = {(edge.kind.value, edge.source_kind, edge.target_kind) for edge in graph.edges}
    assert ("GROUNDED_IN", "finding", "evidence") in kinds
    assert ("SUPPORTS", "finding", "hypothesis") in kinds
    assert ("WEAKENS", "finding", "hypothesis") in kinds
    assert ("ALTERNATIVE_TO", "hypothesis", "hypothesis") in kinds
    assert ("DEPENDS_ON", "hypothesis", "critical_unknown") in kinds
    # 权威分离：GROUNDED_IN 权威在 Runtime，其余在 Agent。
    by_kind = {edge.kind.value: edge for edge in graph.edges}
    assert by_kind["GROUNDED_IN"].authority == "runtime"
    assert by_kind["SUPPORTS"].authority == "agent"
    assert by_kind["WEAKENS"].basis_refs == ("finding:f3",)
    assert by_kind["WEAKENS"].unresolved_conditions == ("needs-peer-state",)
    # 同源观测计数（INV-10）：ev:a / ev:b 同 obs:1。
    assert graph.source_observation_count == 1
    node_ids = {node.id for node in graph.nodes}
    assert {"ev:a", "ev:b", "finding:f1", "finding:f2", "finding:f3", "H1", "H2", "CU1"} <= node_ids


def test_explanation_graph_skips_missing_refs_without_faking() -> None:
    graph = build_explanation_graph(
        case_id=_CASE,
        revision=1,
        evidence_version="c",
        hypotheses=(_H1,),
        critical_unknowns=(),
        findings=[
            {
                "finding_id": "finding:f1",
                "assertion_truth": "TRUE",
                "evidence_refs": ["ev:gone"],
            }
        ],
        evidence=[],
    )
    # finding 引用的证据不在图里 -> 不产生 GROUNDED_IN，也不伪造节点。
    assert all(edge.kind.value != "GROUNDED_IN" for edge in graph.edges)
    assert all(node.id != "ev:gone" for node in graph.nodes)
    assert graph.source_observation_count == 0


def test_explanation_graph_roundtrips_as_strict_model() -> None:
    graph = build_explanation_graph(
        case_id=_CASE, revision=3, evidence_version="c",
        hypotheses=(_H1, _H2), critical_unknowns=(_CU_OPEN,),
        findings=_FINDINGS, evidence=_EVIDENCE,
    )
    assert ExplanationGraphSummary.model_validate_json(graph.model_dump_json()) == graph


# --------------------------------------------------------------------------- #
# 4. L5 输入准备（δ_t 骨架 + DecisionReady 宿主可检查部分）
# --------------------------------------------------------------------------- #
def _decision(**overrides):
    kwargs = dict(
        case_id=_CASE,
        scope_revision=3,
        evidence_version="config:1@state:1",
        hypotheses=(_H1, _H2),
        critical_unknowns=(_CU_OPEN,),
        budget_used={"NETWORK_READ": 4},
        budget_limits={"NETWORK_READ": 10},
        available_evidence=frozenset({"ev:1"}),
        constraints=("READ_BGP_ROUTE", "EXCLUDE:origin"),
    )
    kwargs.update(overrides)
    return build_decision_input(**kwargs)


def test_decision_input_abstain_with_eligible_structural_preconditions() -> None:
    decision = _decision(critical_unknowns=())
    assert decision.decision_category == "ABSTAIN"
    # H1 是 SUPPORTED+ADEQUATE 且带定位；H2 是 WEAKENED。候选排序稳定选 H1。
    assert decision.hypotheses[0].ref == "H1"
    assert decision.conclude_eligible is True
    checks = {check.code: check for check in decision.checks}
    assert checks["C2"].passed is True
    assert checks["C3"].passed is True
    assert checks["C4"].passed is True
    assert checks["C1"].authority == "AGENT_JUDGMENT" and checks["C1"].passed is None
    assert checks["C5"].authority == "AGENT_JUDGMENT" and checks["C5"].passed is None
    assert decision.alternatives == (("H1", "H2"),)  # 去重后一对


def test_decision_input_open_critical_unknown_blocks_conclude_eligibility() -> None:
    decision = _decision()
    assert [u.ref for u in decision.unresolved_critical_unknowns] == ["CU1"]
    assert decision.conclude_eligible is False


def test_decision_input_c2_detects_unavailable_evidence() -> None:
    # finding:f1 不在“当前适用”集合里（不是断言为 UNKNOWN，而是缺失/失效）→ C2 不通过。
    # 反证极性不拦 C2：FALSE 断言的缺失是排除式支撑，归 Agent/C4 判断。
    decision = _decision(
        hypotheses=(
            {**_H1, "evidence_refs": ("ev:1", "ev:stale")},
            _H2,
        ),
        critical_unknowns=(),
    )
    assert decision.conclude_eligible is False
    (c2,) = [c for c in decision.checks if c.code == "C2"]
    assert c2.passed is False
    assert "ev:stale" in c2.detail
    # FALSE 断言如果仍在集合内，不是 C2 的“缺证”——换回去应通过。
    decision_ok = _decision(
        hypotheses=(_H1,),
        critical_unknowns=(),
    )
    (c2_ok,) = [c for c in decision_ok.checks if c.code == "C2"]
    assert c2_ok.passed is True


def test_decision_input_safe_with_no_hypotheses() -> None:
    decision = _decision(hypotheses=(), critical_unknowns=())
    assert decision.hypotheses == ()
    assert decision.conclude_eligible is False
    assert all(c.passed is not True for c in decision.checks)
    assert DiagnosisDecisionInput.model_validate_json(decision.model_dump_json()) == decision


def test_graph_preserves_polarity_status_and_alternatives() -> None:
    from anthill.case.diagnosis_visualization import explanation_direction
    from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
    from anthill.contracts.enums import ObjectType, PredicateName

    claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(object_type=ObjectType.BGP_PEER,
                          identity={"device": "r1", "peer": "192.0.2.1", "vrf": "default"}),
        scope=ClaimScope(device="r1"),
    )
    hypothesis = {**_H1, "assessment": "RETAINED", "evidence_assessment": "REFUTED",
                  "conflicts": ({"meaning": "counter", "basis_ids": ("finding:f1",)},)}
    graph = build_explanation_graph(
        case_id=_CASE, revision=1, evidence_version="v1", hypotheses=(hypothesis, _H2),
        critical_unknowns=(), findings=[{**_FINDINGS[0], "claim_id": "claim:1"}],
        evidence=_EVIDENCE, finding_claims={"finding:f1": claim},
    )
    node = next(n for n in graph.nodes if n.kind == "hypothesis" and n.id == "H1")
    assert node.status == "REFUTED"
    assert node.payload["assessment"] == "RETAINED"
    edges = {(e.kind.value, e.source, e.target) for e in graph.edges}
    assert ("INDICATES", "H1", "claim:1") in edges
    assert ("COUNTERINDICATES", "H1", "claim:1") in edges
    assert ("ALTERNATIVE_TO", "H1", "H2") in edges
    support = next(e for e in graph.edges if e.kind.value == "SUPPORTS")
    assert explanation_direction(support) == ("finding:finding:f1", "hypothesis:H1")
    counter = next(e for e in graph.edges if e.kind.value == "COUNTERINDICATES")
    assert explanation_direction(counter) == ("atomic_claim:claim:1", "hypothesis:H1")
    assert not any(e.kind.value == "CAUSES" for e in graph.edges)
    assert ExplanationGraphSummary.model_validate_json(graph.model_dump_json()) == graph


def test_assessment_relations_respect_visible_sources_and_direction() -> None:
    from datetime import datetime, timezone
    from anthill.contracts.goals import AssessmentBasisRelation, AssessmentPremise, AssessmentRecord

    relations = tuple(AssessmentBasisRelation(source_ref=source, relation=kind, explanation=kind)
                      for source, kind in (("ev:1", "SUPPORTS"), ("ev:2", "WEAKENS"),
                                           ("ev:3", "REFUTES"), ("ev:4", "NECESSARY_CONDITION"),
                                           ("hidden", "REFUTES")))
    proposal = AssessmentPremise(statement="assessed", assessment="SUPPORTED", explanation="basis",
                                 evidence_refs=("ev:1", "ev:2", "ev:3", "ev:4", "hidden"),
                                 basis_relations=relations)
    record = AssessmentRecord(assessment_id="a:1", case_id=_CASE, goal_id="g:1",
                              assignment_ref="assign:1", producer_ref="agent:1",
                              case_revision=1, scope_revision=1, proposal=proposal,
                              admitted_at=datetime.now(timezone.utc), grounding_span_refs=())
    graph = build_explanation_graph(case_id=_CASE, revision=1, evidence_version="v1", hypotheses=(), critical_unknowns=(),
                                    findings=(), evidence=[{"evidence_id": f"ev:{i}"} for i in range(1, 5)],
                                    assessment_records=(record,), open_assessments=({
                                        "assessment": {"goal_id": "g:1", "statement": "goal",
                                                       "status": "SUPPORTED", "applicable_assessment_refs": ["a:1"]},
                                        "hypothesis_refs": [], "binding_current": True,
                                    },))
    edges = {(e.kind.value, e.source, e.target) for e in graph.edges}
    assert {("SUPPORTS", "ev:1", "a:1"), ("WEAKENS", "ev:2", "a:1"),
            ("REFUTES", "ev:3", "a:1"), ("REQUIRES", "a:1", "ev:4"),
            ("GROUNDED_IN", "a:1", "ev:1"), ("ASSESSED_AS", "g:1", "a:1")} <= edges
    assert not any("hidden" in (edge.source, edge.target) for edge in graph.edges)
    node = next(node for node in graph.nodes if node.id == "a:1")
    assert "hidden" not in str(node.payload)
