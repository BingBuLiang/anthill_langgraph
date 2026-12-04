r"""P3-C：一次受准入的只读如何提交为可信的上下文增量。

这些测试固定八件事：

1. **观测即计费**：执行成功与失败都占用配额，因为预算买的是尝试；
2. **没派发就不收费**：网关抛异常、没有观测记录时释放预留；
3. **四次提交彼此独立**：观测 ≠ 证据 ≠ 关系 ≠ 需求回答；
4. **关系必须有证据**：关系的 `source_refs` 是真实 `evidence_id`，不是观测 ID；
5. **只在充分时回答**：只有评估为 `SUFFICIENT` 才把需求提交为 `RESOLVED`；
6. **上限是硬的，规划是免费的**：读取额度用完后仍有需求被延后，但已有上下文
   能回答的需求可以零读取提交；
7. **拒绝原因留痕**：规划挡下与准入挡下分别记录，便于人工复核；
8. **失败不等于不存在**：网关失败只说明“这次没读到”，不产生证据、关系或负向结论。
"""

from __future__ import annotations

from asyncio import gather
from datetime import timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from anthill.case.admission import DiscoveryAdmissionStatus, admit_discovery
from anthill.case.budget import BudgetLedger
from anthill.case.discovery import (
    DiscoveryPass,
    DiscoveryResolutionCause,
    commit_discovery,
    execute_discovery,
    run_context_discovery,
)
from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.discovery_recovery import recover_discovery
from anthill.case.discovery_state import DiscoveryAttemptStatus, discovery_action
from anthill.case.inventory import attested_inventory
from anthill.case.need_evaluation import AssessmentReason, NeedCoverage
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.presentation import render_task_initialization
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context import (
    CaseContext,
    ContextBlockReason,
    ContextNeed,
    ContextNeedKind,
    ContextNeedOrigin,
    ContextNeedStatus,
)
from anthill.contracts.discovery import (
    DiscoveryCandidate,
    DiscoveryIntent,
    DiscoveryPlan,
    DiscoveryPlanStatus,
)
from anthill.contracts.enums import (
    BudgetResource,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadScope
from anthill.contracts.relations import NetworkRelationType, RelationOrigin
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)
from anthill.network.context import initial_network_context
from anthill.network.derivation import DerivationGapReason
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


def scope(
    *devices: str, protocol_domains: frozenset[str] = frozenset({"bgp"})
) -> InvestigationScope:
    r"""Build a READY scope.

    这里的全部能力都是 BGP 能力，因此默认把 $\Pi_t$ 设为 `{"bgp"}`：规划要求
    $\operatorname{dom}(c)\cap\Pi_t\neq\varnothing$，没有已确立的协议域时任何
    协议读取都不会被选中。需要考察“协议域未确立”的用例显式传空集。
    """
    return InvestigationScope(
        scope_id=f"scope:{_CASE}:0",
        case_id=_CASE,
        revision=0,
        observation_targets=frozenset(devices),
        fault_search_targets=frozenset(devices),
        protocol_domains=protocol_domains,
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
    capabilities: CapabilityRegistry | None = None,
    permissions: ReadPermissionPolicy | None = None,
) -> GatekeepingReadGateway:
    return GatekeepingReadGateway(
        FakeReadGateway(
            responses
            if responses is not None
            else {("CE", READ_BGP_PEER_STATUS): _PEER_PAYLOAD}
        ),
        case=case,
        capabilities=capabilities or CapabilityRegistry([capability()]),
        observations=InMemoryObservationStore(),
        permissions=permissions or ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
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
    ledger = overrides.pop("ledger_", InMemoryEvidenceLedger())
    network_view = overrides.pop("network_view_", initial_network_context(_CASE))
    capabilities = overrides.pop("capabilities", CapabilityRegistry([capability()]))
    permissions = overrides.pop("permissions", ReadPermissionPolicy({READ_BGP_PEER_STATUS}))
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
        gateway=gateway(
            case=case, responses=overrides.pop("responses_", None),
            capabilities=capabilities, permissions=permissions,
        ),
        max_reads=overrides.pop("max_reads", 1),
        inventory=overrides.pop("inventory", _INVENTORY),
        query_scope=overrides.pop("query_scope", _QUERY_SCOPE),
        **overrides,
    )


async def test_a_pass_commits_evidence_relation_and_need_resolution() -> None:
    context = case_context(need())
    scope_ = scope("CE")

    passed = await run(context=context, scope=scope_)

    assert passed.reads == 1
    (execution,) = passed.executions
    assert execution.need_id == "need:1"
    assert execution.succeeded is True
    assert passed.skips == ()

    # 观测 → 证据：解释成功并写入账本。
    (increment,) = passed.increments
    assert execution.observation is not None
    assert increment.evidence_status is EvidenceReadStatus.ACQUIRED
    (evidence_ref,) = increment.evidence_refs
    assert evidence_ref.startswith(f"ev:{execution.observation.observation_id}:")

    # 证据 → 关系：邻居 → 宿主设备，来源是真实 evidence_id 而不是观测 ID。
    (relation,) = passed.network_view.relations
    assert relation.relation_type is NetworkRelationType.BGP_PEER_ON_DEVICE
    assert relation.origin is RelationOrigin.OBSERVATION_DERIVED
    assert relation.source_refs == (evidence_ref,)
    assert relation.version_anchor is not None
    assert increment.relation_refs == (relation.relation_id,)
    assert increment.added_relation_refs == (relation.relation_id,)

    # 关系 + 证据 → 回答：只有评估 SUFFICIENT 才提交 RESOLVED。
    assert increment.assessment is not None
    assert increment.assessment.coverage is NeedCoverage.SUFFICIENT
    (resolution,) = passed.resolutions
    assert resolution.need_id == "need:1"
    assert resolution.cause is DiscoveryResolutionCause.OBSERVATION
    assert resolution.resolution_refs == (evidence_ref,)
    assert passed.context.needs[0].status is ContextNeedStatus.RESOLVED
    assert passed.context.needs[0].resolution_refs == (evidence_ref,)

    # 提交不回头修改输入上下文：旧快照仍是 PENDING。
    assert context.needs[0].status is ContextNeedStatus.PENDING
    assert context.revision == 0
    # 回答一条需求不改变范围版本。
    assert scope_.revision == 0


