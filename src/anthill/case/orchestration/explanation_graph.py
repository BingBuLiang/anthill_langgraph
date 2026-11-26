r"""L4-P3：E–C–H 投影 / 解释审计 / L5 输入准备（宿主侧、确定性、无 LLM 注入）。

§5.8 把三张图分开：$G_t^O$（义务 DAG）、$G_t^R$（推理踪迹）、$G_t^D$
（E–C–H 逻辑投影）。本模块做的是 $G_t^D$ 的最小化落地 + $G_t^R$ 的接线：

1. **接线 `models.py` 的 `ReasoningState`**（gap 对照分析 §10.2 第 2 项）：
   把既有的 `diagnosis_turn` / `verification_report` / `diagnosis_progress`
   事件流回放成 `ReasoningState`（**零新增事件、不新增 DB**），让这个长期无
   生产引用的模型第一次成为真实消费对象，同时给出 §5.8 的 I 图基线。
2. **E–C–H 投影 `ExplanationGraphSummary`**：从 ledger（Evidence）、已提交
   Finding、受理后的持久假设/未知确定性生成节点与边（SUPPORTS / WEAKENS /
   ALTERNATIVE_TO / GROUNDED_IN / DEPENDS_ON），带 §5.3 的 `basis_refs` 与
   `unresolved_conditions`。
3. **解释审计 + L5 输入准备 `DiagnosisDecisionInput`**：给 L5 组装 $\delta_t$
   的结构化输入（候选解释折影、竞争对、未决关键未知、约束、预算），并做
   DecisionReady C1–C5 中**宿主可检查部分**（C2 引用有效性 / C3 锚点存在性 /
   C4 反证是否点名）的确定性布尔；C1/C5 标记为 `AGENT_JUDGMENT`，宿主不越权。

纪律（与 §6.2 一致）：**Host 只核稿、不判因、不伪造结论**。`decision_category`
是本次收口的实际类别（主循环强制末轮弃权 → 恒为 `ABSTAIN`）；
`conclude_eligible` 只是“按当前状态 L5 是否有资格考虑 CONCLUDE”的保守推断。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from anthill.contracts.explanation import (
    CriticalUnknownDecisionView,
    DecisionReadyCheck,
    DiagnosisDecisionInput,
    ExplanationEdge,
    ExplanationEdgeKind,
    ExplanationGraphSummary,
    ExplanationNode,
    HypothesisDecisionView,
)
from anthill.diagnosis.general_diagnosis.models import (
    Activity,
    Claim,
    ClaimAssessment,
    ClaimDeclaration,
    ClaimType,
    Epistemic,
    ReasoningEvent,
    ReasoningState,
    TraceScope,
)

# --------------------------------------------------------------------------- #
# 词汇桥（gap 对照分析 §10.3）：休眠 models.Epistemic(7值) <-> 在用 assessment(5词)
# 这是有损投影：REFUTED/STALE 没有一一对应（本阶段不把它们当证据结论）。
# --------------------------------------------------------------------------- #
_ASSESSMENT_TO_EPISTEMIC: Mapping[str, Epistemic] = {
    "PROPOSED": Epistemic.PROPOSED,
    "RETAINED": Epistemic.CONDITIONAL,
    "WEAKENED": Epistemic.UNKNOWN,
    "STRENGTHENED": Epistemic.SUPPORTED,
    "SUPPORTED": Epistemic.VERIFIED,
}


def assessment_to_epistemic(assessment: str) -> Epistemic:
    return _ASSESSMENT_TO_EPISTEMIC.get(assessment, Epistemic.UNKNOWN)


# --------------------------------------------------------------------------- #
# 工具：从 trace 事件 dict / 持久摘要 dict 里安全取值（live 与离线回放共用）。
# --------------------------------------------------------------------------- #
def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    return _as_mapping(event.get("payload"))


def _activity_for_kind(kind: str) -> Activity:
    return {
        "diagnosis_turn": Activity.HYPOTHESIZE,
        "verification_report": Activity.VERIFY,
        "diagnosis_progress": Activity.REFLECT,
    }.get(kind, Activity.REFLECT)


def _outcome_for_report(payload: Mapping[str, Any]) -> str:
    answer = payload.get("answer") or payload.get("status")
    if answer == "GOAL_ANSWERED":
        return "SUCCESS"
    if answer in ("BLOCKED", "UNSUPPORTED", "UNKNOWN"):
        return "BLOCKED"
    return "NO_PROGRESS"


def _event_summary(kind: str, payload: Mapping[str, Any]) -> str:
    if kind == "diagnosis_turn":
        return f"approved diagnosis turn revision {payload.get('diagnosis_revision', '?')}"
    if kind == "verification_report":
        return f"verification report {payload.get('goal_id', '?')} {payload.get('answer', '?')}"
    if kind == "diagnosis_progress":
        return f"diagnosis progress: {payload.get('outcome', '?')}"
    return kind


_REPLAY_EVENT_KINDS = frozenset(
    {"diagnosis_turn", "verification_report", "diagnosis_progress"}
)


def _claim_declaration(item: Mapping[str, Any]) -> ClaimDeclaration:
    return ClaimDeclaration(
        claim_id=str(item.get("ref") or ""),
        claim_type=ClaimType.HYPOTHESIS,
        proposition=str(item.get("mechanism") or ""),
    )


def _claim_assessment(item: Mapping[str, Any]) -> ClaimAssessment:
    return ClaimAssessment(
        claim_id=str(item.get("ref") or ""),
        status=assessment_to_epistemic(str(item.get("assessment") or "PROPOSED")),
    )


# --------------------------------------------------------------------------- #
# G_t^R 接线：把事件流回放进 models.ReasoningState（零新增事件、无新 DB）。
# --------------------------------------------------------------------------- #
def build_reasoning_state(
    *,
    case_id: str,
    config_epoch: str,
    trace_events: Iterable[Mapping[str, Any]],
    hypotheses: Iterable[Mapping[str, Any]],
) -> ReasoningState:
    """把既有 trace 事件流回放成 `ReasoningState`（§5.8 $G_t^R$ 投影基线）。

    `agent_instance_id` 用宿主身份 `host:general-diagnosis`：这些事件本来就由
    宿主审核/受理并落盘，不冒充某个 Agent 内部实例。`Hypothesis` 从持久
    认识状态（`EpistemicState.summary()`）投影为 `Claim` 节点。
    """
    scope = TraceScope(
        case_id=case_id,
        task_id=f"task:{case_id}",
        agent_instance_id="host:general-diagnosis",
        trace_id=f"trace:{case_id}",
        config_epoch=config_epoch,
    )
    state = ReasoningState(scope=scope)
    for seq, event in enumerate(trace_events):
        kind = event.get("kind")
        if kind not in _REPLAY_EVENT_KINDS:
            continue
        payload = _payload(event)
        state.events.append(
            ReasoningEvent(
                event_id=f"evt:{seq}",
                scope=scope,
                span_id=f"span:{seq}",
                parent_span_id=None,
                sequence=seq,
                timestamp=str(event.get("recorded_at") or ""),
                activity=_activity_for_kind(kind),
                operation=None,
                outcome=(
                    _outcome_for_report(payload)
                    if kind == "verification_report"
                    else "SUCCESS"
                ),
                decision_summary=_event_summary(kind, payload),
                declarations=tuple(
                    _claim_declaration(item)
                    for item in payload.get("hypotheses", ())
                    if isinstance(item, Mapping)
                ),
                assessments=tuple(
                    _claim_assessment(item)
                    for item in payload.get("hypotheses", ())
                    if isinstance(item, Mapping)
                ),
                evidence=tuple(
                    item for item in payload.get("evidence_refs", ()) if isinstance(item, str)
                ),
                origin="runtime",
            )
        )
    for item in hypotheses:
        item = _as_mapping(item)
        ref = str(item.get("ref") or "")
        if not ref:
            continue
        state.claims[ref] = Claim(
            claim_id=ref,
            case_id=case_id,
            task_id=f"task:{case_id}",
            claim_type=ClaimType.HYPOTHESIS,
            proposition=str(item.get("rationale") or item.get("mechanism") or ""),
            status=assessment_to_epistemic(str(item.get("assessment") or "PROPOSED")),
            source_event_id=f"trace:{case_id}@rev{item.get('last_revision', '?')}",
            evidence_refs=(),
            assumption_refs=tuple(item.get("unresolved_preconditions", ()) or ()),
            config_epoch=config_epoch,
            state_epoch=0,
            created_at="",
            updated_at="",
            structured_predicate=(
                f"hypothesis.assessment={item.get('assessment', 'PROPOSED')}"
            ),
        )
    return state


def reasoning_state_projection(state: ReasoningState) -> dict[str, Any]:
    """把 `ReasoningState` 序列化成 trace 载荷（不依赖 models 的 dataclass repr）。"""
    return {
        "replay_source": "host:general-diagnosis",
        "scope": {
            "case_id": state.scope.case_id,
            "task_id": state.scope.task_id,
            "agent_instance_id": state.scope.agent_instance_id,
            "trace_id": state.scope.trace_id,
            "config_epoch": state.scope.config_epoch,
        },
        "event_count": len(state.events),
        "claim_count": len(state.claims),
        "claim_statuses": {
            claim_id: claim.status.value for claim_id, claim in state.claims.items()
        },
        "last_event": (state.events[-1].decision_summary if state.events else None),
    }


# --------------------------------------------------------------------------- #
# G_t^D：E–C–H 投影（节点 + 边）。
# --------------------------------------------------------------------------- #
def build_explanation_graph(
    *,
    case_id: str,
    revision: int,
    evidence_version: str,
    hypotheses: Iterable[Mapping[str, Any]],
    critical_unknowns: Iterable[Mapping[str, Any]],
    findings: Iterable[Mapping[str, Any]],
    evidence: Iterable[Mapping[str, Any]],
) -> ExplanationGraphSummary:
    """从既有权威来源生成 E–C–H 投影（不新开真值数据库）。"""
    nodes: list[ExplanationNode] = []
    edges: list[ExplanationEdge] = []
    evidence_ids: set[str] = set()
    observation_ids: set[str] = set()

    for record in evidence:
        record = _as_mapping(record)
        eid = str(record.get("evidence_id") or "")
        if not eid:
            continue
        evidence_ids.add(eid)
        observation_ids.add(str(record.get("observation_id") or ""))
        nodes.append(
            ExplanationNode(
                kind="evidence",
                id=eid,
                label=str(record.get("subject_key") or ""),
                status=None,
            )
        )

    finding_ids: set[str] = set()
    for finding in findings:
        finding = _as_mapping(finding)
        fid = str(finding.get("finding_id") or "")
        if not fid:
            continue
        finding_ids.add(fid)
        nodes.append(
            ExplanationNode(
                kind="finding",
                id=fid,
                label=fid,
                status=str(
                    finding.get("assertion_truth") or finding.get("predicate_truth") or ""
                ),
                payload={"evidence_refs": list(finding.get("evidence_refs") or ())},
            )
        )
        for ref in finding.get("evidence_refs") or ():
            if ref in evidence_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.GROUNDED_IN,
                        source_kind="finding",
                        source=fid,
                        target_kind="evidence",
                        target=ref,
                        authority="runtime",
                        basis_refs=(ref,),
                    )
                )

    all_hypothesis_refs = {
        str(item.get("ref"))
        for item in hypotheses
        if isinstance(item, Mapping) and item.get("ref")
    }
    for hypothesis in hypotheses:
        hypothesis = _as_mapping(hypothesis)
        ref = str(hypothesis.get("ref") or "")
        if not ref:
            continue
        nodes.append(
            ExplanationNode(
                kind="hypothesis",
                id=ref,
                label=ref,
                status=str(hypothesis.get("assessment") or ""),
                payload={
                    "explanation_status": hypothesis.get("explanation_status"),
                    "most_specific_localization": hypothesis.get("most_specific_localization"),
                },
            )
        )
        for supported in hypothesis.get("supported_findings") or ():
            if supported in finding_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.SUPPORTS,
                        source_kind="hypothesis",
                        source=ref,
                        target_kind="finding",
                        target=supported,
                        authority="agent",
                        basis_refs=(supported,),
                    )
                )
        for conflicted in hypothesis.get("conflicting_findings") or ():
            if conflicted in finding_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.WEAKENS,
                        source_kind="finding",
                        source=conflicted,
                        target_kind="hypothesis",
                        target=ref,
                        authority="agent",
                        basis_refs=(conflicted,),
                        unresolved_conditions=tuple(
                            hypothesis.get("unresolved_preconditions") or ()
                        ),
                    )
                )
        for other in hypothesis.get("alternative_to") or ():
            if other != ref and other in all_hypothesis_refs:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.ALTERNATIVE_TO,
                        source_kind="hypothesis",
                        source=ref,
                        target_kind="hypothesis",
                        target=other,
                        authority="agent",
                    )
                )

    for unknown in critical_unknowns:
        unknown = _as_mapping(unknown)
        ref = str(unknown.get("ref") or "")
        if not ref:
            continue
        nodes.append(
            ExplanationNode(
                kind="critical_unknown",
                id=ref,
                label=str(unknown.get("question") or "")[:120],
                status=str(unknown.get("status") or "OPEN"),
            )
        )
        for h in unknown.get("hypothesis_refs") or ():
            if h in all_hypothesis_refs:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.DEPENDS_ON,
                        source_kind="hypothesis",
                        source=h,
                        target_kind="critical_unknown",
                        target=ref,
                        authority="agent",
                    )
                )

    return ExplanationGraphSummary(
        case_id=case_id,
        revision=revision,
        evidence_version=evidence_version,
        nodes=tuple(nodes),
        edges=tuple(edges),
        source_observation_count=len(observation_ids - {""}),
        note=(
            "E–C–H logical projection over the approved turn set; ground-truth is not "
            "invented and cross-source observations are not treated as independent."
        ),
    )


# --------------------------------------------------------------------------- #
# L5 输入准备 + DecisionReady 宿主可检查部分。
# --------------------------------------------------------------------------- #
def _candidate_rank(assessment: str, explanation_status: str | None) -> int:
    """确定性给候选解释排序：SUPPORTED+ADEQUATE > SUPPORTED > STRENGTHENED。"""
    base = {"SUPPORTED": 3, "STRENGTHENED": 2, "RETAINED": 1}.get(assessment, 0)
    return base + (1 if explanation_status == "ADEQUATE" else 0)


def build_decision_input(
    *,
    case_id: str,
    scope_revision: int,
    evidence_version: str,
    hypotheses: Iterable[Mapping[str, Any]],
    critical_unknowns: Iterable[Mapping[str, Any]],
    available_findings: Mapping[str, str],
    budget_used: Mapping[str, int],
    budget_limits: Mapping[str, int],
    constraints: Iterable[str],
    case_revision: int | None = None,
    decision_category: Literal["CONTINUE", "CONCLUDE", "ABSTAIN"] = "ABSTAIN",
    selected_refs: frozenset[str] = frozenset(),
    grounded_anchor_refs: frozenset[str] = frozenset(),
    handled_conflicts: frozenset[str] = frozenset(),
    nonblocking_unknown_refs: frozenset[str] = frozenset(),
) -> DiagnosisDecisionInput:
    views = tuple(
        HypothesisDecisionView(
            ref=str(h.get("ref") or ""),
            assessment=str(h.get("assessment") or "PROPOSED"),
            explanation_status=h.get("explanation_status"),
            most_specific_localization=h.get("most_specific_localization"),
            supported_findings=tuple(h.get("supported_findings") or ()),
            conflicting_findings=tuple(h.get("conflicting_findings") or ()),
            unresolved_preconditions=tuple(h.get("unresolved_preconditions") or ()),
            necessary_unknown_refs=tuple(h.get("necessary_unknown_refs") or ()),
            alternative_to=tuple(h.get("alternative_to") or ()),
        )
        for h in hypotheses
        if isinstance(h, Mapping) and h.get("ref")
    )

    unresolved = tuple(
        CriticalUnknownDecisionView(
            ref=str(u.get("ref") or ""),
            question=str(u.get("question") or ""),
            status=u.get("status") or "OPEN",
            hypothesis_refs=tuple(u.get("hypothesis_refs") or ()),
            resolution_count=len(u.get("resolutions") or ()),
        )
        for u in critical_unknowns
        if isinstance(u, Mapping) and (u.get("status") or "OPEN") in {"OPEN", "BLOCKED", "STALE"}
    )

    alternatives: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    refs = frozenset(view.ref for view in views)
    for view in views:
        for other in view.alternative_to:
            if other in refs and other != view.ref:
                pair = tuple(sorted((view.ref, other)))
                if pair not in seen:
                    seen.add(pair)
                    alternatives.append((pair[0], pair[1]))  # type: ignore[arg-type]

    ordered = sorted(
        views, key=lambda v: _candidate_rank(v.assessment, v.explanation_status), reverse=True
    )
    candidates = (
        tuple(view for view in views if view.ref in selected_refs)
        if selected_refs else tuple(ordered[:1])
    )

    checks: list[DecisionReadyCheck] = []
    # C1 · Causal Adequacy —— Agent 判断，宿主不越权。
    checks.append(
        DecisionReadyCheck(
            code="C1",
            name="Causal Adequacy",
            authority="AGENT_JUDGMENT",
            passed=None,
            detail=(
                "Mechanism plausibility is an L4/L5 structured agent judgment; "
                "not Host-decidable."
            ),
        )
    )
    # C2 · Evidence Grounding —— 宿主可检查引用有效性（只核“当前可用/层级匹配”）。
    # 反证极性（FALSE 断言 = 观测到的缺失）是**正当的排除式支撑**：CE 本就不存在
    # 覆盖路由 → 这条 FALSE 是 import-policy 假设的正向支撑，反证意义由 C4 / Agent
    # 判断。宿主只校验 supported_findings 都在“当前适用且未失效”集合里。
    c2_passed: bool | None = None
    c2_detail = "no eligible candidate"
    if candidates:
        bad = sorted({
            ref for candidate in candidates for ref in candidate.supported_findings
            if available_findings.get(ref) not in {"TRUE", "FALSE"}
        })
        c2_passed = all(candidate.supported_findings for candidate in candidates) and not bad
        c2_detail = (
            "selected support has current terminal Findings"
            if c2_passed else f"missing or non-terminal supported Findings: {bad}"
        )
    checks.append(
        DecisionReadyCheck(
            code="C2", name="Evidence Grounding", authority="HOST_CHECKABLE",
            passed=c2_passed, detail=c2_detail,
        )
    )
    # C3 · Root-Cause Localization —— 宿主只校验锚点存在性。
    c3_passed: bool | None = None
    if candidates:
        c3_passed = all(
            candidate.ref in grounded_anchor_refs if selected_refs
            else bool(candidate.most_specific_localization)
            for candidate in candidates
        )
    checks.append(
        DecisionReadyCheck(
            code="C3", name="Root-Cause Localization", authority="MIXED",
            passed=c3_passed,
            detail=(
                "Host checks that a most_specific_localization is declared; granularity "
                "judgment stays with the agent."
            ),
        )
    )
    # C4 · Contradiction Handling —— 宿主检查声明反证是否被点名。
    c4_passed: bool | None = None
    if candidates:
        c4_passed = all(
            candidate.explanation_status != "CONTRADICTED"
            and set(candidate.conflicting_findings) <= handled_conflicts
            for candidate in candidates
        )
    checks.append(
        DecisionReadyCheck(
            code="C4", name="Contradiction Handling", authority="MIXED",
            passed=c4_passed,
            detail=(
                "Host counts DECLARED conflicting findings; whether counter-evidence is "
                "decisive is an agent judgment."
            ),
        )
    )
    # C5 · Decision-Relevant Alternatives —— Agent 判断（记录竞争对）。
    checks.append(
        DecisionReadyCheck(
            code="C5", name="Decision-Relevant Alternatives", authority="AGENT_JUDGMENT",
            passed=None,
            detail=f"recorded alternative pairs: {sorted(seen)}",
        )
    )

    host_ready = (
        bool(candidates)
        and c2_passed is True
        and c3_passed is True
        and c4_passed is True
        and all(not candidate.unresolved_preconditions for candidate in candidates)
        and all(item.ref in nonblocking_unknown_refs for item in unresolved)
    )
    return DiagnosisDecisionInput(
        case_id=case_id,
        scope_revision=scope_revision,
        case_revision=case_revision,
        decision_category=decision_category,
        conclude_eligible=host_ready,
        hypotheses=views,
        alternatives=tuple(alternatives),
        unresolved_critical_unknowns=unresolved,
        checks=tuple(checks),
        budget_used=dict(budget_used),
        budget_limits=dict(budget_limits),
        constraints=tuple(constraints),
        evidence_version=evidence_version,
        note=(
            "conclude_eligible is a Host precheck; C1/C5 require grounded Agent judgments."
        ),
    )
