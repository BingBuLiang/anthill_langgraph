r"""L4-P2 验收：最小因果解释结构与档位变更的确定性审计（§5.2/5.4）。

**缺陷背景（真实 manual8 运行）**：`Hypothesis` 只有 `assessment`（五个单词）
+ `rationale`（自由文本），第 5 轮把 `H4-isp-export-filter` 降档为 `WEAKENED`
却**没有一条结构化的冲突依据**（它引用的决定性 Finding 是 CE 进口 route-map
DENY，属于支持竞争假设 H3 的证据）。“为什么弱化”全部沉在 prose 里，Host 无
法审计、二次运行无法复现。

本文件钉死 P2 的两个确定性闭环（宿主侧、无 LLM 注入检查结论）：

1. **`Hypothesis` 最小解释结构**（gap 对照分析 §10.1 “最小档”）：
   - `explanation_status` 四档（ADEQUATE/INCOMPLETE/INSUFFICIENT/CONTRADICTED）——
     `A_t(h,g)` 的落地，独立于 TruthValue / overall_status；
   - `supported_findings ⊆ finding_refs`（SUPPORTS 必须先被引用）；
   - `conflicting_findings` 必须落在当前可用 Findings 内（WEAKENS / X 维度）；
   - `UNGROUNDED_CONTRADICTION`：声明 `CONTRADICTED` 却点名不出一条冲突 Finding
     是“无证据托底的自述”，拒绝；
   - `PROMOTION/DOWNGRADE` 相关 `unresolved_preconditions`、
     `most_specific_localization`、`alternative_to` 随假设声明。
2. **档位变更的“新证纪律”**（`_review_turn`）：
   - `ASSESSMENT_WITHOUT_FRESH_EVIDENCE`：已存在假设改档为
     WEAKENED/STRENGTHENED/SUPPORTED 却不引用任何**本轮新增**终结 Finding，
     拒绝（防止只凭旧证据空转改档）；上一快照不可用时静默放行。
3. **`EpistemicState` 确定性审计**（`_audit_note`，不读语义）：
   `DOWNGRADE_WITHOUT_CONFLICT_BACKING` 显性化“H4 式无依据弱化”，
   `DOWNGRADE_CONFLICT_BACKED/INSUFFICIENT_BACKED/CONTRADICTED_BACKED` 记录
   有依据的降档，`PROMOTION_FRESH_EVIDENCE/WITHOUT_FRESH_EVIDENCE` 记录升档
   是否带新证。

**负向约束**：所有 fixture 用中性占位值（`rtr-1`/`POL-1`/`198.51.100.0/24`），
不硬编码真实设备/策略/IP。
"""

from types import SimpleNamespace

from anthill.case.orchestration.diagnosis import _review_turn
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.case import DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    FindingSummary,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import (
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import PermissionDenied  # noqa: F401  (契约可读性参考)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import ScopeReadiness
from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisTurn,
    Hypothesis,
)

_CASE = "case:p2"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")
_RTR = "rtr-1"
_POL = "POL-1"


# --------------------------------------------------------------------------- #
# fixture 工厂：沿用 test_p2_hypothesis_lineage 的 E-C-H 构造 pattern。
# --------------------------------------------------------------------------- #
def _finding(finding_id: str, *, truth: TruthValue = TruthValue.TRUE) -> VerificationFinding:
    return VerificationFinding(
        finding_id=finding_id,
        claim_id=f"claim:{finding_id}",
        evaluation=EvaluationContext(
            config_epoch="config:2", state_epoch="state:2", checker_model_version="bgp-1"
        ),
        predicate_truth=truth,
        assertion_truth=truth,
        evidence_refs=(f"ev:{finding_id}",),
        checker_version="bgp-1",
    )


def _summary(*finding_ids: str) -> tuple[FindingSummary, ...]:
    return tuple(
        FindingSummary(
            claim=AtomicClaim(
                predicate=PredicateName.EXISTS,
                subject=ObjectRef(
                    object_type=ObjectType.DEVICE,
                    identity={"device": _RTR},
                ),
                scope=ClaimScope(device=_RTR),
            ),
            finding=_finding(fid),
            epoch_match=EpochMatch.MATCH,
        )
        for fid in finding_ids
    )