async def test_pass_budget_is_a_hard_cap_and_leaves_the_rest_deferred() -> None:
    passed = await run(
        context=case_context(
            need("need:1", hints=("CE",), question="Which BGP peers does CE have?"),
            need("need:2", hints=("ISP",), question="Which BGP peers does ISP have?"),
            need(
                "need:3",
                hints=("ISP",),
                question="Which BGP sessions terminate on ISP?",
            ),
        ),
        task_=task("CE", "ISP"),
        scope=scope("CE", "ISP"),
        max_reads=1,
    )

    assert passed.reads == 1
    assert len(passed.executions) == 1
    # need:1 的读取只回答了 CE；ISP 的两条需求还需要新的读取，但额度已用完。
    assert passed.deferred == ("need:2", "need:3")
    # 延后不是阻塞：没有额度不等于没有合法路径。
    assert passed.skips == ()
    need_2 = passed.context.need("need:2")
    need_3 = passed.context.need("need:3")
    assert need_2 is not None and need_2.status is ContextNeedStatus.PENDING
    assert need_3 is not None and need_3.status is ContextNeedStatus.PENDING


async def test_existing_context_can_resolve_a_need_without_a_read() -> None:
    passed = await run(
        context=case_context(
            need(
                "need:1",
                kind=ContextNeedKind.OBJECT_IDENTITY,
                hints=("CE",),
                question="Which device is CE?",
            )
        )
    )

    # 设备目录已经能回答对象身份：不需要读取，也不消耗读取额度。
    assert passed.reads == 0
    assert passed.executions == ()
    assert passed.increments == ()
    (resolution,) = passed.resolutions
    assert resolution.cause is DiscoveryResolutionCause.CURRENT_CONTEXT
    assert resolution.observation_id is None
    assert resolution.resolution_refs == (_INVENTORY.source_ref,)
    assert passed.context.needs[0].status is ContextNeedStatus.RESOLVED
    assert passed.network_view.revision == 0


async def test_interpretation_failure_leaves_a_gap_not_a_fact() -> None:
    passed = await run(
        responses_={
            ("CE", READ_BGP_PEER_STATUS): FakeResponse(payload={"vrf": "default"})
        }
    )

    (increment,) = passed.increments
    assert increment.processing_error is not None
    assert increment.evidence_status is EvidenceReadStatus.ERROR
    assert increment.evidence_refs == ()
    assert increment.relation_refs == ()
    (gap,) = increment.derivation_gaps
    assert gap.reason is DerivationGapReason.NO_EVIDENCE
    assert passed.network_view.relations == ()
    assert passed.network_view.revision == 0
    assert passed.context.needs[0].status is ContextNeedStatus.ACTIVE
    assert passed.resolutions == ()


async def test_empty_peer_list_without_absence_proof_yields_no_evidence() -> None:
    empty = {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peers": [],
        "total_peers": 0,
        "displayed_peers": 0,
        "completeness": "COMPLETE",
    }

    passed = await run(responses_={("CE", READ_BGP_PEER_STATUS): empty})

    # 能力默认 `negative_proof=UNKNOWN`：空表 + 完整计数仍不足以宣称“没有邻居”。
    (increment,) = passed.increments
    assert increment.evidence_status is EvidenceReadStatus.INCOMPLETE
    assert increment.evidence_refs == ()
    assert increment.relation_refs == ()
    assert passed.network_view.relations == ()
    assert passed.context.needs[0].status is ContextNeedStatus.ACTIVE
    assert passed.resolutions == ()


