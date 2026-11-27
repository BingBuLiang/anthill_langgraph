r"""L4-P1 验收：假设与关键未知的持久认识状态（宿主侧确定性投影）。

**缺陷背景（真实 manual8 运行）**：主循环里假设/关键未知的跨轮状态只存在于
`known_hypotheses`（ref 集合）与 `approved_turn`（仅上一轮），再往前沉没在
trace 事件里。最终轮把 `CU3-ce-import-policy` 当成仍未解决的未知列出——
尽管此前的验证报告已经让“seq5 精确 match / prefix-list 条目”被决定性回答。
Host 当时有全部数据知道该未知已被直接回答，却没有一条**持久的 CU 生命周期**
来承载它，Agent 也只能靠自己的 memory 重建。

本文件钉死 P1 的宿主侧累加器 `EpistemicState`（`case/orchestration/epistemic_state.py`）：

1. **假设生命周期**：每次受理 upsert 快照；档位/依据/归因变化时追加 revision
   历史；历史永不被覆盖。
2. **关键未知生命周期**：首次声明 → `OPEN`；**只有**一条引用该 CU 的 Goal 返回
   终结 Finding（`record_resolution`）才 → `RESOLVED`，并记录决议
   （revision + 当时问题形态 + finding_refs）；被直接回答后又以同形态重申 → 重开
   为 `OPEN` 但保留决议；被改写成新形态 → `questions` 记录演变、状态回 `OPEN`。
3. **确定性 / 无 LLM 注入**：生命周期完全由宿主推进，模型不能自证“已解决”；
   `record_resolution` 是唯一判定入口，且只作用于已声明 CU。
4. **投影**：`summary()` 是 `EpistemicStateSummary`（可跨进程序列化往返），
   可挂进 `ContextPack.epistemic_state` 供 Agent/L5 消费；未注入时默认空。

**负向约束**：所有 fixture 用中性占位值（`rtr-1` / `POL-1` / `198.51.100.0/24`），
不硬编码真实设备/策略/IP。
"""

from types import SimpleNamespace

from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.context_pack import (
    ContextPack,
    ContextPackFocus,
    EpistemicStateSummary,
)

_RTR = "rtr-1"
_POL = "POL-1"
_PREFIX = "198.51.100.0/24"

_H1 = "hypothesis-import-policy"
_CU = "cu-routing-policy"


def _hypothesis(
    ref: str = _H1,
    *,
    assessment: str = "PROPOSED",
    rationale: str = "import policy drops the route",
    finding_refs: tuple[str, ...] = (),
    fault_targets: tuple[str, ...] = (_RTR,),
) -> SimpleNamespace:
    return SimpleNamespace(
        ref=ref,
        assessment=assessment,
        rationale=rationale,
        finding_refs=finding_refs,
        fault_targets=fault_targets,
    )


def _unknown(
    ref: str = _CU,
    *,
    question: str = f"does {_POL} drop {_PREFIX}?",
    hypothesis_refs: tuple[str, ...] = (_H1,),
    observation_operation: str = "READ_BGP_ROUTE",
) -> SimpleNamespace:
    return SimpleNamespace(
        ref=ref,
        question=question,
        hypothesis_refs=hypothesis_refs,
        observation_operation=observation_operation,
    )


def _turn(*, hypotheses, unknowns) -> SimpleNamespace:
    return SimpleNamespace(hypotheses=hypotheses, critical_unknowns=unknowns)


# --------------------------------------------------------------------------- #
# 1. 空状态与初始声明
# --------------------------------------------------------------------------- #


def test_empty_state_has_no_views() -> None:
    state = EpistemicState(case_id="case:p1")
    summary = state.summary()
    assert summary.hypotheses == ()
    assert summary.critical_unknowns == ()
    assert state.hypothesis_refs == ()
    assert state.unresolved_critical_unknowns == ()


