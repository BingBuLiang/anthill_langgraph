"""The persistent hypothesis track and its bounded typed view."""

from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.cognition import Hypothesis
from anthill.contracts.context_pack import ContextPack, ContextPackFocus, EpistemicStateSummary

_RTR = "rtr-1"


def test_empty_state_has_no_hypotheses():
    state = EpistemicState(case_id="case:p1")
    assert state.summary().hypotheses == state.hypothesis_refs == ()


def test_hypothesis_history_changes_mechanism_version_only_for_substantive_changes():
    state = EpistemicState(case_id="case:p1")
    initial = Hypothesis(
        ref="hyp:import", mechanism="Policy rejects the route", rationale="The route is missing.",
        fault_targets=(_RTR,),
    )
    state.record_hypothesis(initial, revision=1)
    state.record_hypothesis(initial, revision=2)
    state.record_hypothesis(initial.model_copy(update={"evidence_assessment": "PROVISIONAL"}), revision=3)
    current = state.hypothesis(initial.ref)
    assert current.mechanism_version == 1 and current.revision == 3
    state.record_hypothesis(current.hypothesis.model_copy(update={"fault_targets": ("rtr-2",)}), revision=4)
    [summary] = state.summary().hypotheses
    assert summary.mechanism_version == 2 and summary.revisions == (1, 3, 4)
    assert EpistemicStateSummary.model_validate_json(state.summary().model_dump_json()) == state.summary()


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
    from anthill.network.context import TopologyPool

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
        network_view=TopologyPool(case_id=case.case_id),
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