async def test_empty_peer_list_with_closed_world_is_evidence_but_not_a_relation() -> None:
    empty = {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peers": [],
        "total_peers": 0,
        "displayed_peers": 0,
        "completeness": "COMPLETE",
    }
    case = CaseRecord(case_id=_CASE, task=task("CE"))
    decision, budget = admission(reads=1)
    execution = await execute_discovery(
        decision,
        gateway=gateway(
            case=case, responses={("CE", READ_BGP_PEER_STATUS): empty}
        ),
        budget=budget,
    )
    closed_world = BgpPeerStatusCapability(
        parser_version="frr/1",
        semantic_model_version="peers/1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )

    commit = commit_discovery(
        execution,
        need=need(),
        context=case_context(need()),
        network_view=initial_network_context(_CASE),
        ledger=InMemoryEvidenceLedger(),
        interpreter=ObservationInterpreter(CapabilityRegistry([closed_world])),
        inventory=_INVENTORY,
    )

    # 闭域空表可以成为“没有邻居”的证据，但“没有邻居”不是“某条逻辑关系存在”；
    # 关系视图没有负向覆盖，需求仍保持开放。
    assert commit.increment.evidence_status is EvidenceReadStatus.ACQUIRED
    assert len(commit.increment.evidence_refs) == 1
    assert commit.increment.relation_refs == ()
    assert commit.network_view.relations == ()
    assert commit.context.needs[0].status is ContextNeedStatus.PENDING
    assert commit.resolution is None


@pytest.mark.parametrize(
    ("hints", "question", "coverage", "reason"),
    [
        (
            ("CE",),
            "Which BGP peers does CE have?",
            NeedCoverage.PARTIAL,
            AssessmentReason.INCOMPLETE_COVERAGE,
        ),
        (
            ("CE", "192.0.2.2"),
            "Is 192.0.2.2 listed on CE?",
            NeedCoverage.SUFFICIENT,
            AssessmentReason.COVERED,
        ),
        (
            ("CE", "192.0.2.6"),
            "Is 192.0.2.6 listed on CE?",
            NeedCoverage.PARTIAL,
            AssessmentReason.CONTEXT_NOT_DECISIVE,
        ),
    ],
)
async def test_partial_peer_listing_only_answers_a_matching_positive_witness(
    hints: tuple[str, ...], question: str, coverage: NeedCoverage, reason: AssessmentReason
) -> None:
    partial = {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peers": [{"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"}],
        "total_peers": 5,
        "displayed_peers": 1,
        "completeness": "PARTIAL",
    }

    passed = await run(
        context=case_context(need(hints=hints, question=question)),
        responses_={("CE", READ_BGP_PEER_STATUS): partial},
    )

    (increment,) = passed.increments
    # 覆盖不完整不等于“没有看到”：已列出的邻居仍是存在性见证。
    assert increment.evidence_status is EvidenceReadStatus.INCOMPLETE
    assert len(increment.evidence_refs) == 1
    assert len(passed.network_view.relations) == 1
    assert increment.assessment is not None
    assert increment.assessment.coverage is coverage
    assert increment.assessment.reason is reason
    if coverage is NeedCoverage.SUFFICIENT:
        assert passed.context.needs[0].status is ContextNeedStatus.RESOLVED
        assert passed.resolutions[0].resolution_refs == increment.evidence_refs
    else:
        assert passed.context.needs[0].status is ContextNeedStatus.ACTIVE
        assert passed.resolutions == ()


async def test_replayed_observation_is_idempotent_but_keeps_its_provenance() -> None:
    case = CaseRecord(case_id=_CASE, task=task("CE"))
    context = case_context(need())
    ledger = InMemoryEvidenceLedger()
    view = initial_network_context(_CASE)
    decision, budget = admission(reads=1)
    execution = await execute_discovery(
        decision, gateway=gateway(case=case), budget=budget
    )

    first = commit_discovery(
        execution,
        need=need(),
        context=context,
        network_view=view,
        ledger=ledger,
        interpreter=ObservationInterpreter(CapabilityRegistry([capability()])),
        inventory=_INVENTORY,
    )
    second = commit_discovery(
        execution,
        need=need(),
        context=context,
        network_view=first.network_view,
        ledger=ledger,
        interpreter=ObservationInterpreter(CapabilityRegistry([capability()])),
        inventory=_INVENTORY,
    )

    # 同一条观测重放：证据与关系身份相同，关系不再追加，视图版本不涨。
    assert second.increment.evidence_refs == first.increment.evidence_refs
    assert second.increment.relation_refs == first.increment.relation_refs
    assert second.increment.added_relation_refs == ()
    assert second.network_view.revision == first.network_view.revision
    assert second.increment.assessment is not None
    assert second.increment.assessment.coverage is NeedCoverage.SUFFICIENT


async def test_zero_read_budget_plans_but_does_not_execute() -> None:
    passed = await run(max_reads=0)

    assert passed.reads == 0
    assert passed.executions == ()
    assert passed.deferred == ("need:1",)


async def test_zero_read_budget_still_commits_existing_context_answers() -> None:
    passed = await run(
        context=case_context(
            need(
                "need:1",
                kind=ContextNeedKind.OBJECT_IDENTITY,
                hints=("CE",),
                question="Which device is CE?",
            ),
            need("need:2", hints=("CE",), question="Which BGP peers does CE have?"),
        ),
        max_reads=0,
    )

    # 不读取设备，但目录已经能回答的对象身份需求仍然可以零成本提交。
    assert passed.reads == 0
    assert passed.deferred == ("need:2",)
    (resolution,) = passed.resolutions
    assert resolution.need_id == "need:1"
    assert resolution.cause is DiscoveryResolutionCause.CURRENT_CONTEXT
    need_1 = passed.context.need("need:1")
    need_2 = passed.context.need("need:2")
    assert need_1 is not None and need_1.status is ContextNeedStatus.RESOLVED
    assert need_2 is not None and need_2.status is ContextNeedStatus.PENDING


async def test_planning_after_the_read_budget_is_spent_still_resolves_known_answers() -> None:
    passed = await run(
        context=case_context(
            need("need:1", hints=("CE",), question="Which BGP peers does CE have?"),
            need(
                "need:2",
                kind=ContextNeedKind.OBJECT_IDENTITY,
                hints=("CE",),
                question="Which device is CE?",
            ),
        ),
        max_reads=1,
    )

    assert passed.reads == 1
    assert passed.deferred == ()
    assert [resolution.need_id for resolution in passed.resolutions] == [
        "need:1",
        "need:2",
    ]
    assert passed.resolutions[0].cause is DiscoveryResolutionCause.OBSERVATION
    assert passed.resolutions[1].cause is DiscoveryResolutionCause.CURRENT_CONTEXT


async def test_planning_gaps_are_reported_per_need() -> None:
    passed = await run(context=case_context(need(kind=ContextNeedKind.PHYSICAL_ADJACENCY)))

    (skip,) = passed.skips
    assert skip.plan_status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert skip.admission_status is None
    assert passed.reads == 0


async def test_a_declared_protocol_domain_is_required_before_reading_a_protocol_table() -> None:
    passed = await run(scope=scope("CE", protocol_domains=frozenset()))

    # 任务没有确立任何协议域：凭“某处不通”去读 BGP 邻居表就是猜协议。
    (skip,) = passed.skips
    assert skip.plan_status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert "established by the task (none)" in skip.detail
    assert "failure_stage=DOMAIN_MATCH" in skip.detail
    assert "READ_BGP_PEER_STATUS(bgp)" in skip.detail
    assert passed.reads == 0
    assert passed.executions == passed.increments == ()
    assert passed.context.needs[0].status is ContextNeedStatus.PENDING
    assert passed.context.needs[0].block_code is None
    assert passed.resolutions == ()


class UnscopedPeerCapability(BgpPeerStatusCapability):
    """A capability that lists peers but refuses to say which protocol it belongs to."""

    operation: ClassVar[str] = "READ_UNSCOPED_PEERS"
    protocol_domains: ClassVar[frozenset[str]] = frozenset()


async def test_a_capability_declaring_no_protocol_domain_cannot_prove_relevance() -> None:
    capabilities = CapabilityRegistry(
        [UnscopedPeerCapability(parser_version="test", semantic_model_version="test")]
    )
    passed = await run(
        capabilities=capabilities,
        permissions=ReadPermissionPolicy({UnscopedPeerCapability.operation}),
        responses_={
            ("CE", UnscopedPeerCapability.operation): FakeResponse(
                payload=_PEER_PAYLOAD
            )
        },
    )

    # 意图匹配上了，但“不知道自己属于哪个协议”不能作为相关性的证明。
    (skip,) = passed.skips
    assert skip.plan_status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert "established by the task (bgp)" in skip.detail
    assert "failure_stage=DOMAIN_MATCH" in skip.detail
    assert "READ_UNSCOPED_PEERS(-)" in skip.detail
    assert passed.reads == 0
    assert passed.executions == ()


class VrrpListingCapability(BgpPeerStatusCapability):
    """同一类观测（绑定枚举），但属于另一个协议域。"""

    operation: ClassVar[str] = "READ_VRRP_INSTANCES"
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"vrrp"})