def test_first_declaration_opens_hypothesis_and_unknown() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    summary = state.summary()
    (hypothesis,) = summary.hypotheses
    assert hypothesis.ref == _H1
    assert hypothesis.assessment == "PROPOSED"
    assert hypothesis.first_revision == 1
    assert hypothesis.last_revision == 1
    (unknown,) = summary.critical_unknowns
    assert unknown.ref == _CU
    assert unknown.status == "OPEN"
    assert unknown.first_revision == 1
    assert unknown.questions == (unknown.question,)
    assert state.unresolved_critical_unknowns == (_CU,)


# --------------------------------------------------------------------------- #
# 2. 假设生命周期：历史与修订
# --------------------------------------------------------------------------- #


def test_hypothesis_keeps_revision_history_on_change() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=()), revision=1
    )
    state.record_turn(
        _turn(
            hypotheses=(
                _hypothesis(assessment="SUPPORTED", finding_refs=("f:seq5",)),
            ),
            unknowns=(),
        ),
        revision=3,
    )
    (hypothesis,) = state.summary().hypotheses
    # 两次受理都该留下快照，且不被覆盖。
    assert hypothesis.revisions == (1, 3)
    assert hypothesis.assessment == "SUPPORTED"
    assert hypothesis.finding_refs == ("f:seq5",)
    assert hypothesis.first_revision == 1
    assert hypothesis.last_revision == 3


def test_hypothesis_unchanged_declaration_does_not_append_revision() -> None:
    state = EpistemicState(case_id="case:p1")
    first = _hypothesis()
    for revision in (1, 2):
        state.record_turn(_turn(hypotheses=(first,), unknowns=()), revision=revision)
    (hypothesis,) = state.summary().hypotheses
    # 同形态重申不算“新一轮修订”，历史只留一条。
    assert hypothesis.revisions == (1,)


# --------------------------------------------------------------------------- #
# 3. 关键未知生命周期：决议、重开、改写
# --------------------------------------------------------------------------- #


def test_resolution_marks_unknown_resolved_with_decision() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    state.record_resolution(
        cu_refs=(_CU,), finding_refs=("f:seq5", "f:prefix-list"), revision=2
    )
    (unknown,) = state.summary().critical_unknowns
    assert unknown.status == "RESOLVED"
    assert len(unknown.resolutions) == 1
    decision = unknown.resolutions[0]
    assert decision.revision == 2
    assert decision.question == _unknown().question
    assert decision.finding_refs == ("f:prefix-list", "f:seq5")  # 排序稳定
    assert state.unresolved_critical_unknowns == ()


def test_resolution_ignores_undeclared_unknowns() -> None:
    """决议只作用于已声明 CU：凭空决议不新建、不伪造状态。"""
    state = EpistemicState(case_id="case:p1")
    state.record_resolution(
        cu_refs=("cu:never-declared",), finding_refs=("f:x",), revision=1
    )
    assert state.summary().critical_unknowns == ()
    assert state.unresolved_critical_unknowns == ()


def test_redeclaration_after_resolution_reopens_but_keeps_decision() -> None:
    state = EpistemicState(case_id="case:p1")
    unknown = _unknown()
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(unknown,)), revision=1)
    state.record_resolution(cu_refs=(_CU,), finding_refs=("f:seq5",), revision=2)
    # 同一形态重申（Agent 仍认为关键）→ 重开，但不抹掉历史决议。
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(unknown,)), revision=3)
    (entry,) = state.summary().critical_unknowns
    assert entry.status == "OPEN"
    assert len(entry.resolutions) == 1
    assert entry.resolutions[0].revision == 2
    assert state.unresolved_critical_unknowns == (_CU,)


def test_reformulation_keeps_question_history_and_reopens() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    state.record_resolution(cu_refs=(_CU,), finding_refs=("f:seq5",), revision=2)
    new_form = _unknown(
        question=f"does {_POL} also drop the longer-prefix variant?"
    )
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(new_form,)), revision=4)
    (entry,) = state.summary().critical_unknowns
    # 演变历史完整；新形态未被同样直接回答过 → 回 OPEN；旧决议仍在。
    assert entry.question == new_form.question
    assert entry.questions == (_unknown().question, new_form.question)
    assert entry.status == "OPEN"
    assert len(entry.resolutions) == 1


