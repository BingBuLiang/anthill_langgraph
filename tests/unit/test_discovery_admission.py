r"""P3-B2：Host Admission——合法、付得起、可复现的一步，而不是“能读就发”。

这些测试固定六件事：

1. **计划说话**：没有可执行候选时准入不构造请求；
2. **不补默认值**：缺设备身份、缺操作参数、缺查询作用域一律拒绝，且不占额度；
3. **空足迹不是万能钥匙**：足迹外与未授权目标分别报不同状态，处理方式不同；
4. **授权先于付费**：被拒绝的准入不预留任何预算；
5. **付得起才执行**：预留失败给出 `BUDGET_EXHAUSTED`，而不是抛账本异常；
6. **同一请求不重复付费**：已提交的预留键复用被翻译成 `ALREADY_REQUESTED`。
"""

from __future__ import annotations

import pytest

from anthill.case.admission import (
    DiscoveryAdmissionStatus,
    admit_discovery,
    build_discovery_request,
    reservation_key,
)
from anthill.case.budget import BudgetLedger
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import DiagnosisGoal, ReportedSymptom, TaskContract
from anthill.contracts.discovery import (
    DiscoveryCandidate,
    DiscoveryIntent,
    DiscoveryPlan,
    DiscoveryPlanStatus,
)
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope, ScopeReadiness
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)

_CASE = "case:admission"
_QUERY_SCOPE = ReadScope(vrf="default", afi_safi="ipv4")


class _RejectingCapability(BgpPeerStatusCapability):
    r"""Schema 永远拒绝的能力：用于验证“请求不合法”不会被当成“查询失败”。"""

    def validate_request(self, request) -> None:
        raise ContractViolation("schema rejects every request")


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
    ready = bool(devices)
    return InvestigationScope(
        scope_id=f"scope:{_CASE}:0",
        case_id=_CASE,
        revision=0,
        observation_targets=frozenset(devices),
        fault_search_targets=frozenset(devices),
        readiness=ScopeReadiness.READY if ready else ScopeReadiness.DISCOVERY_REQUIRED,
        readiness_detail="" if ready else "no observation target was derived yet",
    )


def candidate(
    *,
    operation: str = READ_BGP_PEER_STATUS,
    device: str | None = "CE",
    bound: dict[str, str] | None = None,
    unbound: tuple[str, ...] = (),
) -> DiscoveryCandidate:
    return DiscoveryCandidate(
        operation=operation,
        intent=DiscoveryIntent.LOGICAL_BINDING_LISTING,
        target_device=device,
        bound_parameters=bound or {},
        unbound_parameters=unbound,
    )


def plan(
    *candidates: DiscoveryCandidate, status: DiscoveryPlanStatus | None = None
) -> DiscoveryPlan:
    if status is None:
        status = (
            DiscoveryPlanStatus.OPTIONS_AVAILABLE
            if any(item.actionable for item in candidates)
            else DiscoveryPlanStatus.NO_SUPPORTED_CAPABILITY
        )
    return DiscoveryPlan(
        need_id="need:1",
        case_id=_CASE,
        status=status,
        candidates=candidates,
        detail="planned by a test",
    )


def budget(reads: int = 2) -> BudgetLedger:
    return BudgetLedger({BudgetResource.NETWORK_READ: reads})


def admit(
    planned: DiscoveryPlan,
    *,
    scope_: InvestigationScope | None = None,
    task_: TaskContract | None = None,
    capabilities: CapabilityRegistry | None = None,
    permissions: ReadPermissionPolicy | None = None,
    budget_: BudgetLedger | None = None,
    request_id: str = "req-1",
    query_scope: ReadScope | None = _QUERY_SCOPE,
):
    return admit_discovery(
        planned,
        scope=scope_ if scope_ is not None else scope("CE"),
        task=task_ if task_ is not None else task("CE"),
        capabilities=capabilities or CapabilityRegistry([capability()]),
        permissions=permissions
        or ReadPermissionPolicy({READ_BGP_PEER_STATUS}),
        budget=budget_ if budget_ is not None else budget(),
        request_id=request_id,
        query_scope=query_scope,
    )


# -------------------------------------------------------------------- admitted


def test_admitted_candidate_becomes_an_explicit_request_with_a_reservation() -> None:
    ledger = budget()

    decision = admit(plan(candidate()), budget_=ledger)

    assert decision.status is DiscoveryAdmissionStatus.ADMITTED
    assert decision.admitted is True
    request = decision.request
    assert request is not None
    assert request.device == "CE"
    assert request.operation == READ_BGP_PEER_STATUS
    assert request.args == {}
    assert request.scope == _QUERY_SCOPE
    assert decision.reserved == {BudgetResource.NETWORK_READ: 1}
    # 预留不是消耗：可用额度下降，已用额度不变。
    assert ledger.available(BudgetResource.NETWORK_READ) == 1
    assert ledger.used == {}


def test_device_parameter_is_promoted_not_duplicated_into_args() -> None:
    decision = admit(plan(candidate(bound={"device": "CE"})))

    assert decision.request is not None
    assert decision.request.device == "CE"
    assert decision.request.args == {}


# -------------------------------------------------------------------- refusals