async def test_the_same_observation_intent_is_not_substituted_across_protocol_domains() -> None:
    capabilities = CapabilityRegistry(
        [VrrpListingCapability(parser_version="test", semantic_model_version="test")]
    )
    permissions = ReadPermissionPolicy({VrrpListingCapability.operation})
    responses = {("CE", VrrpListingCapability.operation): _PEER_PAYLOAD}

    mismatched = await run(
        capabilities=capabilities, permissions=permissions, responses_=responses
    )
    matched = await run(
        capabilities=capabilities,
        permissions=permissions,
        responses_=responses,
        scope=scope("CE", protocol_domains=frozenset({"vrrp"})),
    )

    # 同一意图不等于同一个问题：范围只确立了 BGP 时，VRRP 读取不算回答。
    assert mismatched.reads == 0
    assert mismatched.skips[0].plan_status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert "READ_VRRP_INSTANCES(vrrp)" in mismatched.skips[0].detail
    # 一旦范围确立了该协议域，同一项能力立刻恢复可用，读取被真正派发。
    assert matched.reads == 1
    assert matched.skips == ()
    (increment,) = matched.increments
    assert increment.evidence_status is EvidenceReadStatus.ACQUIRED
    # 关系派生仍按操作逐条注册：这条能力没有对应规则，所以只留下证据。
    assert increment.relation_refs == ()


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
    assert passed.context.needs[0].block_code is ContextBlockReason.BUDGET_EXHAUSTED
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
    # 临时故障留下活跃需求和空视图，允许随后重试。
    assert network_view.relations == ()
    assert passed.network_view.relations == ()
    assert passed.network_view.revision == 0
    assert context.needs[0].status is ContextNeedStatus.PENDING
    assert passed.context.needs[0].status is ContextNeedStatus.ACTIVE
    (increment,) = passed.increments
    assert increment.evidence_status is EvidenceReadStatus.ERROR
    assert increment.evidence_refs == ()
    assert increment.relation_refs == ()
    assert increment.processing_error is None
    assert increment.assessment is not None
    assert increment.assessment.coverage is not NeedCoverage.SUFFICIENT
    assert passed.resolutions == ()


# --------------------------------------------------------------------- render


async def test_rendered_answer_shows_evidence_relations_and_resolution() -> None:
    passed = await run()

    rendered = render_task_initialization(
        task=task("CE"),
        scope=scope("CE"),
        case_context=passed.context,
        network_context=passed.network_view,
        discovery=passed,
    )

    assert (
        "context-discovery (read-only pass; 1 read(s), 1 evidence record(s), "
        "1 relation(s) added, 1 need(s) resolved):"
    ) in rendered
    assert "READ_BGP_PEER_STATUS @ CE (default/ipv4)" in rendered
    assert "charge: NETWORK_READ=1" in rendered
    assert "evidence: ACQUIRED ev:" in rendered
    assert "relations: 1 added / 1 derived" in rendered
    assert "assessment: SUFFICIENT" in rendered
    assert "resolved:" in rendered
    assert "resolved-by: ev:" in rendered
    assert "读取成功不等于需求已回答" in rendered


def test_discovery_pass_rejects_inconsistent_counters() -> None:
    with pytest.raises(ValueError, match="reads must equal"):
        DiscoveryPass(
            case_id=_CASE,
            reads=1,
            context=case_context(need()),
            network_view=initial_network_context(_CASE),
        )


