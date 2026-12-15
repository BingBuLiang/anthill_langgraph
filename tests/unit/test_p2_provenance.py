"""Trusted identities are bound only at the execution boundary."""

from datetime import UTC, datetime
from functools import partial

import pytest

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.observations import (
    InMemoryObservationStore,
    ObservationRecord,
    ObservationStatus,
)
from anthill.host.permissions import ReadPermissionPolicy
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.cli_policy import FRR_READ_POLICY
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.reads import ReadRequest

TIME = datetime.now(UTC)


def cli_request(**kwargs):
    return ReadRequest(
        case_id="case-1", request_id="route-1", device="CE", command="show version", **kwargs
    )


@pytest.mark.parametrize("field", ["proposer", "initiator", "executor"])
def test_request_rejects_claimed_identity(field):
    with pytest.raises(ValueError):
        cli_request(**{field: "claimed"})


class _ForgingAdapter:
    """没有 identity；回显里还试图自带伪造来源值。"""

    def __init__(self) -> None:
        self._inner = FakeReadGateway({("CE", "show version"): {}})
        self.calls = 0

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls += 1
        record = await self._inner.read(request)
        return record.model_copy(
            deep=True,
            update={"initiator": "adapter-claimed", "executor": "adapter-claimed-executor"},
        )


class _TimeoutAdapter:
    def __init__(self) -> None:
        self.calls = 0

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls += 1
        raise TimeoutError("simulated timeout")


class _NamedAdapter(_ForgingAdapter):
    identity = "fixture:network"


def _gateway(adapter, *, initiator="host:unit", permissions=None):
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="Route missing?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices={"CE"},
            allowed_operations={"READ_CLI"},
        ),
    )
    return GatekeepingReadGateway(
        adapter,
        case_id=case.case_id,
        initiator=initiator,
        observations=InMemoryObservationStore(),
        cli_policy=FRR_READ_POLICY,
        device_platforms={"CE": "frr"},
        authorize=partial(
            (permissions or ReadPermissionPolicy.for_task(case.task)).check, case.task
        ),
    )


async def test_gateway_binds_host_initiator_over_forged_values() -> None:
    """可信网关注入的 `initiator` 覆盖请求与适配器里的伪造值；executor 取适配器类名。"""
    gateway = _gateway(_ForgingAdapter(), initiator="host:unit")

    observation = await gateway.read(cli_request())

    assert observation.initiator == "host:unit"
    assert observation.executor == "_ForgingAdapter"


async def test_gateway_binds_executor_from_adapter_identity() -> None:
    """适配器声明 `identity` 时，`executor` 取该身份而不是类名。"""
    gateway = _gateway(_NamedAdapter(), initiator="host:unit")

    observation = await gateway.read(cli_request())

    assert observation.initiator == "host:unit"
    assert observation.executor == "fixture:network"


async def test_unknown_initiator_is_marked_none_not_guessed() -> None:
    """没有给可信 `initiator` 时，归档为 `None`（未知），不去猜一个假身份。"""
    gateway = _gateway(_ForgingAdapter(), initiator=None)

    observation = await gateway.read(cli_request())

    assert observation.initiator is None
    assert observation.executor == "_ForgingAdapter"


async def test_failure_observations_also_get_trusted_provenance() -> None:
    """四周失败分支（此处为超时）生成的观测同样盖上可信来源。"""

    class _TimeoutAdapter:
        async def read(self, request: ReadRequest) -> ObservationRecord:
            raise TimeoutError("simulated timeout")

    gateway = _gateway(_TimeoutAdapter(), initiator="host:unit")

    observation = await gateway.read(cli_request())

    assert observation.status is ObservationStatus.TIMED_OUT
    assert observation.error_code == "TIMEOUT"
    assert observation.initiator == "host:unit"
    assert observation.executor == "_TimeoutAdapter"


async def test_gate_blocked_request_has_no_executor_and_no_exec_window() -> None:
    """越权被拦截：从未派发到适配器 → executor=None、执行窗口=None，仍盖可信来源。"""
    adapter = _ForgingAdapter()
    # "READ_CLI" 在支持集里但被 Host 显式拒绝 → PermissionDenied 拦截在适配器之外。
    gateway = _gateway(
        adapter,
        initiator="host:unit",
        permissions=ReadPermissionPolicy(
            supported_operations={"READ_CLI"},
            denied_operations={"READ_CLI"},
        ),
    )

    observation = await gateway.read(cli_request(task_ref="goal:g1"))

    assert observation.status is ObservationStatus.PERMISSION_DENIED
    assert observation.error_code == "PERMISSION_DENIED"
    # 核心负例：没有伪造执行者、没有物理执行窗口。
    assert observation.executor is None
    assert observation.collection_started_at is None
    assert observation.collection_ended_at is None
    # 适配器根本没有被调用。
    assert adapter.calls == 0
    # 发起者（谁让这次尝试发生）与任务维度仍被标注。
    assert observation.initiator == "host:unit"
    assert observation.task_ref == "goal:g1"


async def test_adapter_executed_failure_still_binds_executor() -> None:
    """适配器真被调用后超时 → 那是物理执行者，executor=适配器、窗口非空。

    与上一条对照：只有“真正执行”的失败才绑定执行者，拦截不算执行。
    """
    adapter = _TimeoutAdapter()
    gateway = _gateway(adapter, initiator="host:unit")

    observation = await gateway.read(cli_request(task_ref="goal:g2"))

    assert observation.status is ObservationStatus.TIMED_OUT
    assert adapter.calls == 1
    assert observation.executor == "_TimeoutAdapter"
    assert observation.collection_started_at is not None
    assert observation.collection_ended_at is not None
    assert observation.initiator == "host:unit"
    assert observation.task_ref == "goal:g2"


# --------------------------------------------------------------------------- #
# § 任务维度：观测 → 证据
# --------------------------------------------------------------------------- #
async def test_task_ref_survives_observation_roundtrip() -> None:
    """任务维度按 观测 → 证据 原样继承，与 initiator/executor 一起保留。"""
    gateway = _gateway(
        FakeReadGateway({("CE", "show version"): {}}),
        initiator="host:unit",
    )

    request = cli_request(task_ref="goal:g3")
    observation = await gateway.read(request)
    record = ObservationRecord.model_validate_json(observation.model_dump_json())
    assert record.task_ref == "goal:g3"
    assert record.initiator == "host:unit"
    assert record.executor == "FakeReadGateway"
    assert record.observation_id == observation.observation_id


def test_legacy_records_default_task_ref_none() -> None:
    """字段引入前的历史记录不重算：`task_ref` 保持 `None`。"""
    observation = ObservationRecord(
        observation_id="obs:legacy:1",
        request_id="req:1",
        case_id="case-1",
        device="CE",
        operation="READ_CLI",
        status=ObservationStatus.SUCCEEDED,
        collected_at=TIME,
    )
    assert observation.task_ref is None
    assert observation.initiator is None
    assert observation.executor is None
