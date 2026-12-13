r"""P2-2：观测来源（Provenance 发起者/操作者）由可信网关绑定，Agent 不可自述伪造。

**为什么不能拿 Agent 填的值当来源**

`ReadRequest.initiator` 是请求方（规划器/L4）的自我声明，**不可信**。真正会落档
`ObservationRecord.initiator` / `EvidenceRecord.initiator` 的是**可信网关在其构造点
绑定**的 Host/Runtime 身份；`executor` 是实际执行回显的适配器身份。网关归档前会
覆盖请求或适配器携带的任何同名值，因此智能体无法伪造“是谁发起的读”。

**安全边界（本组用例钉住）**

- 网关绑定的 `initiator` 覆盖请求里填的、以及适配器回显里带的同名值；
- `executor` 取自适配器身份（`identity` 或类名），不是 Agent 提供；
- 没有给可信 `initiator` 时 `None`（未知），显式标记而不是猜；
- 失败观测（超时等）同样被盖上可信来源；
- `initiator` 是组件身份，不含凭据，不参与权限判定（权限在绑定前已由策略完成）。
"""

from datetime import UTC, datetime

import pytest

from anthill.host.permissions import ReadPermissionPolicy
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.status import (
    CoverageCompleteness,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.network.reads import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    BgpRouteCapability,
    CapabilityRegistry,
)
from anthill.network.gateway import GatekeepingReadGateway

TIME = datetime(2026, 11, 21, tzinfo=UTC)


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "operation": READ_BGP_ROUTE,
                "device": "CE",
                "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                "args": {"prefix": "192.0.2.0/24"},
            }
            | updates
        )
    )


def route_payload(*, present: bool = False) -> dict:
    return {
        "scope": {
            "device": "CE",
            "vrf": "default",
            "afi_safi": "ipv4",
            "table": "loc_rib",
            "prefix": "192.0.2.0/24",
        },
        "routes": [{"prefix": "192.0.2.0/24"}] if present else [],
        "completeness": CoverageCompleteness.COMPLETE,
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


class _ForgingAdapter:
    r"""一个试图伪造来源的适配器：既没有 `identity`，回显里还带错误的同名值。"""

    def __init__(self) -> None:
        self._inner = FakeReadGateway({("CE", READ_BGP_ROUTE): route_payload(present=True)})

    async def read(self, request: ReadRequest) -> ObservationRecord:
        record = await self._inner.read(request)
        # 适配器（或更早的某层）尝试给自己标上不实身份。
        return record.model_copy(
            deep=True,
            update={"initiator": "adapter-claimed", "executor": "adapter-claimed-executor"},
        )


class _NamedAdapter(_ForgingAdapter):
    @property
    def identity(self) -> str:
        return "containerlab:test-lab"


def _registry() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


def _case() -> CaseRecord:
    return CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="Where is the route?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )


def _gateway(adapter, *, initiator: str | None):
    registry = _registry()
    return GatekeepingReadGateway(
        adapter,
        case=_case(),
        capabilities=registry,
        observations=InMemoryObservationStore(),
        # 测试显式声明“本用例允许全部已注册能力”；生产装配必须传任务契约白名单。
        permissions=ReadPermissionPolicy(set(registry.operations)),
        initiator=initiator,
    )


async def test_gateway_binds_host_initiator_over_forged_values() -> None:
    """可信网关注入的 `initiator` 覆盖请求与适配器里的伪造值；executor 取适配器类名。"""
    gateway = _gateway(_ForgingAdapter(), initiator="host:unit")

    observation = await gateway.read(route_request(initiator="agent-claimed"))

    assert observation.initiator == "host:unit"
    assert observation.executor == "_ForgingAdapter"


async def test_gateway_binds_executor_from_adapter_identity() -> None:
    """适配器声明 `identity` 时，`executor` 取该身份而不是类名。"""
    gateway = _gateway(_NamedAdapter(), initiator="host:unit")

    observation = await gateway.read(route_request())

    assert observation.initiator == "host:unit"
    assert observation.executor == "containerlab:test-lab"


async def test_unknown_initiator_is_marked_none_not_guessed() -> None:
    """没有给可信 `initiator` 时，归档为 `None`（未知），不去猜一个假身份。"""
    gateway = _gateway(_ForgingAdapter(), initiator=None)

    observation = await gateway.read(route_request())

    assert observation.initiator is None
    assert observation.executor == "_ForgingAdapter"


async def test_failure_observations_also_get_trusted_provenance() -> None:
    """四周失败分支（此处为超时）生成的观测同样盖上可信来源。"""
    class _TimeoutAdapter:
        async def read(self, request: ReadRequest) -> ObservationRecord:
            raise TimeoutError("simulated timeout")

    gateway = _gateway(_TimeoutAdapter(), initiator="host:unit")

    observation = await gateway.read(route_request())

    assert observation.status is ObservationStatus.TIMED_OUT
    assert observation.error_code == "TIMEOUT"
    assert observation.initiator == "host:unit"
    assert observation.executor == "_TimeoutAdapter"


@pytest.mark.parametrize("initiator", ("host:discovery", "diagnosis.general", "host:verifier"))
async def test_interpreter_propagates_provenance_into_evidence(initiator: str) -> None:
    """`EvidenceRecord` 不发明来源，而是原样继承来源观测里已绑定的可信值。"""
    adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): route_payload(present=True)})
    gateway = _gateway(adapter, initiator=initiator)

    observation = await gateway.read(route_request())
    (record,) = ObservationInterpreter(_registry()).interpret_result(
        route_request(), observation
    ).records

    assert record.initiator == initiator
    assert record.fact["present"] is True
    assert record.coverage.completeness.value == "COMPLETE"
    assert record.executor == "FakeReadGateway"
    # 同一次观测派生的多条证据共享同一来源（1:1 时至少继承过来）。
    assert record.observation_id == observation.observation_id


def test_legacy_records_without_provenance_are_allowed_and_unknown() -> None:
    """字段引入前的历史记录反序列化后 `initiator` / `executor` 为 `None`，不重算。"""
    observation = ObservationRecord(
        observation_id="obs:legacy:1",
        request_id="req:1",
        case_id="case-1",
        device="CE",
        operation=READ_BGP_ROUTE,
        status=ObservationStatus.SUCCEEDED,
        collected_at=TIME,
    )
    assert observation.initiator is None
    assert observation.executor is None