@pytest.mark.parametrize(
    ("status", "expected_code", "read_count"),
    [
        (ObservationStatus.TIMED_OUT, ContextBlockReason.NO_PROGRESS, 2),
        (ObservationStatus.UNSUPPORTED, ContextBlockReason.NO_SUPPORTED_CAPABILITY, 1),
    ],
)
async def test_discovery_stops_repeating_an_unproductive_query(
    status: ObservationStatus, expected_code: ContextBlockReason, read_count: int
) -> None:
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 5})
    ledger = InMemoryEvidenceLedger()
    responses = {
        ("CE", READ_BGP_PEER_STATUS): FakeResponse(
            payload={}, status=status, error_code=status.value
        )
    }

    first = await run(budget=budget, ledger_=ledger, responses_=responses)
    assert first.scope is not None
    assert first.context.needs[0].status is ContextNeedStatus.ACTIVE
    second = await run(
        previous=first,
        context=first.context,
        network_view_=first.network_view,
        scope=first.scope,
        budget=budget,
        ledger_=ledger,
        responses_=responses,
    )
    assert second.scope is not None
    third = await run(
        previous=second,
        context=second.context,
        network_view_=second.network_view,
        scope=second.scope,
        budget=budget,
        ledger_=ledger,
        responses_=responses,
    )

    assert budget.used[BudgetResource.NETWORK_READ] == read_count
    if status is ObservationStatus.UNSUPPORTED:
        assert second.context.needs[0].status is ContextNeedStatus.ACTIVE
        assert second.context.needs[0].block_code is None
        assert second.attempts[0].stop_reason is expected_code
    else:
        assert second.context.needs[0].status is ContextNeedStatus.BLOCKED
        assert second.context.needs[0].block_code is expected_code
    assert third.context is second.context
    assert third.reads == 0
    assert third.scope is second.scope
    assert second.scope.ready
    assert not third.progress.has_progress
    assert third.progress.remaining_need_ids == ("need:1",)
    assert ledger.active_for_case(_CASE) == ()


async def test_repeated_partial_evidence_preserves_provenance_without_progress() -> None:
    ledger = InMemoryEvidenceLedger()
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    partial = {**_PEER_PAYLOAD, "completeness": "PARTIAL", "total_peers": 2}
    responses = {("CE", READ_BGP_PEER_STATUS): partial}

    first = await run(budget=budget, ledger_=ledger, responses_=responses)
    assert first.scope is not None
    second = await run(
        previous=first,
        context=first.context,
        network_view_=first.network_view,
        scope=first.scope,
        budget=budget,
        ledger_=ledger,
        responses_=responses,
    )

    assert first.progress.new_evidence_refs == first.increments[0].evidence_refs
    assert first.progress.new_relation_refs == first.increments[0].added_relation_refs
    assert second.progress.new_evidence_refs == ()
    assert second.progress.new_relation_refs == ()
    assert second.context.needs[0].block_code is ContextBlockReason.NO_PROGRESS
    assert len(ledger.active_for_case(_CASE)) == 2
    assert second.increments[0].evidence_refs != first.increments[0].evidence_refs


async def test_new_evidence_from_a_retry_keeps_the_path_open() -> None:
    ledger = InMemoryEvidenceLedger()
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    payload = {**_PEER_PAYLOAD, "completeness": "PARTIAL", "total_peers": 3}
    first = await run(
        budget=budget,
        ledger_=ledger,
        responses_={("CE", READ_BGP_PEER_STATUS): payload},
    )
    assert first.scope is not None
    peers = [*payload["peers"], {"peer": "192.0.2.6", "remote_as": 65002, "state": "Active"}]
    expanded = {**payload, "peers": peers, "displayed_peers": len(peers)}

    second = await run(
        previous=first,
        context=first.context,
        network_view_=first.network_view,
        scope=first.scope,
        budget=budget,
        ledger_=ledger,
        responses_={("CE", READ_BGP_PEER_STATUS): expanded},
    )

    assert second.context.needs[0].status is ContextNeedStatus.ACTIVE
    assert second.attempts[0].stop_reason is None
    assert second.progress.new_evidence_refs == second.increments[0].evidence_refs
    assert len(second.progress.new_relation_refs) == 1
    assert second.progress.changed_need_ids == ()


async def test_two_needs_share_the_same_query_without_a_second_charge() -> None:
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    passed = await run(
        context=case_context(
            need(),
            need("need:2", question="List CE BGP neighbors for comparison"),
        ),
        responses_={
            ("CE", READ_BGP_PEER_STATUS): FakeResponse(
                payload={}, status=ObservationStatus.TIMED_OUT, error_code="TIMEOUT"
            )
        },
        budget=budget,
        max_reads=3,
    )
    assert passed.reads == 1
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert "equivalent query already attempted" in passed.skips[0].detail
    assert passed.context.needs[1].block_code is None


class AlternativePeerCapability(BgpPeerStatusCapability):
    operation: ClassVar[str] = "ALTERNATIVE_PEER_STATUS"


@pytest.mark.parametrize("deny_first", [False, True])
async def test_discovery_uses_an_alternative_when_first_candidate_is_unavailable(
    deny_first: bool,
) -> None:
    operation = AlternativePeerCapability.operation
    capabilities = CapabilityRegistry(
        [
            AlternativePeerCapability(parser_version="test", semantic_model_version="test"),
            capability(),
        ]
    )
    permissions = ReadPermissionPolicy(
        set(capabilities.operations), {operation} if deny_first else set()
    )
    responses = {
        ("CE", operation): FakeResponse(
            payload={}, status=ObservationStatus.UNSUPPORTED, error_code="UNSUPPORTED"
        ),
        ("CE", READ_BGP_PEER_STATUS): _PEER_PAYLOAD,
    }
    ledger = InMemoryEvidenceLedger()
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 3})
    first = await run(
        budget=budget,
        ledger_=ledger,
        responses_=responses,
        capabilities=capabilities,
        permissions=permissions,
    )
    if deny_first:
        assert first.executions[0].admission.operation == READ_BGP_PEER_STATUS
        assert first.context.needs[0].status is ContextNeedStatus.RESOLVED
        assert budget.used[BudgetResource.NETWORK_READ] == 1
    else:
        assert first.scope is not None
        assert first.context.needs[0].status is ContextNeedStatus.ACTIVE
        second = await run(
            previous=first,
            context=first.context,
            network_view_=first.network_view,
            scope=first.scope,
            budget=budget,
            ledger_=ledger,
            responses_=responses,
            capabilities=capabilities,
            permissions=permissions,
        )
        assert second.executions[0].admission.operation == READ_BGP_PEER_STATUS
        assert second.context.needs[0].status is ContextNeedStatus.RESOLVED
        assert budget.used[BudgetResource.NETWORK_READ] == 2