def _pack(finding_summaries: tuple[FindingSummary, ...] = ()) -> ContextPack:
    return ContextPack(
        case_id=_CASE,
        diagnosis_goal=DiagnosisGoal.single_symptom("route missing", object_hints=(_RTR,)),
        task_constraints=PackTaskConstraints(
            revision=0,
            readable_devices=(),
            denied_read_devices=(),
            excluded_fault_targets=(),
            allowed_operations=(),
            denied_operations=(),
        ),
        investigation_scope=PackScope(
            scope_id="scope:t",
            revision=0,
            readiness=ScopeReadiness.READY,
            readiness_detail="",
            observation_targets=(),
            fault_search_targets=(),
            frontier_targets=(),
            protocol_domains=(),
            candidate_domains=(),
        ),
        target_epochs=_EPOCHS,
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=(),
        finding_summary=finding_summaries,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
    )


def _task() -> TaskContract:
    return TaskContract(
        question="Why is the route missing?",
        goal=DiagnosisGoal.single_symptom("route missing", object_hints=(_RTR,)),
        readable_devices=frozenset({_RTR}),
        denied_read_devices=frozenset(),
        excluded_fault_targets=frozenset(),
    )


def _hypothesis(
    ref: str,
    *,
    assessment: str = "PROPOSED",
    finding_refs: tuple[str, ...] = (),
    supported_findings: tuple[str, ...] = (),
    conflicting_findings: tuple[str, ...] = (),
    explanation_status: str | None = None,
    unresolved_preconditions: tuple[str, ...] = (),
    most_specific_localization: str | None = None,
    alternative_to: tuple[str, ...] = (),
) -> Hypothesis:
    return Hypothesis(
        ref=ref,
        mechanism=f"{ref} mechanism",
        rationale=f"{ref} rationale",
        assessment=assessment,
        finding_refs=finding_refs,
        fault_targets=(),
        supported_findings=supported_findings,
        conflicting_findings=conflicting_findings,
        explanation_status=explanation_status,
        unresolved_preconditions=unresolved_preconditions,
        most_specific_localization=most_specific_localization,
        alternative_to=alternative_to,
    )


def _turn(*hypotheses) -> DiagnosisTurn:
    return DiagnosisTurn(
        hypotheses=hypotheses,
        critical_unknowns=(),
        abstain="unit-test abstain placeholder",
    )


# --------------------------------------------------------------------------- #
# 1. `_review_turn` 最小解释结构闸门（硬拒绝、结构化反馈）
# --------------------------------------------------------------------------- #
def test_rejects_supported_findings_outside_finding_refs() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="RETAINED",
                finding_refs=("finding:f1",),
                supported_findings=("finding:f1", "finding:f2"),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.feedback["code"] == "INVALID_SUPPORTED_FINDINGS"


def test_rejects_conflicting_findings_not_in_available() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="RETAINED",
                finding_refs=("finding:f1",),
                conflicting_findings=("finding:unknown",),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.feedback["code"] == "INVALID_CONFLICTING_FINDINGS"


def test_rejects_ungrounded_contradiction() -> None:
    """CONTRADICTED 必须点名至少一条冲突 Finding，否则是模型自述性“被反驳”。"""
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="WEAKENED",
                finding_refs=("finding:f1",),
                explanation_status="CONTRADICTED",
                conflicting_findings=(),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.feedback["code"] == "UNGROUNDED_CONTRADICTION"
    assert isinstance(verdict.feedback, dict)


def test_accepts_contradiction_with_conflicting_finding_backing() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="WEAKENED",
                finding_refs=("finding:f1",),
                explanation_status="CONTRADICTED",
                conflicting_findings=("finding:f2",),
            )
        ),
        context=_pack(_summary("finding:f1", "finding:f2")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
    )
    assert verdict is None


