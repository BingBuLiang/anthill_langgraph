from anthill.workbench.views import ContextPack, ContextPackFocus

_RTR = "rtr-1"


def test_context_pack_does_not_synthesize_empty_knowledge_or_inventory() -> None:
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
    assert not set(pack.model_dump()).intersection({
        "epistemic_state", "cognition_graph", "prior_verification_reports",
        "question", "inventory_devices", "omitted_inventory_devices", "device_platforms",
        "device_capabilities", "authorized_investigation", "evidence_access_options",
        "read_feedback", "evidence_lineage",
    })
    assert pack.task_constraints.readable_devices == (_RTR,)
    assert pack.diagnosis_goal == case.task.goal
    assert ContextPack.model_validate_json(pack.model_dump_json()) == pack
