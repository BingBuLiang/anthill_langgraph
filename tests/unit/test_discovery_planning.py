r"""P3-A2：从需求到发现方向的匹配，不猜参数、不越过授权。

这些测试固定五件事：

1. **先问是否已被回答**：已能回答的需求不产生任何候选；
2. **能力声明说话**：没有声明可发现性的能力（如 `READ_BGP_ROUTE`）不会被用来发现；
3. **缺参数不猜**：设备身份取不到就留缺口，`peer` 之类参数一律不补默认值；
4. **空范围不放开**：`DISCOVERY_REQUIRED` 不会变成“可以读任何设备”；
5. **规划只读**：不改需求状态，也不改范围版本。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, ClassVar

import pytest
from pydantic import Field

from anthill.case.discovery_planning import plan_context_discovery
from anthill.case.inventory import AttestedInventory, attested_inventory
from anthill.contracts.base import StrictModel
from anthill.contracts.case import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.context import ContextNeed, ContextNeedKind
from anthill.contracts.discovery import DiscoveryIntent, DiscoveryPlan, DiscoveryPlanStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import (
    BgpPeerStatusCapability,
    BgpRouteCapability,
    CapabilityReadResult,
    CapabilityRegistry,
    FactSummary,
    ReadCapability,
)
from anthill.network.context import initial_network_context

_CASE = "case:discovery"


class _Enumerated(StrictModel):
    """假能力的结果 Schema；规划从不解释载荷，这里只需要一个合法形状。"""

    entries: list[str] = Field(default_factory=list)


class _DiscoveryCapability:
    r"""只声明“能枚举”，不实现真实读取的测试能力。

    `discovery_intents` 是唯一让规划层识别它的依据；`required_parameters` 决定
    哪些参数必须补齐。
    """

    operation: ClassVar[str] = "READ_FAKE_INVENTORY"
    response_model: ClassVar[type[StrictModel]] = _Enumerated
    evidence_kind: ClassVar[str] = "fake"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.OBJECT_INVENTORY}
    )
    # 规划要求能力声明的协议域与范围已确立的协议域相交；这里的假能力都是 BGP 场景。
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"bgp"})
    required_parameters: ClassVar[tuple[str, ...]] = ("device",)
    parser_version = "fake/1"
    semantic_model_version = None

    def validate_request(self, request: ReadRequest) -> None:
        if request.operation != self.operation:
            raise ContractViolation("wrong operation")

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        raise NotImplementedError("planning never interprets payloads")

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        # 规划测试不产生证据；摘要接口保持最小实现，避免把展示知识塞回 Case 层。
        return FactSummary()


class _AdjacencyCapability(_DiscoveryCapability):
    operation: ClassVar[str] = "READ_FAKE_NEIGHBORS"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.ADJACENCY_LISTING}
    )


class _PeerCapability(_DiscoveryCapability):
    operation: ClassVar[str] = "READ_FAKE_PEERS"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.LOGICAL_BINDING_LISTING}
    )
    required_parameters: ClassVar[tuple[str, ...]] = ("device", "peer")


class _ParameterlessPeerCapability(_DiscoveryCapability):
    r"""不要求任何操作参数的能力：设备身份因此只能靠 `target_device` 体现。"""

    operation: ClassVar[str] = "READ_FAKE_PEER_TABLE"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.LOGICAL_BINDING_LISTING}
    )
    required_parameters: ClassVar[tuple[str, ...]] = ()


def _task(*readable: str) -> TaskContract:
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


def _scope(
    *devices: str, protocol_domains: frozenset[str] = frozenset({"bgp"})
) -> InvestigationScope:
    # 空足迹是合法的 DISCOVERY_REQUIRED 状态：还不能做设备级调查，但 Case 没失败。
    ready = bool(devices)
    return InvestigationScope(
        scope_id=f"scope:{_CASE}:0",
        case_id=_CASE,
        revision=0,
        observation_targets=frozenset(devices),
        fault_search_targets=frozenset(devices),
        # 这些用例的主题都是 BGP：范围必须先确立协议域，能力才可能被选中。
        protocol_domains=protocol_domains,
        readiness=ScopeReadiness.READY if ready else ScopeReadiness.DISCOVERY_REQUIRED,
        readiness_detail="" if ready else "no observation target was derived yet",
    )


def _need(
    kind: ContextNeedKind, hints: tuple[str, ...] = ("CE",)
) -> ContextNeed:
    return ContextNeed(
        need_id="need:1",
        case_id=_CASE,
        kind=kind,
        question="Which context answers this question?",
        purpose="decide the next investigation step",
        related_object_hints=hints,
        related_symptom_indices=(0,),
    )


def _inventory() -> AttestedInventory:
    return attested_inventory(lab_name="lab", devices={"CE", "ISP"})


def _plan(
    need: ContextNeed,
    *,
    scope: InvestigationScope,
    task: TaskContract,
    capabilities: tuple[ReadCapability, ...] = (_DiscoveryCapability(),),
    inventory: AttestedInventory | None = None,
) -> DiscoveryPlan:
    return plan_context_discovery(
        need,
        network_view=initial_network_context(_CASE),
        ledger=InMemoryEvidenceLedger(),
        scope=scope,
        task=task,
        capabilities=CapabilityRegistry(capabilities),
        inventory=inventory,
    )


# ---------------------------------------------------------- nothing to discover


def test_need_already_answered_produces_no_discovery() -> None:
    plan = _plan(
        _need(ContextNeedKind.OBJECT_IDENTITY),
        scope=_scope("CE"),
        task=_task("CE"),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.ALREADY_ANSWERED
    assert plan.candidates == ()


def test_need_without_deterministic_criterion_has_no_discovery_path() -> None:
    plan = _plan(
        _need(ContextNeedKind.INTENT_CLARIFICATION, hints=()),
        scope=_scope("CE"),
        task=_task("CE"),
    )

    assert plan.status is DiscoveryPlanStatus.NO_DETERMINISTIC_NEED
    assert plan.candidates == ()


def test_capability_that_cannot_discover_is_never_offered() -> None:
    route_capability = BgpRouteCapability(
        parser_version="bgp/1", semantic_model_version="bgp/1"
    )

    plan = _plan(
        _need(ContextNeedKind.PHYSICAL_ADJACENCY),
        scope=_scope("CE"),
        task=_task("CE"),
        capabilities=(route_capability,),
    )

    # READ_BGP_ROUTE 需要精确前缀，是检验工具而不是发现工具。
    assert route_capability.discovery_intents == frozenset()
    assert plan.status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert plan.candidates == ()
    # 阶段一：连声明对应观察意图的能力都没有。
    assert "failure_stage=INTENT_MATCH" in plan.detail
    assert "ADJACENCY_LISTING" in plan.detail


def test_config_dependency_remains_open_without_reference_listing() -> None:
    plan = _plan(
        _need(ContextNeedKind.CONFIG_DEPENDENCY),
        scope=_scope("CE"),
        task=_task("CE"),
    )
    assert plan.status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert plan.candidates == ()
    assert "Scoping can cite authorized configuration Evidence" in plan.detail


def test_a_matching_intent_without_the_protocol_domain_is_a_different_stage() -> None:
    r"""有意图匹配的能力、但协议域不符：同一状态码，不同的下一步。"""
    plan = _plan(
        _need(ContextNeedKind.LOGICAL_RELATION, hints=("CE",)),
        scope=_scope("CE", protocol_domains=frozenset()),
        task=_task("CE"),
        capabilities=(_PeerCapability(),),
    )

    assert plan.status is DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
    assert plan.candidates == ()
    # 阶段二：意图匹配，缺的是覆盖该协议域的能力 / 先确立协议域。
    assert "failure_stage=DOMAIN_MATCH" in plan.detail
    assert "LOGICAL_BINDING_LISTING" in plan.detail
    assert "READ_FAKE_PEERS(bgp)" in plan.detail
    assert "established by the task (none)" in plan.detail


# --------------------------------------------------------------- parameter gaps


def test_unknown_target_device_is_a_gap_not_a_guess() -> None:
    plan = _plan(
        _need(ContextNeedKind.OBJECT_IDENTITY, hints=("SERVER",)),
        scope=_scope("CE", "ISP"),
        task=_task("CE", "ISP"),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY
    (candidate,) = plan.candidates
    assert candidate.target_device is None
    assert candidate.unbound_parameters == ("device",)
    assert plan.actionable == ()
    assert plan.next_action is None


def test_peer_parameter_is_never_filled_from_the_context() -> None:
    plan = _plan(
        _need(ContextNeedKind.LOGICAL_RELATION),
        scope=_scope("CE"),
        task=_task("CE"),
        capabilities=(_PeerCapability(),),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.MISSING_PARAMETERS
    (candidate,) = plan.candidates
    # 设备能从目录确认，邻居地址不能——后者必须来自观测或配置。
    assert candidate.bound_parameters == {"device": "CE"}
    assert candidate.unbound_parameters == ("peer",)
    assert plan.actionable == ()


# ---------------------------------------------------------------- admission


def test_empty_scope_cannot_bypass_device_read_authorization() -> None:
    plan = _plan(
        _need(ContextNeedKind.PHYSICAL_ADJACENCY),
        scope=_scope(),
        task=_task("CE"),
        capabilities=(_AdjacencyCapability(),),
        inventory=_inventory(),
    )

    # 空足迹只说明需要发现，不说明可以读任何设备。
    assert plan.status is DiscoveryPlanStatus.OUT_OF_SCOPE_TARGET
    assert plan.actionable == ()
    assert "scope revision" in plan.detail


def test_target_outside_readable_authorization_is_reported_as_unauthorized() -> None:
    plan = _plan(
        _need(ContextNeedKind.PHYSICAL_ADJACENCY),
        scope=_scope("CE"),
        task=_task("ISP"),
        capabilities=(_AdjacencyCapability(),),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.UNAUTHORIZED_TARGET
    assert plan.actionable == ()


def test_admissible_candidate_carries_the_bound_device() -> None:
    plan = _plan(
        _need(ContextNeedKind.PHYSICAL_ADJACENCY),
        scope=_scope("CE"),
        task=_task("CE"),
        capabilities=(_AdjacencyCapability(),),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE
    action = plan.next_action
    assert action is not None
    assert action.operation == "READ_FAKE_NEIGHBORS"
    assert action.intent is DiscoveryIntent.ADJACENCY_LISTING
    assert action.bound_parameters == {"device": "CE"}
    assert action.unbound_parameters == ()


def test_parameterless_capability_still_needs_a_device_identity() -> None:
    plan = _plan(
        _need(ContextNeedKind.LOGICAL_RELATION, hints=("SERVER",)),
        scope=_scope("CE", "ISP"),
        task=_task("CE", "ISP"),
        capabilities=(_ParameterlessPeerCapability(),),
        inventory=_inventory(),
    )

    # 没有操作参数不等于可以执行：没有确定的目标设备，请求根本发不出去。
    assert plan.status is DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY
    (candidate,) = plan.candidates
    assert candidate.target_device is None
    assert candidate.actionable is False
    assert plan.actionable == ()


def test_real_peer_capability_is_offered_with_only_the_device_bound() -> None:
    plan = _plan(
        _need(ContextNeedKind.LOGICAL_RELATION),
        scope=_scope("CE"),
        task=_task("CE"),
        capabilities=(
            BgpPeerStatusCapability(parser_version="frr/1", semantic_model_version="peers/1"),
        ),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE
    action = plan.next_action
    assert action is not None
    assert action.operation == "READ_BGP_PEER_STATUS"
    assert action.target_device == "CE"
    assert action.bound_parameters == {}
    assert action.unbound_parameters == ()


# ---------------------------------------------------------------- read-only


def test_planning_does_not_touch_the_need_or_the_scope() -> None:
    need = _need(ContextNeedKind.PHYSICAL_ADJACENCY)
    scope = _scope("CE")

    plan = _plan(
        need,
        scope=scope,
        task=_task("CE"),
        capabilities=(_AdjacencyCapability(),),
        inventory=_inventory(),
    )

    assert plan.status is DiscoveryPlanStatus.OPTIONS_AVAILABLE
    assert need.status.value == "PENDING"
    assert need.revision == 0
    assert scope.revision == 0
    assert scope.observation_targets == frozenset({"CE"})


def test_plan_rejects_a_scope_from_another_case() -> None:
    foreign = _scope("CE").model_copy(update={"case_id": "case:other"})

    with pytest.raises(ContractViolation, match="SCOPE_CASE_MISMATCH"):
        _plan(
            _need(ContextNeedKind.PHYSICAL_ADJACENCY),
            scope=foreign,
            task=_task("CE"),
            capabilities=(_AdjacencyCapability(),),
            inventory=_inventory(),
        )


def test_multiple_known_devices_require_target_selection_not_identity_discovery() -> None:
    plan = _plan(
        _need(ContextNeedKind.LOGICAL_RELATION, hints=("ISP", "CE")),
        scope=_scope("CE", "ISP"),
        task=_task("CE", "ISP"),
        capabilities=(_ParameterlessPeerCapability(),),
        inventory=_inventory(),
    )
    assert plan.status is DiscoveryPlanStatus.MISSING_PARAMETERS
    assert plan.next_action is None
    assert plan.detail.endswith("CE, ISP")