@pytest.mark.parametrize("frontier", [frozenset(), frozenset({"CE"})])
async def test_empty_scope_is_blocked_only_after_its_paths_are_exhausted(
    frontier: frozenset[str],
) -> None:
    empty = InvestigationScope(
        scope_id=f"scope:{_CASE}:0",
        case_id=_CASE,
        revision=0,
        readiness=ScopeReadiness.DISCOVERY_REQUIRED,
        readiness_detail="no known target in scope",
        frontier_targets=frontier,
    )
    passed = await run(
        scope=empty, context=case_context(need(kind=ContextNeedKind.PHYSICAL_ADJACENCY))
    )

    assert passed.scope is not None
    assert passed.context.needs[0].block_code is None
    assert passed.reads == 0
    assert passed.scope.observation_targets == frozenset()
    assert passed.scope.readiness is ScopeReadiness.DISCOVERY_REQUIRED
    assert passed.scope.revision == 0
    assert not passed.progress.scope_changed


async def test_missing_target_produces_a_traceable_identity_need_once() -> None:
    parent = need(hints=("provider edge",))
    first = await run(context=case_context(parent))
    assert first.scope is not None
    blocked, identity = first.context.needs

    assert blocked.block_code is ContextBlockReason.MISSING_OBJECT_IDENTITY
    assert identity.kind is ContextNeedKind.OBJECT_IDENTITY
    assert identity.origin is ContextNeedOrigin.DISCOVERY
    assert identity.source_refs == (parent.need_id,)
    assert identity.related_object_hints == parent.related_object_hints
    assert first.reads == 0

    second = await run(previous=first, scope=first.scope, context=first.context)
    assert [item.need_id for item in second.context.needs] == [
        parent.need_id,
        identity.need_id,
    ]
    assert second.reads == 0


def _persistent_pass(
    path: Path, context: CaseContext, investigation: InvestigationScope, budget: BudgetLedger
) -> tuple[SQLiteDomainStore, SQLiteDiscoveryPersistence]:
    store = SQLiteDomainStore(path)
    view = initial_network_context(_CASE)
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=_CASE, task=task(*investigation.observation_targets)))
        tx.create_scope(investigation)
        tx.create_context(context)
        tx.create_network_view(_CASE)
        tx.create_budget(_CASE, "DISCOVERY", budget)
    return store, SQLiteDiscoveryPersistence(
        store, scope=investigation, context=context, network_view=view, inventory=_INVENTORY
    )


@pytest.mark.parametrize(
    "write",
    [
        "append_observation",
        "append_evidence",
        "register_relations",
        "replace_context",
        "replace_budget",
        "append_execution",
        "append_discovery_event",
        "transition_discovery_attempt",
    ],
)
async def test_discovery_commit_rolls_back_after_each_write(tmp_path, monkeypatch, write) -> None:
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    context = case_context(need())
    investigation = scope("CE")
    ledger = InMemoryEvidenceLedger()
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    original = getattr(DomainTransaction, write)

    def fail_after_write(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if write == "replace_budget" and not args[2].completed:
            return  # Let the preceding reservation commit.
        if write == "transition_discovery_attempt" and args[1] is DiscoveryAttemptStatus.RUNNING:
            return
        raise RuntimeError(write)

    monkeypatch.setattr(DomainTransaction, write, fail_after_write)
    with pytest.raises(RuntimeError, match=write):
        await run(
            context=context,
            scope=investigation,
            ledger_=ledger,
            budget=budget,
            persistence=persistence,
        )

    assert ledger.active_for_case(_CASE) == ()
    assert budget.used == budget.planned == {}
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.observations(_CASE) == ()
        assert tx.evidence(_CASE) == ()
        assert not tx.network_view(_CASE).relations
        assert tx.context(_CASE) == context
        (attempt,) = tx.discovery_attempts(_CASE)
        assert attempt.status is DiscoveryAttemptStatus.RUNNING
        revision, stored = tx.budget(_CASE, "DISCOVERY")
        assert revision == 1
        assert stored.reservations == {
            attempt.admission.reservation_key: {BudgetResource.NETWORK_READ: 1}
        }
        assert stored.used == stored.completed == {}
        assert tx.execution(_CASE, attempt.attempt_id) is None
        assert tx.discovery_events(_CASE) == ()
        assert tx.discovery_rounds(_CASE) == ()


async def test_later_attempt_rolls_back_and_keeps_first_commit(tmp_path, monkeypatch) -> None:
    first, second = (
        need(),
        need("need:2", hints=("ISP",), question="Which BGP peers does ISP have?"),
    )
    context = case_context(first, second)
    investigation = scope("CE", "ISP")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 2})
    ledger = InMemoryEvidenceLedger()
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    original_read = GatekeepingReadGateway.read
    original_append = DomainTransaction.append_discovery_event

    async def read_with_snapshot(self, request):
        # Obtaining a write lock here proves the Host doesn't keep one across a device read.
        with store.transaction() as tx:
            if request.device == "CE":
                assert tx.observations(_CASE) == ()
                assert tx.discovery_events(_CASE) == ()
            else:
                (record,) = tx.observations(_CASE)
                assert record.device == "CE"
                assert tx.context(_CASE).needs[0].status is ContextNeedStatus.RESOLVED
                assert len(tx.discovery_events(_CASE)) == 1
                assert tx.budget(_CASE, "DISCOVERY")[1].used == {BudgetResource.NETWORK_READ: 1}
        return await original_read(self, request)

    def fail_second_event(self, case_id, event):
        original_append(self, case_id, event)
        if event.request_id.endswith(second.need_id):
            raise RuntimeError("second progress event")

    monkeypatch.setattr(GatekeepingReadGateway, "read", read_with_snapshot)
    monkeypatch.setattr(DomainTransaction, "append_discovery_event", fail_second_event)
    with pytest.raises(RuntimeError, match="second progress event"):
        await run(
            task_=task("CE", "ISP"),
            context=context,
            scope=investigation,
            ledger_=ledger,
            budget=budget,
            max_reads=2,
            responses_={
                ("CE", READ_BGP_PEER_STATUS): _PEER_PAYLOAD,
                ("ISP", READ_BGP_PEER_STATUS): _PEER_PAYLOAD,
            },
            persistence=persistence,
        )

    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        (observation,) = tx.observations(_CASE)
        (evidence,) = tx.evidence(_CASE)
        (relation,) = tx.network_view(_CASE).relations
        (event,) = tx.discovery_events(_CASE)
        resolved, untouched = tx.context(_CASE).needs
        assert resolved.status is ContextNeedStatus.RESOLVED
        assert untouched == second
        assert resolved.resolution_refs == relation.source_refs == (evidence.evidence_id,)
        assert evidence.observation_id == observation.observation_id
        assert event.progress.new_evidence_refs == (evidence.evidence_id,)
        assert event.progress.new_relation_refs == (relation.relation_id,)
        assert event.progress.changed_need_ids == (first.need_id,)
        assert event.progress.remaining_need_ids == (second.need_id,)
        first_execution = tx.execution(_CASE, event.request_id)
        assert first_execution is not None and first_execution.observation == observation
        assert tx.execution(_CASE, f"discovery:{second.need_id}") is None
        revision, stored = tx.budget(_CASE, "DISCOVERY")
        assert revision == 3
        assert stored.used == budget.used
        first_attempt, second_attempt = tx.discovery_attempts(_CASE)
        assert first_attempt.status is DiscoveryAttemptStatus.COMMITTED
        assert second_attempt.status is DiscoveryAttemptStatus.RUNNING
        assert stored.reservations == {
            second_attempt.admission.reservation_key: {BudgetResource.NETWORK_READ: 1}
        }
        assert tx.discovery_rounds(_CASE) == ()
    assert ledger.active_for_case(_CASE) == (evidence,)
    assert budget.used == {BudgetResource.NETWORK_READ: 1}