def test_accepts_supported_findings_subset_and_bounded_fields() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="SUPPORTED",
                finding_refs=("finding:f1",),
                supported_findings=("finding:f1",),
                most_specific_localization=f"{_RTR}/config-object/prefix",
                unresolved_preconditions=(),
                alternative_to=("H2",),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
        previous_hypothesis_state={"H1": ("RETAINED", ())},
    )
    # SUPPORTED 是升档：上一快照没有 f1 → f1 是新增 → 通过新证纪律闸门。
    assert verdict is None


# --------------------------------------------------------------------------- #
# 2. “新证纪律”闸门（档位变更必须带本轮新增终结 Finding）
# --------------------------------------------------------------------------- #
def test_rejects_downgrade_without_fresh_evidence() -> None:
    """manual8 H4 形态：WEAKENED 却只重复引用旧 Findings → 拒绝。"""
    verdict = _review_turn(
        _turn(_hypothesis("H1", assessment="WEAKENED", finding_refs=("finding:f1",))),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
        previous_hypothesis_state={"H1": ("RETAINED", ("finding:f1",))},
    )
    assert verdict is not None
    assert verdict.feedback["code"] == "ASSESSMENT_WITHOUT_FRESH_EVIDENCE"
    assert isinstance(verdict.feedback, dict)
    assert verdict.feedback["previous_assessment"] == "RETAINED"


def test_accepts_downgrade_with_fresh_evidence() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="WEAKENED",
                finding_refs=("finding:f1", "finding:f2"),
                conflicting_findings=("finding:f2",),
            )
        ),
        context=_pack(_summary("finding:f1", "finding:f2")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
        previous_hypothesis_state={"H1": ("RETAINED", ("finding:f1",))},
    )
    assert verdict is None


def test_rejects_promotion_without_fresh_evidence() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="STRENGTHENED",
                finding_refs=("finding:f1",),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
        previous_hypothesis_state={"H1": ("RETAINED", ("finding:f1",))},
    )
    assert verdict is not None
    assert verdict.feedback["code"] == "ASSESSMENT_WITHOUT_FRESH_EVIDENCE"


def test_fresh_evidence_gate_silent_when_no_history() -> None:
    """上一快照不可用时静默放行（与 hypothesis_lineage 缺省语义一致）。"""
    verdict = _review_turn(
        _turn(_hypothesis("H1", assessment="WEAKENED", finding_refs=("finding:f1",))),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
    )
    assert verdict is None


def test_unchanged_assessment_does_not_trigger_fresh_evidence_gate() -> None:
    verdict = _review_turn(
        _turn(
            _hypothesis(
                "H1",
                assessment="WEAKENED",
                finding_refs=("finding:f1",),
            )
        ),
        context=_pack(_summary("finding:f1")),
        task=_task(),
        known_hypotheses={"H1"},
        revision=0,
        required_stop=None,
        previous_hypothesis_state={"H1": ("WEAKENED", ("finding:f1",))},
    )
    # 档位未变（WEAKENED -> WEAKENED）：改述/补细节不触发“无新证改档”。
    assert verdict is None


# --------------------------------------------------------------------------- #
# 3. `EpistemicState` 确定性审计：档位变更的“为什么”结构化
# --------------------------------------------------------------------------- #
def _snapshot_h(
    ref: str,
    assessment: str,
    *,
    finding_refs=(),
    supported=(),
    conflicting=(),
    es=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        ref=ref,
        assessment=assessment,
        rationale="r",
        finding_refs=finding_refs,
        fault_targets=(),
        explanation_status=es,
        supported_findings=supported,
        conflicting_findings=conflicting,
        unresolved_preconditions=(),
        most_specific_localization=None,
        alternative_to=(),
    )


def _record(state: EpistemicState, *hypotheses, revision: int) -> None:
    state.record_turn(
        SimpleNamespace(hypotheses=hypotheses, critical_unknowns=()),
        revision=revision,
    )


def test_audit_first_declaration() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(state, _snapshot_h("H1", "PROPOSED"), revision=1)
    (h,) = state.summary().hypotheses
    (audit,) = h.audits
    assert audit.previous_assessment is None
    assert audit.note == "FIRST_DECLARATION"


