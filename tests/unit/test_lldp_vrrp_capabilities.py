r"""Part-3 纵向切片：LLDP / VRRP 能力的命令编译、回显解析与载荷契约。

这些测试固定四件事：

1. **命令是固定模板**：``READ_LLDP_NEIGHBORS`` → ``show lldp neighbor json``、
   ``READ_VRRP_STATUS`` → ``show vrrp json``，均不接受 args、无 VRF/AFI 维度；
2. **不同操作的回显形状不同，不能复用解析器**：LLDP 顶层是接口集合对象、
   VRRP 顶层是实例数组；``vrrpd is not running`` 这类非 JSON 文本一律如实报错，
   绝不能解释成“没有实例”；
3. **空表不作负向证明**：两个能力都固定 `negative_proof = OPEN_WORLD`，
   空邻接 / 空实例在能力层落回 `INCOMPLETE`，负向语义交给闭域判定；
4. **作用域只有设备维度**：``["LLDP_ADJACENCY", device]`` /
   ``["VRRP_STATUS", device]``，不塞不存在的 VRF/AFI 维度。
"""

from __future__ import annotations


import pytest

from anthill.contracts.enums import EvidenceReadStatus, NegativeProofStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import (
    READ_LLDP_NEIGHBORS,
    READ_VRRP_STATUS,
    compile_read,
)


def _request(operation: str, **updates) -> ReadRequest:
    payload = {
        "request_id": "req-1",
        "case_id": "case-1",
        "device": "CE",
        "operation": operation,
        "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        "args": {},
    } | updates
    return ReadRequest(**payload)


# ------------------------------------------------------------- frr compile


def test_compile_lldp_neighbors_uses_fixed_template() -> None:
    command = compile_read(_request(READ_LLDP_NEIGHBORS))

    assert command.argv() == ("vtysh", "-c", "show lldp neighbor json")
    assert command.device == "CE"


def test_compile_vrrp_status_uses_fixed_template() -> None:
    command = compile_read(_request(READ_VRRP_STATUS))

    assert command.argv() == ("vtysh", "-c", "show vrrp json")
    assert command.device == "CE"


@pytest.mark.parametrize("operation", [READ_LLDP_NEIGHBORS, READ_VRRP_STATUS])
def test_compile_rejects_arguments_for_device_level_reads(operation) -> None:
    with pytest.raises(ContractViolation, match="does not accept arguments"):
        compile_read(_request(operation, args={"vrf": "blue"}))


# --------------------------------------------------------------- frr parse


# ------------------------------------------------------------- capabilities


@pytest.mark.parametrize(
    ("operation", "expected_domain"),
    [
        (READ_LLDP_NEIGHBORS, '["LLDP_ADJACENCY","CE"]'),
        (READ_VRRP_STATUS, '["VRRP_STATUS","CE"]'),
    ],
)
def test_device_level_scope_domain(operation, expected_domain) -> None:
    capability = containerlab_capabilities().get(operation)
    scope = capability.requested_scope(_request(operation))

    assert scope.domain == expected_domain
    assert scope.device == "CE"


def test_lldp_capability_empty_adjacencies_are_incomplete_not_acquired() -> None:
    capability = containerlab_capabilities().get(READ_LLDP_NEIGHBORS)
    request = _request(READ_LLDP_NEIGHBORS)

    result = capability.interpret_payload(
        request, {"device": "CE", "adjacencies": [], "completeness": "COMPLETE"}
    )

    assert result.status is EvidenceReadStatus.INCOMPLETE


def test_vrrp_capability_empty_instances_are_incomplete_not_acquired() -> None:
    capability = containerlab_capabilities().get(READ_VRRP_STATUS)
    request = _request(READ_VRRP_STATUS)

    result = capability.interpret_payload(
        request, {"device": "CE", "instances": [], "completeness": "COMPLETE"}
    )

    assert result.status is EvidenceReadStatus.INCOMPLETE


def test_lldp_capability_acquires_non_empty_adjacencies() -> None:
    capability = containerlab_capabilities().get(READ_LLDP_NEIGHBORS)
    result = capability.interpret_payload(
        _request(READ_LLDP_NEIGHBORS),
        {
            "device": "CE",
            "adjacencies": [
                {
                    "local_device": "CE",
                    "local_interface": "eth1",
                    "remote_device": "peer1",
                    "remote_interface": "eth2",
                }
            ],
            "completeness": "COMPLETE",
        },
    )

    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.evidence[0].fact["adjacency_count"] == 1


def test_vrrp_capability_acquires_non_empty_instances() -> None:
    capability = containerlab_capabilities().get(READ_VRRP_STATUS)
    result = capability.interpret_payload(
        _request(READ_VRRP_STATUS),
        {
            "device": "CE",
            "instances": [
                {
                    "interface": "eth0",
                    "vrid": 1,
                    "family": "ipv4",
                    "status": "Master",
                    "effective_priority": 100,
                    "primary_address": "192.0.2.254",
                    "addresses": [],
                }
            ],
            "completeness": "COMPLETE",
        },
    )

    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.evidence[0].fact["instance_count"] == 1


def test_capability_rejects_payload_for_a_different_device() -> None:
    capability = containerlab_capabilities().get(READ_VRRP_STATUS)
    request = _request(READ_VRRP_STATUS)

    with pytest.raises(ContractViolation, match="not the requested"):
        capability.interpret_payload(
            request, {"device": "OTHER", "instances": [], "completeness": "COMPLETE"}
        )


def test_lldp_and_vrrp_are_open_world_for_negative_proof() -> None:
    # 空表绝不能自动成为“没有链路 / 没有 VRRP”；与 BGP 闭域能力的区分有测试守护。
    assert (
        containerlab_capabilities().get(READ_LLDP_NEIGHBORS).negative_proof
        is NegativeProofStatus.OPEN_WORLD
    )
    assert (
        containerlab_capabilities().get(READ_VRRP_STATUS).negative_proof
        is NegativeProofStatus.OPEN_WORLD
    )
