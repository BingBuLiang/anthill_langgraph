r"""P3-B3：一次受准入的只读，和一轮有上限的发现。

这些测试固定六件事：

1. **观测即计费**：执行成功与失败都占用配额，因为预算买的是尝试；
2. **没派发就不收费**：网关抛异常、没有观测记录时释放预留；
3. **观测不是结论**：读到邻居不等于关系视图变化，也不等于需求被回答；
4. **上限是硬的**：超出本轮读取上限的需求记 `deferred`，不预占额度也不判 `BLOCKED`；
5. **拒绝原因留痕**：规划挡下与准入挡下分别记录，便于人工复核；
6. **失败不等于不存在**：网关失败只说明“这次没读到”，关系视图与需求状态都不动。
"""

from __future__ import annotations

import pytest

from anthill.case.admission import DiscoveryAdmissionStatus, admit_discovery
from anthill.case.budget import BudgetLedger
from anthill.case.discovery import (
    DiscoveryPass,
    execute_discovery,
    run_context_discovery,
)
from anthill.case.inventory import attested_inventory
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.presentation import render_task_initialization
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind, ContextNeedStatus
from anthill.contracts.discovery import (
    DiscoveryCandidate,
    DiscoveryIntent,
    DiscoveryPlan,
    DiscoveryPlanStatus,
)
from anthill.contracts.enums import BudgetResource, ObservationStatus
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.context import initial_network_context
from anthill.network.gateway import GatekeepingReadGateway

_CASE = "case:runtime"
_QUERY_SCOPE = ReadScope(vrf="default", afi_safi="ipv4")

_INVENTORY = attested_inventory(lab_name="lab", devices={"CE", "ISP"})

_PEER_PAYLOAD = {
    "vrf": "default",
    "afi_safi": "ipv4-unicast",
    "router_id": "192.0.2.1",
    "local_as": 65000,
    "peers": [{"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"}],
    "total_peers": 1,
    "displayed_peers": 1,
    "completeness": "COMPLETE",
}


def capability() -> BgpPeerStatusCapability:
    return BgpPeerStatusCapability(parser_version="frr/1", semantic_model_version="peers/1")


def task(*readable: str) -> TaskContract:
    return TaskContract(
        question="Which BGP peers does CE have?",
        goal=DiagnosisGoal(
            symptoms=(
                ReportedSymptom(
                    symptom_id="symptom-1",
                    description="CE sees no BGP routes from its provider",
                ),
            )
        ),
        readable_devices=frozenset(readable),
    )


def scope(*devices: str) -> InvestigationScope:
    return InvestigationScope(
        scope_id=f"scope:{_CASE}:0",
        case_id=_CASE,
        revision=0,
        observation_targets=frozenset(devices),
        fault_search_targets=frozenset(devices),
        readiness=ScopeReadiness.READY,
    )


def need(
    need_id: str = "need:1",
    kind: ContextNeedKind = ContextNeedKind.LOGICAL_RELATION,
    hints: tuple[str, ...] = ("CE",),
    question: str = "Which BGP peers does CE have?",
) -> ContextNeed:
    return ContextNeed(
        need_id=need_id,
        case_id=_CASE,
        kind=kind,
        question=question,
        purpose="decide whether the session to the provider exists",
        related_object_hints=hints,
        related_symptom_indices=(0,),
    )


def case_context(*needs: ContextNeed) -> CaseContext:
    return CaseContext(case_id=_CASE, revision=0, needs=needs)


def gateway(
    *,
    case: CaseRecord,
    responses=None,
) -> GatekeepingReadGateway:
    return GatekeepingReadGateway(
        FakeReadGateway(
            responses
            if responses is not None
            else {("CE", READ_BGP_PEER_STATUS): _PEER_PAYLOAD}
        ),
        case=case,
        capabilities=CapabilityRegistry([capability()]),
        observations=InMemoryObservationStore(),
        permissions=ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
    )