def test_plan_without_actionable_candidate_never_builds_a_request() -> None:
    planned = plan(
        candidate(device=None, unbound=("device",)),
        status=DiscoveryPlanStatus.MISSING_OBJECT_IDENTITY,
    )
    ledger = budget()

    decision = admit(planned, budget_=ledger)

    assert decision.status is DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE
    assert decision.request is None
    assert ledger.reservations == {}
    assert "MISSING_OBJECT_IDENTITY" in decision.detail


def test_already_answered_need_is_not_turned_into_a_read() -> None:
    planned = plan(status=DiscoveryPlanStatus.ALREADY_ANSWERED)

    decision = admit(planned)

    # 已答的需求要提交解析，不需要再花一次网络读取。
    assert decision.status is DiscoveryAdmissionStatus.NO_ACTIONABLE_CANDIDATE
    assert "ALREADY_ANSWERED" in decision.detail


def test_missing_query_scope_is_a_host_gap_not_a_device_default() -> None:
    ledger = budget()

    decision = admit(plan(candidate()), query_scope=None, budget_=ledger)

    assert decision.status is DiscoveryAdmissionStatus.MISSING_QUERY_SCOPE
    assert decision.request is None
    assert ledger.reservations == {}


def test_empty_footprint_cannot_bypass_device_read_authorization() -> None:
    ledger = budget()

    decision = admit(plan(candidate()), scope_=scope(), budget_=ledger)

    # 设备可读、操作已注册，但空足迹仍然拿不到设备级读权限。
    assert decision.status is DiscoveryAdmissionStatus.OUT_OF_SCOPE_TARGET
    assert decision.request is None
    assert ledger.reservations == {}


def test_unreadable_device_is_reported_as_unauthorized() -> None:
    ledger = budget()

    decision = admit(plan(candidate()), task_=task("ISP"), budget_=ledger)

    assert decision.status is DiscoveryAdmissionStatus.UNAUTHORIZED_TARGET
    assert ledger.reservations == {}


def test_explicitly_denied_operation_is_reported_as_unauthorized() -> None:
    ledger = budget()
    permissions = ReadPermissionPolicy(
        {READ_BGP_PEER_STATUS}, denied_operations={READ_BGP_PEER_STATUS}
    )

    decision = admit(plan(candidate()), permissions=permissions, budget_=ledger)

    # 规划只看设备维度，操作级显式拒绝只能在准入层生效。
    assert decision.status is DiscoveryAdmissionStatus.UNAUTHORIZED_TARGET
    assert ledger.reservations == {}


def test_unregistered_operation_is_not_a_transient_failure() -> None:
    decision = admit(plan(candidate(operation="READ_UNKNOWN_PEERS")))

    assert decision.status is DiscoveryAdmissionStatus.UNSUPPORTED_OPERATION
    assert decision.request is None


def test_schema_rejection_is_reported_before_any_reservation() -> None:
    ledger = budget()
    capabilities = CapabilityRegistry(
        [_RejectingCapability(parser_version="frr/1", semantic_model_version="peers/1")]
    )

    decision = admit(plan(candidate()), capabilities=capabilities, budget_=ledger)

    assert decision.status is DiscoveryAdmissionStatus.INVALID_REQUEST
    assert ledger.reservations == {}


# ---------------------------------------------------------------------- budget


def test_unaffordable_read_is_refused_without_budget_exception() -> None:
    decision = admit(plan(candidate()), budget_=BudgetLedger({}))

    assert decision.status is DiscoveryAdmissionStatus.BUDGET_EXHAUSTED
    assert decision.request is None
    assert "READ_BGP_PEER_STATUS" in decision.detail


def test_reusing_a_committed_request_id_is_not_a_second_read() -> None:
    ledger = budget()
    key = reservation_key(_CASE, "req-1")
    ledger.reserve(key, {BudgetResource.NETWORK_READ: 1})
    ledger.commit(key, {BudgetResource.NETWORK_READ: 1})

    decision = admit(plan(candidate()), budget_=ledger, request_id="req-1")

    assert decision.status is DiscoveryAdmissionStatus.ALREADY_REQUESTED
    assert ledger.used == {BudgetResource.NETWORK_READ: 1}
    assert ledger.reservations == {}


def test_two_admissions_with_different_request_ids_reserve_separately() -> None:
    ledger = budget()

    first = admit(plan(candidate()), budget_=ledger, request_id="req-1")
    second = admit(plan(candidate()), budget_=ledger, request_id="req-2")

    assert first.admitted and second.admitted
    assert first.reservation_key != second.reservation_key
    assert ledger.available(BudgetResource.NETWORK_READ) == 0


# ----------------------------------------------------------------- contract edges


def test_plan_from_another_case_is_a_wiring_error() -> None:
    foreign = scope("CE").model_copy(update={"case_id": "case:other"})

    with pytest.raises(ContractViolation, match="SCOPE_CASE_MISMATCH"):
        admit(plan(candidate()), scope_=foreign)


def test_request_builder_refuses_to_invent_a_device_or_a_parameter() -> None:
    with pytest.raises(ContractViolation, match="no target device"):
        build_discovery_request(
            candidate(device=None),
            case_id=_CASE,
            request_id="req-1",
            query_scope=_QUERY_SCOPE,
        )
    with pytest.raises(ContractViolation, match="missing parameters"):
        build_discovery_request(
            candidate(bound={"device": "CE"}, unbound=("peer",)),
            case_id=_CASE,
            request_id="req-1",
            query_scope=_QUERY_SCOPE,
        )
