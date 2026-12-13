from anthill.workbench.views import ContextPack, ContextPackFocus, EpistemicStateSummary

_RTR = "rtr-1"


def test_context_pack_carries_empty_epistemic_state_by_default() -> None:
    """构造方未注入时，ContextPack.epistemic_state 必须为零投影而非缺失。"""
    from anthill.host.budget import BudgetLedger
    from anthill.workbench.context_pack import build_context_pack
    from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
    from anthill.evidence.epochs import ContextEpochs
    from anthill.host.resources import BudgetResource
    from anthill.host.scopes import InvestigationScope
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.capabilities import CapabilityRegistry
    from anthill.topology.pool import TopologyPool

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