def admission(reads: int = 1, *, request_id: str = "req-1"):
    plan = DiscoveryPlan(
        need_id="need:1",
        case_id=_CASE,
        status=DiscoveryPlanStatus.OPTIONS_AVAILABLE,
        candidates=(
            DiscoveryCandidate(
                operation=READ_BGP_PEER_STATUS,
                intent=DiscoveryIntent.LOGICAL_BINDING_LISTING,
                target_device="CE",
            ),
        ),
    )
    ledger = BudgetLedger({BudgetResource.NETWORK_READ: reads})
    return (
        admit_discovery(
            plan,
            scope=scope("CE"),
            task=task("CE"),
            capabilities=CapabilityRegistry([capability()]),
            permissions=ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
            budget=ledger,
            request_id=request_id,
            query_scope=_QUERY_SCOPE,
        ),
        ledger,
    )


# ------------------------------------------------------------------- execution


async def test_execution_records_the_observation_and_charges_the_attempt() -> None:
    decision, ledger = admission(reads=2)

    execution = await execute_discovery(
        decision, gateway=gateway(case=CaseRecord(case_id=_CASE, task=task("CE"))), budget=ledger
    )

    assert execution.succeeded is True
    assert execution.observation is not None
    assert execution.observation.status is ObservationStatus.SUCCEEDED
    assert execution.observation.operation == READ_BGP_PEER_STATUS
    assert execution.committed == {BudgetResource.NETWORK_READ: 1}
    assert ledger.used == {BudgetResource.NETWORK_READ: 1}
    assert ledger.reservations == {}


async def test_a_failed_read_is_still_charged() -> None:
    decision, ledger = admission(reads=2)
    failing = {
        ("CE", READ_BGP_PEER_STATUS): FakeResponse(
            payload={}, status=ObservationStatus.TIMED_OUT, error_code="TIMEOUT"
        )
    }

    execution = await execute_discovery(
        decision,
        gateway=gateway(case=CaseRecord(case_id=_CASE, task=task("CE")), responses=failing),
        budget=ledger,
    )

    # 预算买的是“尝试”：超时也是一次真实的网络动作，不能免费重试。
    assert execution.succeeded is False
    assert execution.observation is not None
    assert execution.observation.error_code == "TIMEOUT"
    assert ledger.used == {BudgetResource.NETWORK_READ: 1}


async def test_an_undispatched_read_releases_its_reservation() -> None:
    decision, ledger = admission(reads=1)

    class _Exploding:
        async def read(self, request):
            raise RuntimeError("transport exploded")

    with pytest.raises(RuntimeError):
        await execute_discovery(decision, gateway=_Exploding(), budget=ledger)

    # 没有任何观测记录 → 这不是一次尝试，不能收费。
    assert ledger.used == {}
    assert ledger.reservations == {}
    assert ledger.released


async def test_refused_admission_is_recorded_without_a_read() -> None:
    plan = DiscoveryPlan(
        need_id="need:1",
        case_id=_CASE,
        status=DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY,
        detail="no registered capability",
    )
    ledger = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    decision = admit_discovery(
        plan,
        scope=scope("CE"),
        task=task("CE"),
        capabilities=CapabilityRegistry([capability()]),
        permissions=ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
        budget=ledger,
        request_id="req-1",
        query_scope=_QUERY_SCOPE,
    )

    execution = await execute_discovery(
        decision, gateway=gateway(case=CaseRecord(case_id=_CASE, task=task("CE"))), budget=ledger
    )

    assert decision.status is DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE
    assert execution.observation is None
    assert execution.committed == {}


# ------------------------------------------------------------------------ pass


def run(**overrides):
    case = CaseRecord(case_id=_CASE, task=overrides.pop("task_", task("CE")))
    context = overrides.pop("context", case_context(need()))
    ledger = InMemoryEvidenceLedger()
    network_view = initial_network_context(_CASE)
    capabilities = CapabilityRegistry([capability()])
    permissions = ReadPermissionPolicy({READ_BGP_PEER_STATUS})
    budget = overrides.pop("budget", BudgetLedger({BudgetResource.NETWORK_READ: 2}))
    return run_context_discovery(
        case=case,
        scope=overrides.pop("scope", scope("CE")),
        context=context,
        network_view=network_view,
        ledger=ledger,
        capabilities=capabilities,
        permissions=permissions,
        budget=budget,
        gateway=gateway(case=case),
        max_reads=overrides.pop("max_reads", 1),
        inventory=overrides.pop("inventory", _INVENTORY),
        query_scope=overrides.pop("query_scope", _QUERY_SCOPE),
        **overrides,
    )