async def test_recorded_timeout_commits_observation_budget_and_event(tmp_path) -> None:
    context = case_context(need())
    investigation = scope("CE")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    failure = FakeResponse(payload={}, status=ObservationStatus.TIMED_OUT, error_code="TIMEOUT")
    result = await run(
        context=context,
        scope=investigation,
        budget=budget,
        responses_={("CE", READ_BGP_PEER_STATUS): failure},
        persistence=persistence,
    )

    with store.transaction(write=False) as tx:
        (observation,) = tx.observations(_CASE)
        (event,) = tx.discovery_events(_CASE)
        assert observation.status is ObservationStatus.TIMED_OUT
        assert tx.budget(_CASE, "DISCOVERY") == (2, budget)
        assert budget.used == {BudgetResource.NETWORK_READ: 1}
        assert tx.evidence(_CASE) == ()
        assert tx.network_view(_CASE).relations == ()
        assert tx.context(_CASE) == result.context
        assert tx.context(_CASE).needs[0].status is ContextNeedStatus.ACTIVE
        assert event.progress.changed_need_ids == (context.needs[0].need_id,)
        assert tx.discovery_rounds(_CASE)[0].progress == result.progress


async def test_zero_read_round_saves_inventory_resolution(tmp_path) -> None:
    item = need(kind=ContextNeedKind.OBJECT_IDENTITY, question="Which device is CE?")
    context = case_context(item)
    investigation = scope("CE")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 0})
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    result = await run(
        context=context, scope=investigation, budget=budget, max_reads=0, persistence=persistence
    )
    with store.transaction(write=False) as tx:
        assert result.reads == 0
        assert tx.context(_CASE).needs[0].resolution_refs == (_INVENTORY.source_ref,)
        assert tx.inventory(_CASE, _INVENTORY.source_ref) == _INVENTORY
        assert tx.discovery_events(_CASE) == ()
        assert tx.discovery_rounds(_CASE)[0].progress.changed_need_ids == (item.need_id,)
        assert tx.budget(_CASE, "DISCOVERY") == (0, budget)