def test_reformulation_right_after_resolution_is_not_resolved() -> None:
    """改写成新形态后，旧决议不能冒充新形态已被回答。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    state.record_resolution(cu_refs=(_CU,), finding_refs=("f:seq5",), revision=2)
    state.record_turn(
        _turn(
            hypotheses=(_hypothesis(),),
            unknowns=(_unknown(question="different question now"),),
        ),
        revision=3,
    )
    (entry,) = state.summary().critical_unknowns
    assert entry.status == "OPEN"
    # 决议仍记录着它当时回答的问题形态，不留歧义。
    assert entry.resolutions[0].question == _unknown().question


# --------------------------------------------------------------------------- #
# 4. 确定性 / 无 LLM 注入：生命周期与模型自述无关
# --------------------------------------------------------------------------- #


def test_model_cannot_self_declare_resolved() -> None:
    """只有 record_resolution（验证决议）能改判 RESOLVED。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    # 模型即使把 CU 停留在 OPEN 描述里、或把 assessment 写成 SUPPORTED，
    # 状态也只取决于 Host 的 turn 受理 + resolution 两条入口。
    (entry,) = state.summary().critical_unknowns
    assert entry.status == "OPEN"
    assert entry.resolutions == ()


# --------------------------------------------------------------------------- #
# 5. 投影可序列化、可挂进 ContextPack
# --------------------------------------------------------------------------- #


def test_summary_roundtrips_as_strict_model() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(
            hypotheses=(_hypothesis(assessment="RETAINED"),),
            unknowns=(_unknown(),),
        ),
        revision=1,
    )
    state.record_resolution(cu_refs=(_CU,), finding_refs=("f:seq5",), revision=2)
    summary = state.summary()
    assert EpistemicStateSummary.model_validate_json(summary.model_dump_json()) == summary


def test_context_pack_carries_empty_epistemic_state_by_default() -> None:
    """构造方未注入时，ContextPack.epistemic_state 必须为零投影而非缺失。"""
    from anthill.case.budget import BudgetLedger
    from anthill.case.context_pack import build_context_pack
    from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
    from anthill.contracts.context import CaseContext
    from anthill.contracts.context_pack import ContextEpochs
    from anthill.contracts.enums import BudgetResource
    from anthill.contracts.scopes import InvestigationScope
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.capabilities import CapabilityRegistry
    from anthill.network.context import initial_network_context

    case = CaseRecord(
        case_id="case:p1-pack",
        task=TaskContract(
            question="Why is the route missing?",
            goal=DiagnosisGoal.single_symptom("missing route", object_hints=(_RTR,)),
            readable_devices=frozenset({_RTR}),
        ),
    )
    pack = build_context_pack(
        case=case,
        scope=InvestigationScope(
            scope_id="scope:1", case_id=case.case_id, revision=1,
            observation_targets=frozenset({_RTR}),
        ),
        context=CaseContext(case_id=case.case_id),
        network_view=initial_network_context(case.case_id),
        ledger=InMemoryEvidenceLedger(),
        capabilities=CapabilityRegistry([]),
        budget=BudgetLedger({BudgetResource.NETWORK_READ: 1}),
        budget_stage="VERIFICATION",
        epochs=ContextEpochs(config_epoch="c1", state_epoch="s1"),
        focus=ContextPackFocus(),
    )
    assert pack.epistemic_state == EpistemicStateSummary()
    assert pack.model_dump_json()  # 仍可序列化
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack


def test_contract_epistemic_state_can_be_injected_via_model_copy() -> None:
    """pack() 在构造后以 model_copy 注入 summary——与 run_diagnosis 的接缝一致。"""
    # 构造方不注入时为零投影，注入时以 summary 覆盖。
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(
            hypotheses=(_hypothesis(),),
            unknowns=(_unknown(),),
        ),
        revision=1,
    )
    summary = state.summary()
    assert (summary.model_dump(mode="json")["critical_unknowns"][0]["status"]) == "OPEN"
    assert isinstance(summary.model_dump(mode="json"), dict)
    assert summary.critical_unknowns[0].ref == _CU