async def test_a_pass_executes_one_legal_read_and_leaves_the_need_open() -> None:
    context = case_context(need())

    passed = await run(context=context)

    assert passed.reads == 1
    (execution,) = passed.executions
    assert execution.need_id == "need:1"
    assert execution.succeeded is True
    assert passed.skips == ()
    # 观测只是观测：需求状态与关系视图都不因一次读取而改变。
    assert context.needs[0].status is ContextNeedStatus.PENDING
    assert context.needs[0].revision == 0


async def test_pass_budget_is_a_hard_cap_and_leaves_the_rest_deferred() -> None:
    passed = await run(
        context=case_context(
            need("need:1", question="Which BGP peers does CE have?"),
            need("need:2", question="Which BGP peers does PE have?"),
            need(
                "need:3",
                kind=ContextNeedKind.OBJECT_IDENTITY,
                question="Which device is CE?",
            ),
        ),
        max_reads=1,
    )

    assert passed.reads == 1
    assert len(passed.executions) == 1
    assert passed.deferred == ("need:2", "need:3")
    # 延后不是阻塞：没有额度不等于没有合法路径。
    assert passed.skips == ()


async def test_zero_read_budget_plans_but_does_not_execute() -> None:
    passed = await run(max_reads=0)

    assert passed.reads == 0
    assert passed.executions == ()
    assert passed.deferred == ("need:1",)


async def test_planning_gaps_are_reported_per_need() -> None:
    passed = await run(context=case_context(need(kind=ContextNeedKind.PHYSICAL_ADJACENCY)))

    (skip,) = passed.skips
    assert skip.plan_status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert skip.admission_status is None
    assert passed.reads == 0


async def test_admission_gaps_are_reported_separately_from_planning_gaps() -> None:
    passed = await run(query_scope=None, budget=BudgetLedger({BudgetResource.NETWORK_READ: 1}))

    (skip,) = passed.skips
    assert skip.plan_status is DiscoveryPlanStatus.OPTIONS_AVAILABLE
    assert skip.admission_status is DiscoveryAdmissionStatus.MISSING_QUERY_SCOPE
    assert passed.reads == 0


async def test_exhausted_budget_is_reported_without_reading_the_device() -> None:
    passed = await run(budget=BudgetLedger({}))

    (skip,) = passed.skips
    assert skip.admission_status is DiscoveryAdmissionStatus.BUDGET_EXHAUSTED
    assert passed.reads == 0


async def test_gateway_failure_does_not_change_the_network_view() -> None:
    case = CaseRecord(case_id=_CASE, task=task("CE"))
    context = case_context(need())
    network_view = initial_network_context(_CASE)

    passed = await run_context_discovery(
        case=case,
        scope=scope("CE"),
        context=context,
        network_view=network_view,
        ledger=InMemoryEvidenceLedger(),
        capabilities=CapabilityRegistry([capability()]),
        permissions=ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
        budget=BudgetLedger({BudgetResource.NETWORK_READ: 1}),
        gateway=gateway(
            case=case,
            responses={
                ("CE", READ_BGP_PEER_STATUS): FakeResponse(
                    payload={}, status=ObservationStatus.FAILED, error_code="ADAPTER_ERROR"
                )
            },
        ),
        max_reads=1,
        inventory=_INVENTORY,
        query_scope=_QUERY_SCOPE,
    )

    assert passed.reads == 1
    assert passed.executions[0].succeeded is False
    # 读取失败不是“没有邻居”：视图与需求都保持原样。
    assert network_view.relations == ()
    assert context.needs[0].status is ContextNeedStatus.PENDING


# --------------------------------------------------------------------- render


async def test_rendered_answer_shows_observations_not_conclusions() -> None:
    passed = await run()

    rendered = render_task_initialization(
        task=task("CE"),
        scope=scope("CE"), case_context=case_context(need()), discovery=passed
    )

    assert "context-discovery (read-only pass; 1 read(s)" in rendered
    assert "READ_BGP_PEER_STATUS @ CE (default/ipv4)" in rendered
    assert "charge: NETWORK_READ=1" in rendered
    assert "no context increment" in rendered


def test_discovery_pass_rejects_inconsistent_counters() -> None:
    with pytest.raises(ValueError, match="reads must equal"):
        DiscoveryPass(case_id=_CASE, reads=1)