async def test_expired_running_attempt_is_charged_once_and_retry_has_fresh_identity(
    tmp_path, monkeypatch
) -> None:
    context = case_context(need())
    investigation = scope("CE")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 2})
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    original_commit = SQLiteDiscoveryPersistence.commit_attempt
    interrupted = []

    async def interrupt_after_gateway(self, *args, **kwargs):
        interrupted.append((args, kwargs))
        raise RuntimeError("lost process before commit")

    with monkeypatch.context() as entry:
        entry.setattr(SQLiteDiscoveryPersistence, "commit_attempt", interrupt_after_gateway)
        with pytest.raises(RuntimeError, match="lost process"):
            await run(context=context, scope=investigation, budget=budget, persistence=persistence)

    reopened = SQLiteDomainStore(store.path)
    with reopened.transaction(write=False) as tx:
        (running,) = tx.discovery_attempts(_CASE)
        assert running.status is DiscoveryAttemptStatus.RUNNING

    live = recover_discovery(reopened, _CASE, now=running.lease_expires_at - timedelta(seconds=1))
    assert live.attempts == (running,)
    with pytest.raises(ContractViolation, match="DISCOVERY_RECOVERY_REQUIRED"):
        await persistence.prepare_attempt(
            running.admission,
            query_key=interrupted[0][1]["attempt"].query_key,
            round_number=running.round_number,
            evidence_before=(),
            budget_before=budget,
        )
    recovered = recover_discovery(reopened, _CASE, now=running.lease_expires_at)
    assert recovered.attempts[0].status is DiscoveryAttemptStatus.UNCERTAIN
    assert recovered.budget.used == {BudgetResource.NETWORK_READ: 1}
    assert not recovered.budget.reservations
    assert recovered.executions == recovered.evidence == recovered.events == ()
    assert recovered.context == context
    assert recover_discovery(reopened, _CASE, now=running.lease_expires_at) == recovered
    (args, kwargs), = interrupted
    with pytest.raises(ContractViolation, match="DISCOVERY_LEASE_LOST"):
        await original_commit(persistence, *args, **kwargs)

    retry = SQLiteDiscoveryPersistence(
        reopened, scope=investigation, context=context, network_view=recovered.network_view
    )
    await run(
        context=context,
        scope=investigation,
        budget=recovered.budget,
        resumed_round=recovered.next_round,
        persistence=retry,
    )
    final = recover_discovery(reopened, _CASE)
    lost, committed = final.attempts
    assert lost.action_id == committed.action_id
    assert lost.attempt_id != committed.attempt_id
    (new_execution,) = final.executions
    assert new_execution.observation_ref != args[0].observation_ref
    assert committed.status is DiscoveryAttemptStatus.COMMITTED
    assert final.budget.used == {BudgetResource.NETWORK_READ: 2}
    assert len(final.events) == 1


async def test_committed_attempt_replay_returns_original_and_rejects_conflicts(
    tmp_path, monkeypatch
) -> None:
    context = case_context(need())
    investigation = scope("CE")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 1})
    store, persistence = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    original_commit = SQLiteDiscoveryPersistence.commit_attempt
    interrupted = []

    async def interrupt_after_commit(self, *args, **kwargs):
        committed = await original_commit(self, *args, **kwargs)
        interrupted.append((committed, args, kwargs))
        raise RuntimeError("lost response after commit")

    with monkeypatch.context() as entry:
        entry.setattr(SQLiteDiscoveryPersistence, "commit_attempt", interrupt_after_commit)
        with pytest.raises(RuntimeError, match="lost response"):
            await run(context=context, scope=investigation, budget=budget, persistence=persistence)

    reopened = SQLiteDomainStore(store.path)
    stale = SQLiteDiscoveryPersistence(
        reopened, scope=investigation, context=context, network_view=initial_network_context(_CASE)
    )
    (execution, args, kwargs), = interrupted
    query = kwargs["attempt"].query_key
    prepare_args = {
        "query_key": query,
        "round_number": 1,
        "evidence_before": (),
        "budget_before": budget,
    }
    assert await stale.prepare_attempt(execution.admission, **prepare_args) == execution
    assert await original_commit(stale, *args, **kwargs) == execution

    changed_request = execution.admission.request.model_copy(update={"args": {"peer": "192.0.2.3"}})
    changed_admission = execution.admission.model_copy(update={"request": changed_request})
    with pytest.raises(ContractViolation, match="DISCOVERY_ACTION_CONFLICT"):
        await stale.prepare_attempt(changed_admission, **prepare_args)
    with reopened.transaction() as tx:
        action = discovery_action(execution.admission, investigation, query)
        with pytest.raises(ContractViolation, match="DISCOVERY_ACTION_CONFLICT"):
            tx.register_action(action.model_copy(update={"request_fingerprint": "different"}))
    changed_observation = execution.observation.model_copy(update={"payload": {}})
    altered = execution.model_copy(update={"observation": changed_observation})
    with pytest.raises(ContractViolation, match="DISCOVERY_ATTEMPT_CONFLICT"):
        await original_commit(stale, altered, args[1], **kwargs)

    recovered = recover_discovery(reopened, _CASE)
    assert recovered.executions == (execution,)
    assert recovered.query_history == (kwargs["attempt"],)
    assert recovered.network_view.revision == 1
    assert recovered.context.revision == 1
    assert len(recovered.events) == len(recovered.evidence) == 1
    assert recovered.budget.used == {BudgetResource.NETWORK_READ: 1}
    with reopened.transaction(write=False) as tx:
        assert tx.budget(_CASE, "DISCOVERY")[0] == 2


async def test_concurrent_attempts_acquire_only_one_case_lease(tmp_path) -> None:
    context = case_context(need())
    investigation = scope("CE")
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 2})
    store, first_worker = _persistent_pass(tmp_path / "case.db", context, investigation, budget)
    second_worker = SQLiteDiscoveryPersistence(
        SQLiteDomainStore(store.path),
        scope=investigation,
        context=context,
        network_view=initial_network_context(_CASE),
    )
    first_admission, _ = admission(request_id="request:first")
    second_admission, _ = admission(request_id="request:second")
    kwargs = {
        "query_key": "same-normalized-query",
        "round_number": 1,
        "evidence_before": (),
        "budget_before": budget,
    }
    outcomes = await gather(
        first_worker.prepare_attempt(first_admission, **kwargs),
        second_worker.prepare_attempt(second_admission, **kwargs),
        return_exceptions=True,
    )
    assert outcomes.count(None) == 1
    (denied,) = (outcome for outcome in outcomes if outcome is not None)
    assert isinstance(denied, ContractViolation)
    assert "DISCOVERY_RECOVERY_REQUIRED" in str(denied)
    with store.transaction(write=False) as tx:
        (winner,) = tx.discovery_attempts(_CASE)
        assert winner.status is DiscoveryAttemptStatus.RUNNING
        assert tx.budget(_CASE, "DISCOVERY")[1].reservations == {
            winner.admission.reservation_key: {BudgetResource.NETWORK_READ: 1}
        }
        assert not tx.observations(_CASE)