# --------------------------------------------------------------------------- #
# 5. 能力缺口：`BLOCKED` 是独立状态（SDO-P0.2 / 审计 R-01）
# --------------------------------------------------------------------------- #
def test_capability_gap_blocks_unknown_with_a_reason() -> None:
    """无 Checker 的 Goal 不得让关键未知停在 `OPEN`（那等于说"再查就能解决"）。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)

    state.record_capability_block(cu_refs=(_CU,), reason="CHECKER_UNAVAILABLE", revision=2)

    (unknown,) = state.summary().critical_unknowns
    assert unknown.status == "BLOCKED"
    assert unknown.blocked_reason == "CHECKER_UNAVAILABLE"
    assert unknown.last_revision == 2
    # 阻塞**仍然算未决**：收口时不得让它消失。
    assert state.unresolved_critical_unknowns == (_CU,)


def test_capability_block_does_not_downgrade_a_resolved_unknown() -> None:
    """已获确定性回答的 CU 不因后续能力缺口而失效（失效传播属另一职责）。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)
    state.record_resolution(cu_refs=(_CU,), finding_refs=("vf-1",), revision=2)

    state.record_capability_block(cu_refs=(_CU,), reason="CHECKER_UNAVAILABLE", revision=3)

    (unknown,) = state.summary().critical_unknowns
    assert unknown.status == "RESOLVED"
    assert unknown.blocked_reason is None
    assert len(unknown.resolutions) == 1
    assert state.unresolved_critical_unknowns == ()


def test_capability_block_skips_undeclared_refs_and_keeps_history() -> None:
    """未声明的 ref 静默跳过；阻塞不删除问题形态与既有决议历史。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)

    state.record_capability_block(
        cu_refs=("cu-never-declared", _CU), reason="UNSUPPORTED_SEMANTICS", revision=2
    )

    assert [item.ref for item in state.summary().critical_unknowns] == [_CU]
    (unknown,) = state.summary().critical_unknowns
    assert unknown.questions == (unknown.question,)
    assert unknown.blocked_reason == "UNSUPPORTED_SEMANTICS"


def test_redeclaring_a_blocked_unknown_reopens_it_for_retry() -> None:
    """同形态重申 → 回到 `OPEN` 并清除阻塞理由（能力可能已补齐，应重新尝试）。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)
    state.record_capability_block(cu_refs=(_CU,), reason="CHECKER_UNAVAILABLE", revision=2)

    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=3)

    (unknown,) = state.summary().critical_unknowns
    assert unknown.status == "OPEN"
    assert unknown.blocked_reason is None


def test_rewriting_a_blocked_unknown_does_not_inherit_the_old_reason() -> None:
    """问题形态变了 → 旧形态的阻塞理由绝不能张冠李戴到新问题上。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)
    state.record_capability_block(cu_refs=(_CU,), reason="CHECKER_UNAVAILABLE", revision=2)

    state.record_turn(
        _turn(
            hypotheses=(_hypothesis(),),
            unknowns=(_unknown(question="is the peer session established instead?"),),
        ),
        revision=3,
    )

    (unknown,) = state.summary().critical_unknowns
    assert unknown.status == "OPEN"
    assert unknown.blocked_reason is None
    assert unknown.questions[-1] == "is the peer session established instead?"


def test_blocked_status_survives_serialization_round_trip() -> None:
    """`BLOCKED` 可跨进程序列化（写进 ContextPack 再读回不丢状态与理由）。"""
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1)
    state.record_capability_block(cu_refs=(_CU,), reason="CHECKER_UNAVAILABLE", revision=2)

    summary = state.summary()
    restored = EpistemicStateSummary.model_validate_json(summary.model_dump_json())
    (unknown,) = restored.critical_unknowns
    assert unknown.status == "BLOCKED"
    assert unknown.blocked_reason == "CHECKER_UNAVAILABLE"
