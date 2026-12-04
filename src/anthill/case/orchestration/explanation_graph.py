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
from typing import Any, Literal, cast

from anthill.case.orchestration.epistemic_state import (
    CandidateInterpretationSnapshot,
    interpretation_json,
)
from anthill.contracts.case import ReportedSymptom
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.explanation import (
    CriticalUnknownDecisionView,
    DecisionReadyCheck,
    DiagnosisDecisionInput,
    ExplanationEdge,
    ExplanationEdgeKind,
    ExplanationEntityKind,
    ExplanationGraphSummary,
    ExplanationNode,
    HypothesisDecisionView,
)
from anthill.contracts.goals import (
    AssessmentRecord,
    CausalLinkProposal,
    VerificationCognitionRecord,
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
# 「可采纳的确定性 Finding」判据——**唯一定义处**（SDO-P0.3 / 审计 R-02）。
#
_DECISIVE_TRUTHS = frozenset({"TRUE", "FALSE"})


def finding_is_decisive(
    *,
    assertion_truth: object,
    epoch_match: object,
    unavailable_evidence_refs: Iterable[object] = (),
    evidence_refs: Iterable[object] = (),
) -> bool:
    """判定一条 Finding 是否"当前适用且终结"（图谱支撑边与结案准入共用）。"""
    return (
        assertion_truth in _DECISIVE_TRUTHS
        and epoch_match == "MATCH"
        and not tuple(unavailable_evidence_refs)
        and bool(tuple(evidence_refs))
    )


def decisive_finding_ids(rows: Iterable[Any]) -> frozenset[str]:
    """Return IDs of current Checker determinations with usable evidence."""
    return frozenset(
        row.finding.finding_id
        for row in rows
        if finding_is_decisive(
            assertion_truth=row.finding.assertion_truth,
            epoch_match=row.epoch_match,
            unavailable_evidence_refs=row.unavailable_evidence_refs,
            evidence_refs=row.finding.evidence_refs,
        )
    )


def _checker_ref(finding: Mapping[str, Any]) -> str:
    r"""运行时边的生产者引用。

    形如 `runtime:<checker_id>@<checker_version>`；没有 Checker 身份时退回
    裸 `"runtime"`（例如"无 Checker"的 UNKNOWN Finding，`checker_id` 为 `None`）。
    绝不从 Agent 提供的字段取值——这里只读 Findings 的**执行侧**字段。
    """
    checker_id = str(finding.get("checker_id") or "")
    version = str(finding.get("checker_version") or "")
    if checker_id and version:
        return f"runtime:{checker_id}@{version}"
    return "runtime"


def _agent_producer(ref: str, declared_at: object, fallback: int) -> str:
    r"""Agent 边的生产者引用：`agent:<hypothesis_ref>@<declared_at_revision>`。

    `declared_at` 取自宿主侧 `EpistemicState` 快照的 `last_revision`（整数），
    不是 Agent 自述。非整数或缺失时退回投影 revision——**只降级精度，不猜**。
    """
    revision = declared_at if isinstance(declared_at, int) and declared_at >= 0 else fallback
    return f"agent:{ref}@{revision}"


def project_causal_links(
    nodes: Iterable[ExplanationNode], symptoms: Iterable[ReportedSymptom],
) -> tuple[list[ExplanationNode], list[ExplanationEdge]]:
    """Project explicit, admitted links from the source-filtered assessment nodes."""
    nodes = tuple(nodes)
    hypotheses = {row.id for row in nodes if row.kind == "hypothesis"}
    symptoms_by_id = {row.symptom_id: row for row in symptoms}
    linked_symptoms: dict[str, ExplanationNode] = {}
    links = []
    for record in nodes:
        if record.kind != "assessment_record" or record.status != "SUPPORTED":
            continue
        argument = record.payload.get("argument")
        if isinstance(argument, dict) and (effect := argument.get("causal_effect_ref")):
            source = argument.get("subject_ref")
            if (
                argument.get("coverage") != "FULL_MECHANISM"
                or not isinstance(effect, str) or effect not in symptoms_by_id
                or not isinstance(source, str) or source not in hypotheses
                or record.payload.get("applicability") != "CURRENT"
                or not record.payload.get("binding_current")
            ):
                continue
            symptom = symptoms_by_id[effect]
            linked_symptoms[effect] = ExplanationNode(
                kind="reported_symptom", id=effect, label=symptom.description, status=symptom.source,
            )
            proposal = record.payload.get("proposal")
            rationale = proposal.get("explanation") if isinstance(proposal, dict) else None
            links.append(ExplanationEdge(
                kind=ExplanationEdgeKind.CAUSES,
                source_kind="hypothesis", source=source,
                target_kind="reported_symptom", target=effect,
                authority="agent", basis_refs=(record.id,),
                rationale=rationale if isinstance(rationale, str) else None,
                applicability="CURRENT",
            ))
            continue
        proposal = record.payload.get("proposal")
        if not isinstance(proposal, dict) or not isinstance(raw := proposal.get("causal_link"), dict):
            continue
        link = CausalLinkProposal.model_validate(raw)
        if (link.source_ref not in hypotheses or link.target_ref not in symptoms_by_id
                or not any(row.relation == "SUPPORTS" for row in link.basis_relations)):
            continue
        symptom = symptoms_by_id[link.target_ref]
        linked_symptoms[symptom.symptom_id] = ExplanationNode(
            kind="reported_symptom", id=symptom.symptom_id, label=symptom.description,
            status=symptom.source,
        )
        links.append(ExplanationEdge(
            kind=ExplanationEdgeKind.CAUSES,
            source_kind="hypothesis", source=link.source_ref,
            target_kind="reported_symptom", target=link.target_ref,
            authority="agent", basis_refs=(record.id, *(row.source_ref for row in link.basis_relations)),
            rationale=link.mechanism, producer_ref=record.payload.get("producer_ref"),
            produced_at_revision=record.payload.get("produced_at_revision"),
            applicability="CURRENT" if (
                record.payload.get("applicability") == "CURRENT"
                and record.payload.get("binding_current") is True
            ) else "HISTORICAL",
        ))
    return list(linked_symptoms.values()), links


def build_explanation_graph(
    *,
    case_id: str,
    revision: int,
    evidence_version: str,
    hypotheses: Iterable[Mapping[str, Any]],
    critical_unknowns: Iterable[Mapping[str, Any]],
    findings: Iterable[Mapping[str, Any]],
    evidence: Iterable[Mapping[str, Any]],
    symptoms: Iterable[ReportedSymptom] = (),
    spans: Iterable[Mapping[str, Any]] = (),
    interpretations: Iterable[Mapping[str, Any]] = (),
    knowledge_slices: Iterable[Mapping[str, Any]] = (),
    knowledge_resolver: Any = None,
    observations: Iterable[Mapping[str, Any]] = (),
    assessment_records: Iterable[AssessmentRecord] = (),
    verification_cognition: Iterable[VerificationCognitionRecord] = (),
    open_assessments: Iterable[Mapping[str, Any]] = (),
    interpretation_history: Iterable[CandidateInterpretationSnapshot] = (),
    assessment_interpretation_revisions: Mapping[str, Mapping[str, int]] | None = None,
    finding_claims: Mapping[str, AtomicClaim] | None = None,
    current_interpretations: frozenset[tuple[str, int]] = frozenset(),
) -> ExplanationGraphSummary:
    r"""从既有权威来源生成 E–C–H 投影（不新开真值数据库）。

    **认识隔离约束（SDO-P0.3 / 审计 R-02）**：找节点与找"确定性支撑"是两件事。

    - **节点**：所有传入的 Finding 都建节点，包括 `UNKNOWN` / 不适用 / 失效的。
      删掉它们等于让"曾经被检查过但没定论"从图里消失，那是最坏的一种认识泄漏。
    - **边**：只有 `finding_is_decisive()` 为真的 Finding 才允许产生 `SUPPORTS` /
      `WEAKENS` 这类**确定性支撑**边。指向 `UNKNOWN` Finding 的 `SUPPORTS` 边
      （`authority="agent"`）是本模块原先最危险的产物：图上一旦出现，报告/UI/结案
      预览都可能把"候选支持"读成"Claim 为真"。

    过滤放在**投影内部**而不是调用方：调用方会漏（审计已记录 `diagnosis.py` 与
    `terminal_refs` 判据不一致就是这个漏法）。
    """
    nodes: list[ExplanationNode] = []
    edges: list[ExplanationEdge] = []
    evidence_ids: set[str] = set()
    span_ids: set[str] = set()
    knowledge_ids: set[str] = set()
    observation_ids: set[str] = set()
    observation_rows = {row["observation_id"]: row for row in observations}
    evidence_origins: dict[str, str] = {}
    span_origins: dict[str, str] = {}
    span_rows = {str(row.get("span_id")): row for row in spans}
    assessment_records = tuple(assessment_records)
    assessment_ids = {row.assessment_id for row in assessment_records}
    verification_cognition = tuple(verification_cognition)
    hypotheses = tuple(hypotheses)
    critical_unknowns = tuple(critical_unknowns)
    findings = tuple(findings)
    interpretations = tuple(interpretations)
    interpretation_history = tuple(interpretation_history)
    projected_assessments = {row["assessment"]["goal_id"]: row for row in open_assessments}

    discovery_observations = {
        ref for ref, row in observation_rows.items()
        if str((row.get("request") or {}).get("task_ref") or "").startswith("scoping:")
    }
    cited = {
        ref for row in (*hypotheses, *critical_unknowns, *findings, *interpretations)
        for field in ("evidence_refs", "span_refs", "basis_refs", "answer_basis_refs")
        for ref in row.get(field) or ()
    } | {
        ref for row in hypotheses
        for binding in (*(row.get("supports") or ()), *(row.get("conflicts") or ()))
        for ref in binding.get("basis_ids") or ()
    } | {
        ref for row in assessment_records
        for ref in (*row.proposal.evidence_refs, *row.proposal.span_refs, *row.grounding_span_refs)
    } | {
        ref for row in interpretation_history for ref in (*row.evidence_refs, *row.span_refs)
    }

    for span in span_rows.values():
        span = _as_mapping(span)
        sid = str(span.get("span_id") or "")
        if not sid or (span.get("observation_id") in discovery_observations and sid not in cited):
            continue
        span_ids.add(sid)
        span_origins[sid] = str(span.get("observation_id") or "")
        observation_ids.add(str(span.get("observation_id") or ""))
        nodes.append(
            ExplanationNode(
                kind="evidence_span",
                id=sid,
                label=(
                    f"{span.get('observation_id', '')}:"
                    f"{span.get('start_byte', 0)}-{span.get('end_byte', 0)}"
                ),
                status="RETAINED",
                payload={
                    "observation_id": str(span.get("observation_id") or ""),
                    "stream": str(span.get("stream") or ""),
                    "start_byte": int(span.get("start_byte") or 0),
                    "end_byte": int(span.get("end_byte") or 0),
                    "slice_digest": str(span.get("slice_digest") or ""),
                },
            )
        )

    for ks in knowledge_slices:
        ks = _as_mapping(ks)
        skill_id = str(ks.get("skill_id") or "")
        section_id = str(ks.get("section_id") or "SKILL")
        ver = str(ks.get("skill_version") or "")
        digest = str(ks.get("content_digest") or "")
        if not skill_id:
            continue
        kid = f"{skill_id}:{section_id}@{ver}#{digest[:12]}"
        knowledge_ids.add(kid)
        nodes.append(
            ExplanationNode(
                kind="knowledge_slice",
                id=kid,
                label=f"{skill_id}:{section_id}@{ver}",
                status=str(ks.get("applicability_status") or ""),
                payload={
                    "skill_id": skill_id,
                    "skill_version": ver,
                    "section_id": section_id,
                    "content_digest": digest,
                },
            )
        )

    for record in evidence:
        record = _as_mapping(record)
        eid = str(record.get("evidence_id") or "")
        if not eid or (record.get("observation_id") in discovery_observations and eid not in cited):
            continue
        evidence_ids.add(eid)
        evidence_origins[eid] = str(record.get("observation_id") or "")
        observation_ids.add(str(record.get("observation_id") or ""))
        nodes.append(
            ExplanationNode(
                kind="evidence",
                id=eid,
                label=str(record.get("subject_key") or ""),
                status=None,
            )
        )

    decisive_ids: set[str] = set()
    finding_ids: set[str] = set()
    formal_claim_refs: set[str] = set()
    formal_claim_by_finding: dict[str, str] = {}
    for finding in findings:
        finding = _as_mapping(finding)
        fid = str(finding.get("finding_id") or "")
        if not fid:
            continue
        finding_ids.add(fid)
        decisive = finding_is_decisive(
            assertion_truth=finding.get("assertion_truth") or finding.get("predicate_truth"),
            epoch_match=finding.get("epoch_match", "MATCH"),
            unavailable_evidence_refs=finding.get("unavailable_evidence_refs") or (),
            evidence_refs=finding.get("evidence_refs") or (),
        ) and set(finding.get("evidence_refs") or ()) <= evidence_ids
        if decisive:
            decisive_ids.add(fid)
        nodes.append(
            ExplanationNode(
                kind="finding",
                id=fid,
                label=fid,
                status=str(
                    finding.get("assertion_truth") or finding.get("predicate_truth") or ""
                ),
                payload={
                    "evidence_refs": list(finding.get("evidence_refs") or ()),
                    # 显式标注终结性：让下游不必再猜"这条 Finding 算不算数"。
                    # `terminal=true` 才代表它可以支撑确定性的解释关系。
                    "terminal": decisive,
                    "epoch_match": str(finding.get("epoch_match") or "MATCH"),
                    "checker_ref": _checker_ref(finding),
                },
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
                        # 溯源：这条接地边由哪个 Checker 版本产出（Host 赋值）。
                        producer_ref=_checker_ref(finding),
                        produced_at_revision=revision,
                        applicability="CURRENT" if decisive else "HISTORICAL",
                    )
                )
        if finding_claims and (claim := finding_claims.get(fid)) is not None:
            claim_id = str(finding["claim_id"])
            formal_claim_by_finding[fid] = claim_id
            if claim_id not in formal_claim_refs:
                formal_claim_refs.add(claim_id)
                nodes.append(ExplanationNode(
                    kind="atomic_claim", id=claim_id, label=claim.predicate.value,
                    payload=claim.model_dump(mode="json"),
                ))
            edges.append(ExplanationEdge(
                kind=ExplanationEdgeKind.DERIVED_FROM, source_kind="finding", source=fid,
                target_kind="atomic_claim", target=claim_id, authority="runtime",
                producer_ref=_checker_ref(finding),
                applicability="CURRENT" if decisive else "HISTORICAL",
            ))

    interp_list = [_as_mapping(item) for item in interpretations]
    interp_ids = {str(item.get("ref") or "") for item in interp_list if item.get("ref")}
    basis_types = {
        **dict.fromkeys(evidence_ids, "evidence"),
        **dict.fromkeys(span_ids, "evidence_span"),
        **dict.fromkeys(decisive_ids, "finding"),
        **dict.fromkeys(assessment_ids, "assessment_record"),
        **dict.fromkeys(interp_ids, "candidate_interpretation"),
    }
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
        producer = _agent_producer(ref, hypothesis.get("last_revision"), revision)
        nodes.append(
            ExplanationNode(
                kind="hypothesis",
                id=ref,
                label=ref,
                status=hypothesis.get("evidence_assessment"),
                payload={
                    "assessment": hypothesis.get("assessment"),
                    "evidence_assessment": hypothesis.get("evidence_assessment"),
                    "explanation_status": hypothesis.get("explanation_status"),
                    "most_specific_localization": hypothesis.get("most_specific_localization"),
                },
            )
        )
        for basis_ref in hypothesis.get("basis_refs") or ():
            if basis_kind := basis_types.get(basis_ref):
                edges.append(ExplanationEdge(
                    kind=ExplanationEdgeKind.DEPENDS_ON, source_kind="hypothesis", source=ref,
                    target_kind=basis_kind, target=basis_ref, authority="agent",
                    producer_ref=producer, produced_at_revision=revision,
                ))
        for field, edge_kind in (
            ("supports", ExplanationEdgeKind.SUPPORTS), ("conflicts", ExplanationEdgeKind.WEAKENS),
        ):
            for basis in hypothesis.get(field) or ():
                basis = _as_mapping(basis)
                visible_basis = tuple(dict.fromkeys(
                    ref for ref in basis.get("basis_ids") or () if ref in basis_types
                ))
                for basis_ref in visible_basis:
                    basis_kind = basis_types[basis_ref]
                    kind = edge_kind
                    if basis_kind == "candidate_interpretation":
                        kind = ExplanationEdgeKind.INDICATES if field == "supports" else ExplanationEdgeKind.COUNTERINDICATES
                    edges.append(ExplanationEdge(
                        kind=kind, source_kind=basis_kind, source=basis_ref,
                        target_kind="hypothesis", target=ref,
                        authority="agent", basis_refs=visible_basis,
                        rationale=basis.get("meaning"), producer_ref=producer,
                        unresolved_conditions=tuple(hypothesis.get("unresolved_preconditions") or ())
                        if field == "conflicts" else (),
                        produced_at_revision=revision,
                    ))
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
                        producer_ref=producer,
                        produced_at_revision=revision,
                    )
                )
        for kref in hypothesis.get("knowledge_refs") or ():
            resolved_k = knowledge_resolver(kref) if callable(knowledge_resolver) else kref
            if resolved_k in knowledge_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.INFORMED_BY,
                        source_kind="hypothesis",
                        source=ref,
                        target_kind="knowledge_slice",
                        target=str(resolved_k),
                        authority="agent",
                        producer_ref=producer,
                        produced_at_revision=revision,
                    )
                )

    for interp in interp_list:
        iref = str(interp.get("ref") or "")
        if not iref:
            continue
        iproducer = _agent_producer(iref, interp.get("revision"), revision)
        nodes.append(
            ExplanationNode(
                kind="candidate_interpretation",
                id=iref,
                label=str(interp.get("claim_text") or "")[:120],
                status=str(interp.get("kind") or "DIRECT_READING"),
                payload={
                    "target_objects": list(interp.get("target_objects") or ()),
                    "unresolved_preconditions": list(interp.get("unresolved_preconditions") or ()),
                    "authority": "agent",
                    "revision": interp.get("revision"),
                },
            )
        )
        for eref in interp.get("evidence_refs") or ():
            if eref in evidence_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.DERIVED_FROM,
                        source_kind="candidate_interpretation",
                        source=iref,
                        target_kind="evidence",
                        target=str(eref),
                        authority="agent",
                        basis_refs=(str(eref),),
                        producer_ref=iproducer,
                        produced_at_revision=revision,
                    )
                )
        for sref in interp.get("span_refs") or ():
            if sref in span_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.DERIVED_FROM,
                        source_kind="candidate_interpretation",
                        source=iref,
                        target_kind="evidence_span",
                        target=str(sref),
                        authority="agent",
                        basis_refs=(str(sref),),
                        producer_ref=iproducer,
                        produced_at_revision=revision,
                    )
                )
        for dep in interp.get("depends_on_interpretations") or ():
            if dep != iref and dep in interp_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.DERIVED_FROM,
                        source_kind="candidate_interpretation",
                        source=iref,
                        target_kind="candidate_interpretation",
                        target=str(dep),
                        authority="agent",
                        producer_ref=iproducer,
                        produced_at_revision=revision,
                    )
                )
        for kref in interp.get("knowledge_refs") or ():
            resolved_k = knowledge_resolver(kref) if callable(knowledge_resolver) else kref
            if resolved_k in knowledge_ids:
                edges.append(
                    ExplanationEdge(
                        kind=ExplanationEdgeKind.INFORMED_BY,
                        source_kind="candidate_interpretation",
                        source=iref,
                        target_kind="knowledge_slice",
                        target=str(resolved_k),
                        authority="agent",
                        producer_ref=iproducer,
                        produced_at_revision=revision,
                    )
                )
        rel_kind = (
            ExplanationEdgeKind.COUNTERINDICATES
            if interp.get("relation_to_hypothesis") == "COUNTERINDICATES"
            else ExplanationEdgeKind.INDICATES
        )
        for href in interp.get("hypothesis_refs") or ():
            if href in all_hypothesis_refs and interp.get("relation_to_hypothesis", "INDICATES"):
                edges.append(
                    ExplanationEdge(
                        kind=rel_kind,
                        source_kind="candidate_interpretation",
                        source=iref,
                        target_kind="hypothesis",
                        target=str(href),
                        authority="agent",
                        basis_refs=tuple(str(s) for s in (interp.get("span_refs") or ())),
                        unresolved_conditions=tuple(
                            str(u) for u in (interp.get("unresolved_preconditions") or ())
                        ),
                        producer_ref=iproducer,
                        produced_at_revision=revision,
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
                status=str(unknown.get("disposition") or "OPEN"),
                payload={"blocked_reason": unknown.get("blocked_reason")},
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
                        producer_ref=_agent_producer(
                            h, unknown.get("last_revision"), revision
                        ),
                        produced_at_revision=revision,
                    )
                )

    for ref in sorted(observation_ids & observation_rows.keys()):
        nodes.append(ExplanationNode(
            kind="observation", id=ref, label=str(observation_rows[ref].get("device") or ref),
        ))
    for source_kind, origins in (("evidence_span", span_origins), ("evidence", evidence_origins)):
        for ref, origin in origins.items():
            if origin in observation_rows:
                edges.append(ExplanationEdge(
                    kind=ExplanationEdgeKind.DERIVED_FROM,
                    source_kind=cast(ExplanationEntityKind, source_kind),
                    source=ref,
                    target_kind="observation", target=origin, authority="runtime",
                ))

    def candidate_edge(
        source_kind: ExplanationEntityKind, source: str,
        target_kind: ExplanationEntityKind, target: str, *,
        producer: str, produced: int, current: bool,
        kind: ExplanationEdgeKind = ExplanationEdgeKind.DERIVED_FROM,
    ) -> None:
        edges.append(ExplanationEdge(
            kind=kind, source_kind=source_kind, source=source,
            target_kind=target_kind, target=target, authority="agent",
            producer_ref=producer, produced_at_revision=produced,
            applicability="CURRENT" if current else "HISTORICAL",
        ))

    versioned = {(row.ref, row.revision): f"{len(row.ref)}:{row.ref}@{row.revision}"
                 for row in interpretation_history}
    for hypothesis in hypotheses:
        ref = str(hypothesis["ref"])
        for field, kind in (("supports", ExplanationEdgeKind.INDICATES),
                            ("conflicts", ExplanationEdgeKind.COUNTERINDICATES)):
            for finding in {
                basis_ref
                for binding in hypothesis.get(field, ())
                for basis_ref in _as_mapping(binding).get("basis_ids", ())
            } & decisive_ids:
                if claim_id := formal_claim_by_finding.get(finding):
                    candidate_edge(
                        "hypothesis", ref, "atomic_claim", claim_id,
                        producer=_agent_producer(ref, hypothesis.get("last_revision"), revision),
                        produced=revision, current=True, kind=kind,
                    )
    previous_versions: dict[str, str] = {}
    replaced = {row.ref: versioned[row.ref, row.revision] for row in interpretation_history}
    for row in interpretation_history:
        source = versioned[row.ref, row.revision]
        current = (row.ref, row.revision) in current_interpretations
        nodes.append(ExplanationNode(
            kind="candidate_interpretation_revision", id=source, label=row.claim_text[:120],
            payload={**interpretation_json(row), "authority": "agent",
                     "applicability": "CURRENT" if current else "HISTORICAL"},
        ))
        producer = _agent_producer(row.ref, row.revision, revision)
        if previous := previous_versions.get(row.ref) or replaced.get(row.supersedes_ref):
            candidate_edge(
                "candidate_interpretation_revision", source,
                "candidate_interpretation_revision",
                previous, producer=producer, produced=row.revision, current=False,
                kind=ExplanationEdgeKind.REVISED_FROM,
            )
        previous_versions[row.ref] = source
        for identity in row.dependency_revisions:
            if identity in versioned:
                candidate_edge(
                    "candidate_interpretation_revision", source,
                "candidate_interpretation_revision",
                    versioned[identity], producer=producer, produced=row.revision, current=current,
                )
        for refs, ids, kind in ((row.span_refs, span_ids, "evidence_span"),
                                (row.evidence_refs, evidence_ids, "evidence")):
            for ref in refs:
                if ref in ids:
                    candidate_edge(
                        "candidate_interpretation_revision", source, kind, ref,
                        producer=producer, produced=row.revision, current=current,
                    )
        for ref in row.knowledge_refs:
            if ref in knowledge_ids:
                candidate_edge(
                    "candidate_interpretation_revision", source, "knowledge_slice", ref,
                    producer=producer, produced=row.revision, current=current,
                    kind=ExplanationEdgeKind.INFORMED_BY,
                )

    for goal_ref, row in projected_assessments.items():
        assessment = row["assessment"]
        nodes.append(ExplanationNode(
            kind="goal_assessment", id=goal_ref, label=assessment["statement"],
            status=assessment["status"], payload=dict(row),
        ))
        for ref in row.get("hypothesis_refs", ()):
            if ref in all_hypothesis_refs:
                candidate_edge(
                    "hypothesis", ref, "goal_assessment", goal_ref,
                    producer=assessment["assignment_ref"],
                    produced=assessment["diagnosis_revision"],
                    current=bool(row.get("binding_current", False)),
                    kind=ExplanationEdgeKind.INFORMED_BY,
                )
    prior_premises: dict[tuple[str, str], str] = {}
    for record in sorted(assessment_records, key=lambda row: row.plan_revision):
        ref = record.assessment_id
        goal_row = projected_assessments.get(record.goal_id)
        applicable = goal_row["assessment"]["applicable_assessment_refs"] if goal_row else ()
        current = ref in applicable
        nodes.append(ExplanationNode(
            kind="assessment_record", id=ref, label=record.proposal.statement,
            status=record.proposal.assessment,
            payload={
                "authority": "agent",
                "applicability": "CURRENT" if current else "HISTORICAL",
                "binding_current": bool(goal_row and goal_row.get("binding_current", False)),
                "direct_goal_answer": record.direct_goal_answer,
                "plan_revision": record.plan_revision,
                "producer_ref": record.producer_ref,
                "produced_at_revision": record.case_revision,
                "proposal": record.proposal.model_dump(mode="json", exclude_none=True),
            },
        ))
        if goal_row:
            candidate_edge(
                "goal_assessment", record.goal_id, "assessment_record", ref,
                producer=record.producer_ref, produced=record.case_revision, current=current,
                kind=ExplanationEdgeKind.ASSESSED_AS,
            )
        if (previous := record.previous_assessment_ref) and previous in assessment_ids:
            candidate_edge(
                "assessment_record", ref, "assessment_record", previous,
                producer=record.producer_ref, produced=record.case_revision, current=current,
                kind=ExplanationEdgeKind.REVISED_FROM,
            )
        for premise in record.proposal.requires_premise_refs:
            if dependency := prior_premises.get((record.assignment_ref, premise)):
                candidate_edge(
                    "assessment_record", ref, "assessment_record", dependency,
                    producer=record.producer_ref, produced=record.case_revision,
                    current=current and dependency in applicable, kind=ExplanationEdgeKind.REQUIRES,
                )
        dependencies = {
            premise: prior_premises[record.assignment_ref, premise]
            for premise in record.proposal.requires_premise_refs
            if (record.assignment_ref, premise) in prior_premises
        }
        if record.premise_id is not None:
            prior_premises[record.assignment_ref, record.premise_id] = ref
        versions = (assessment_interpretation_revisions or {}).get(ref, {})
        visible_sources: dict[str, tuple[ExplanationEntityKind, str]] = {}
        for source_kind, source_refs, visible in (
            ("evidence_span", record.proposal.span_refs, span_ids),
            ("evidence", record.proposal.evidence_refs, evidence_ids),
            ("finding", record.proposal.finding_refs, finding_ids),
            ("knowledge_slice", record.proposal.knowledge_refs, knowledge_ids),
        ):
            for source_ref in source_refs:
                if source_ref in visible:
                    visible_sources[source_ref] = (cast(ExplanationEntityKind, source_kind), source_ref)
        for source_ref in record.proposal.interpretation_refs:
            version = versions.get(source_ref)
            if version is not None and (source_ref, version) in versioned:
                visible_sources[source_ref] = ("candidate_interpretation_revision", versioned[source_ref, version])
        for premise, dependency in dependencies.items():
            visible_sources[premise] = ("assessment_record", dependency)
        proposal_payload = nodes[-1].payload["proposal"]
        if isinstance(proposal_payload, dict):
            for field in ("basis_refs", "span_refs", "evidence_refs", "finding_refs",
                          "interpretation_refs", "knowledge_refs", "requires_premise_refs"):
                proposal_payload[field] = [item for item in proposal_payload.get(field, [])
                                           if item in visible_sources]
            proposal_payload["basis_relations"] = [
                item for item in proposal_payload.get("basis_relations", [])
                if isinstance(item, dict) and item.get("source_ref") in visible_sources
            ]
            causal_link = proposal_payload.get("causal_link")
            if isinstance(causal_link, dict):
                relations = causal_link.get("basis_relations", [])
                if any(not isinstance(item, dict) or item.get("source_ref") not in visible_sources
                       for item in relations):
                    proposal_payload.pop("causal_link", None)
        for relation in record.proposal.basis_relations:
            source = visible_sources.get(relation.source_ref)
            if source is None:
                continue
            source_kind, source_id = source
            necessary = relation.relation == "NECESSARY_CONDITION"
            edges.append(ExplanationEdge(
                kind=ExplanationEdgeKind.REQUIRES if necessary else ExplanationEdgeKind(relation.relation),
                source_kind="assessment_record" if necessary else source_kind,
                source=ref if necessary else source_id,
                target_kind=source_kind if necessary else "assessment_record",
                target=source_id if necessary else ref,
                authority="agent", basis_refs=(relation.source_ref,), rationale=relation.explanation,
                producer_ref=record.producer_ref, produced_at_revision=record.case_revision,
                applicability="CURRENT" if current and (source_kind != "assessment_record" or source_id in applicable) else "HISTORICAL",
            ))
        for kind, refs in (
            ("evidence_span", record.grounding_span_refs),
            ("evidence", record.proposal.evidence_refs),
            ("finding", record.proposal.finding_refs),
            ("knowledge_slice", record.proposal.knowledge_refs),
            ("candidate_interpretation_revision", tuple(
                versioned[item, versions[item]]
                for item in record.proposal.interpretation_refs
                if item in versions and (item, versions[item]) in versioned
            )),
        ):
            valid = {
                "evidence_span": span_ids, "evidence": evidence_ids, "finding": finding_ids,
                "knowledge_slice": knowledge_ids,
                "candidate_interpretation_revision": set(versioned.values()),
            }[kind]
            for target in refs:
                if target in valid:
                    candidate_edge(
                        "assessment_record", ref, cast(ExplanationEntityKind, kind), target,
                        producer=record.producer_ref, produced=record.case_revision,
                        current=current,
                        kind=(ExplanationEdgeKind.INFORMED_BY if kind == "knowledge_slice"
                              else ExplanationEdgeKind.GROUNDED_IN),
                    )

    node_index = {node.id: node for node in nodes}
    retired = {
        row.supersedes for row in verification_cognition if row.supersedes is not None
    }
    for item in verification_cognition:
        kind = cast(ExplanationEntityKind, f"verification_{item.kind}")
        node = ExplanationNode(
            kind=kind, id=item.ref, label=item.statement,
            status="HISTORICAL" if item.withdrawn or item.ref in retired else "CURRENT",
            payload={
                "owner": item.assignment_ref, "role": item.role, "goal_critique": item.goal_critique,
                "target_objects": list(item.target_objects),
                "basis_refs": list(item.basis_refs),
                "observation_refs": list(item.observation_refs),
            },
        )
        nodes.append(node)
        node_index[item.ref] = node

    reviewed = {
        ref for record in assessment_records if record.argument and not record.withdrawn
        and record.proposal.assessment == "SUPPORTED"
        and node_index[record.assessment_id].payload["applicability"] == "CURRENT"
        and (record.argument.coverage != "FULL_MECHANISM"
             or node_index[record.assessment_id].payload["binding_current"])
        for ref in record.argument.reviewed_conflict_refs
    }
    for record in assessment_records:
        argument = record.argument
        subject = node_index.get(argument.subject_ref) if argument else None
        if argument is None or subject is None or not set(argument.basis_refs) <= node_index.keys():
            continue
        node = node_index[record.assessment_id]
        current = node.payload["applicability"] == "CURRENT"
        if argument.coverage == "FULL_MECHANISM":
            current = current and bool(node.payload["binding_current"])
        conflict = argument.premise_conflict
        conflict_visible = conflict is not None and conflict.invalidated_ref in node_index and (
            set(conflict.conflict_evidence_refs) <= node_index.keys()
        )
        if conflict_visible and conflict is not None:
            disputed = node_index[conflict.invalidated_ref]
            if disputed.kind == "candidate_interpretation":
                conflict_visible = disputed.payload.get("revision") == argument.conflict_revision
        payload = argument.model_dump(mode="json", exclude_none=True)
        if not conflict_visible:
            payload.pop("premise_conflict", None)
        payload["reviewed_conflict_refs"] = [
            ref for ref in argument.reviewed_conflict_refs if ref in node_index
        ]
        node.payload["argument"] = payload
        node.payload["argument_applicability"] = "CURRENT" if current else "HISTORICAL"
        relation = {
            "SUPPORTED": ExplanationEdgeKind.SUPPORTS, "REFUTED": ExplanationEdgeKind.REFUTES,
        }.get(record.proposal.assessment)
        if relation is not None:
            edges.append(ExplanationEdge(
                kind=relation, source_kind=node.kind, source=node.id,
                target_kind=subject.kind, target=subject.id, basis_refs=argument.basis_refs,
                producer_ref=record.producer_ref, produced_at_revision=record.case_revision,
                applicability="CURRENT" if current else "HISTORICAL",
            ))
        if current and conflict_visible and conflict is not None and record.assessment_id not in reviewed:
            disputed = node_index[conflict.invalidated_ref]
            disputed.payload.setdefault("epistemic_conflict", "CONTESTED")
    symptom_nodes, causal_edges = project_causal_links(nodes, symptoms)
    unique_edges = {
        (edge.kind, edge.source_kind, edge.source, edge.target_kind, edge.target,
         edge.authority, edge.applicability,
         edge.rationale, frozenset(edge.basis_refs),
         edge.producer_ref if edge.applicability == "HISTORICAL" else None): edge
        for edge in edges
    }
    return ExplanationGraphSummary(
        case_id=case_id,
        revision=revision,
        evidence_version=evidence_version,
        nodes=(*nodes, *symptom_nodes),
        edges=(*unique_edges.values(), *causal_edges),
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
    budget_used: Mapping[str, int],
    budget_limits: Mapping[str, int],
    constraints: Iterable[str],
    available_evidence: frozenset[str] = frozenset(),
    case_revision: int | None = None,
    decision_category: Literal["CONTINUE", "CONCLUDE", "ABSTAIN"] = "ABSTAIN",
    selected_refs: frozenset[str] = frozenset(),
    grounded_anchor_refs: frozenset[str] = frozenset(),
    handled_conflicts: frozenset[str] = frozenset(),
) -> DiagnosisDecisionInput:
    views = tuple(
        HypothesisDecisionView(
            ref=str(h.get("ref") or ""),
            assessment=str(h.get("assessment") or "PROPOSED"),
            explanation_status=h.get("explanation_status"),
            most_specific_localization=h.get("most_specific_localization"),
            evidence_refs=tuple(h.get("evidence_refs") or ()),
            supports=tuple(h.get("supports") or ()),
            conflicts=tuple(h.get("conflicts") or ()),
            unresolved_preconditions=tuple(h.get("unresolved_preconditions") or ()),
            necessary_unknown_refs=tuple(h.get("necessary_unknown_refs") or ()),
            alternative_to=tuple(h.get("alternative_to") or ()),
        )
        for h in hypotheses
        if isinstance(h, Mapping) and h.get("ref")
    )

    questions = tuple(
        CriticalUnknownDecisionView(
            ref=str(u.get("ref") or ""),
            question=str(u.get("question") or ""),
            disposition=str(u.get("disposition") or "OPEN"),  # type: ignore[arg-type]
            hypothesis_refs=tuple(u.get("hypothesis_refs") or ()),
        )
        for u in critical_unknowns
        if isinstance(u, Mapping) and u.get("ref")
    )

    unresolved = tuple(row for row in questions if row.disposition == "OPEN")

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
    c2_passed: bool | None = None
    c2_detail = "no eligible candidate"
    if candidates:
        invalid_evidence = sorted({
            ref for candidate in candidates for ref in candidate.evidence_refs
            if ref not in available_evidence
        })
        c2_passed = all(
            candidate.evidence_refs for candidate in candidates
        ) and not invalid_evidence
        c2_detail = (
            "selected support has current Evidence"
            if c2_passed else f"missing or invalid support: evidence={invalid_evidence}"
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
            and {ref for basis in candidate.conflicts for ref in basis.basis_ids} <= handled_conflicts
            for candidate in candidates
        )
    checks.append(
        DecisionReadyCheck(
            code="C4", name="Contradiction Handling", authority="MIXED",
            passed=c4_passed,
            detail=(
                "Host counts declared counterevidence references; whether counter-evidence is "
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

    selected = {candidate.ref for candidate in candidates}
    required_by_selected = {
        req for candidate in candidates for req in candidate.necessary_unknown_refs
    }
    answered = {row.ref for row in questions if row.disposition == "ANSWERED"}
    host_ready = (
        bool(candidates)
        and c2_passed is True
        and c3_passed is True
        and c4_passed is True
        and all(not candidate.unresolved_preconditions for candidate in candidates)
        and required_by_selected <= answered
        and not any(
            bool(selected.intersection(item.hypothesis_refs))
            for item in unresolved
        )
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
