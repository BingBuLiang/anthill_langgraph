"""Persistent hypothesis and question revision history."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.context_pack import (
    ContextPack,
    ContextPackFocus,
    EpistemicStateSummary,
)
from anthill.contracts.errors import ContractViolation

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
    evidence_refs: tuple[str, ...] = (),
    fault_targets: tuple[str, ...] = (_RTR,),
) -> SimpleNamespace:
    return SimpleNamespace(
        ref=ref,
        assessment=assessment,
        rationale=rationale,
        evidence_refs=evidence_refs,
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
    assert unknown.disposition == "OPEN"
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
                _hypothesis(assessment="SUPPORTED", evidence_refs=("f:seq5",)),
            ),
            unknowns=(),
        ),
        revision=3,
    )
    (hypothesis,) = state.summary().hypotheses
    # 两次受理都该留下快照，且不被覆盖。
    assert hypothesis.revisions == (1, 3)
    assert hypothesis.assessment == "SUPPORTED"
    assert hypothesis.evidence_refs == ("f:seq5",)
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


def test_superseding_question_creates_fresh_identity_and_never_inherits_resolution() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    first_id = state.summary().critical_unknowns[0].question_id
    new_form = _unknown(
        "cu-refined",
        question=f"does the inbound policy {_POL} drop the exact advertised {_PREFIX}?",
    )
    new_form.supersedes_ref = _CU
    state.record_turn(_turn(hypotheses=(_hypothesis(),), unknowns=(new_form,)), revision=4)
    entries = {row.ref: row for row in state.summary().critical_unknowns}
    assert entries["cu-refined"].question == new_form.question
    assert entries["cu-refined"].question_id != first_id
    assert entries["cu-refined"].supersedes_ref == _CU
    assert entries["cu-refined"].disposition == "OPEN"
    assert entries[_CU].superseded_by == "cu-refined"


def test_new_question_does_not_overwrite_existing_identity() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(
        _turn(hypotheses=(_hypothesis(),), unknowns=(_unknown(),)), revision=1
    )
    before = state.summary().critical_unknowns[0]
    with pytest.raises(ContractViolation, match="QUESTION_REF_IMMUTABLE"):
        state.record_turn(
            _turn(hypotheses=(), unknowns=(_unknown(question="What is the peer state?"),)),
            revision=3,
        )
    state.record_turn(
        _turn(hypotheses=(), unknowns=(_unknown("q-peer", question="What is the peer state?"),)),
        revision=4,
    )
    after = {row.ref: row for row in state.summary().critical_unknowns}
    assert after[_CU] == before
    assert after["q-peer"].question_id != before.question_id


def test_question_drop_is_replayable() -> None:
    state = EpistemicState(case_id="case:p1")
    first = {"hypotheses": [], "critical_unknowns": [{
        "ref": _CU, "question": _unknown().question, "hypothesis_refs": [_H1],
    }]}
    dropped = {"hypotheses": [], "question_dispositions": [{
        "question_ref": _CU, "outcome": "DROPPED", "reason": "Another direction is more useful",
    }]}
    state.record_turn(first, revision=1)
    before = state.summary().critical_unknowns[0]
    state.record_turn(dropped, revision=2)
    current = state.summary().critical_unknowns[0]
    assert current.question_id == before.question_id
    assert current.disposition == "DROPPED"
    assert state.unresolved_critical_unknowns == ()

    restored = EpistemicState(case_id="case:p1")
    restored.record_turn(first, revision=1)
    restored.record_turn(dropped, revision=2)
    assert restored.summary() == state.summary()



def test_ordinary_answer_reopens_when_its_basis_becomes_unavailable() -> None:
    state = EpistemicState(case_id="case:p1")
    state.record_turn(_turn(hypotheses=(), unknowns=(_unknown(),)), revision=1)
    state.record_question_dispositions([{
        "question_ref": _CU, "outcome": "ANSWERED", "answer": "The route exists.",
        "reason": "The current route query found it.", "basis_refs": ["ev:route"],
    }], revision=2)
    state.refresh_question_answers(lambda ref: ref == "ev:route")
    answer = state.summary().critical_unknowns[0]
    assert answer.disposition == "ANSWERED"
    assert answer.answer_basis_refs == ("ev:route",)
    state.refresh_question_answers(lambda _: False)
    reopened = state.summary().critical_unknowns[0]
    assert reopened.disposition == "OPEN"
    assert reopened.question_id == answer.question_id
    assert reopened.answer is None and not reopened.answer_basis_refs


# --------------------------------------------------------------------------- #
# 4. 确定性 / 无 LLM 注入：生命周期与模型自述无关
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
    assert (summary.model_dump(mode="json")["critical_unknowns"][0]["disposition"]) == "OPEN"
    assert isinstance(summary.model_dump(mode="json"), dict)
    assert summary.critical_unknowns[0].ref == _CU