def test_audit_flags_h4_style_unbacked_downgrade() -> None:
    """manual8 形态：降档为 WEAKENED，却无冲突 Finding、也无 INSUFFICIENT/CONTRADICTED。"""
    state = EpistemicState(case_id=_CASE)
    _record(state, _snapshot_h("H1", "PROPOSED"), revision=1)
    _record(state, _snapshot_h("H1", "WEAKENED", finding_refs=("finding:f1",)), revision=5)
    (h,) = state.summary().hypotheses
    assert h.audits[-1].note == "DOWNGRADE_WITHOUT_CONFLICT_BACKING"
    assert h.audits[-1].finding_delta == ("finding:f1",)  # 有新证但无结构化冲突背书


def test_audit_downgrade_conflict_backed() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(state, _snapshot_h("H1", "RETAINED"), revision=1)
    _record(
        state,
        _snapshot_h(
            "H1",
            "WEAKENED",
            finding_refs=("finding:f1", "finding:f2"),
            conflicting=("finding:f2",),
        ),
        revision=3,
    )
    (h,) = state.summary().hypotheses
    assert h.audits[-1].note == "DOWNGRADE_CONFLICT_BACKED"
    assert h.audits[-1].conflicting_findings == ("finding:f2",)


def test_audit_downgrade_status_backed() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(state, _snapshot_h("H1", "RETAINED"), revision=1)
    _record(
        state,
        _snapshot_h("H1", "WEAKENED", finding_refs=("finding:f1",), es="INSUFFICIENT"),
        revision=4,
    )
    (h,) = state.summary().hypotheses
    assert h.audits[-1].note == "DOWNGRADE_INSUFFICIENT_BACKED"


def test_audit_promotion_tracks_fresh_evidence() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(state, _snapshot_h("H1", "RETAINED", finding_refs=("finding:f1",)), revision=1)
    _record(
        state,
        _snapshot_h("H1", "SUPPORTED", finding_refs=("finding:f1", "finding:f3")),
        revision=5,
    )
    (h,) = state.summary().hypotheses
    audit = h.audits[-1]
    assert audit.note == "PROMOTION_FRESH_EVIDENCE"
    assert audit.finding_delta == ("finding:f3",)


def test_audit_standing_held_revised() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(
        state,
        _snapshot_h("H1", "WEAKENED", finding_refs=("finding:f1",)),
        revision=1,
    )
    _record(
        state,
        _snapshot_h(
            "H1", "WEAKENED", finding_refs=("finding:f1",), es="INCOMPLETE"
        ),
        revision=5,
    )
    (h,) = state.summary().hypotheses
    assert h.audits[-1].note == "STANDING_HELD_REVISED"


def test_summary_exposes_p2_explanation_fields() -> None:
    state = EpistemicState(case_id=_CASE)
    _record(
        state,
        _snapshot_h(
            "H1",
            "SUPPORTED",
            finding_refs=("finding:f1",),
            supported=("finding:f1",),
            es="ADEQUATE",
        ),
        revision=1,
    )
    (h,) = state.summary().hypotheses
    assert h.explanation_status == "ADEQUATE"
    assert h.supported_findings == ("finding:f1",)
    assert isinstance(h.audits, tuple)


def test_p2_contract_roundtrips_through_context_pack() -> None:
    from anthill.contracts.context_pack import (
        EpistemicStateSummary,
        HypothesisAssessmentAudit,
        HypothesisStateSummary,
    )

    h = HypothesisStateSummary(
        ref="H1",
        assessment="WEAKENED",
        conflicting_findings=("finding:f2",),
        explanation_status="INCOMPLETE",
        audits=(
            HypothesisAssessmentAudit(
                revision=3,
                previous_assessment="RETAINED",
                assessment="WEAKENED",
                finding_delta=("finding:f2",),
                conflicting_findings=("finding:f2",),
                explanation_status="INCOMPLETE",
                note="DOWNGRADE_CONFLICT_BACKED",
            ),
        ),
    )
    summary = EpistemicStateSummary(hypotheses=(h,))
    assert EpistemicStateSummary.model_validate_json(summary.model_dump_json()) == summary
    assert summary.hypotheses[0].audits[0].note == "DOWNGRADE_CONFLICT_BACKED"
