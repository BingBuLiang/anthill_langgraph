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

import json

import pytest

from anthill.contracts.enums import EvidenceReadStatus, NegativeProofStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import (
    READ_LLDP_NEIGHBORS,
    READ_VRRP_STATUS,
    compile_read,
    parse_read,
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


def test_parse_lldp_neighbors_normalises_to_adjacencies() -> None:
    command = compile_read(_request(READ_LLDP_NEIGHBORS))
    raw = json.dumps(
        {
            "lldp": {
                "interface": {
                    "eth1": [
                        {
                            "chassis": {"name": "peer1", "id": {"value": "00:11:22:33:44:55"}},
                            "port": {"id": {"value": "eth2"}, "descr": "uplink"},
                            "ttl": 120,
                        }
                    ]
                }
            }
        }
    ).encode()

    payload = parse_read(command, raw)

    assert payload == {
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
    }


def test_parse_lldp_neighbors_without_lldp_wrapper_key() -> None:
    # 有的 lldpd 版本直接以接口集合为根；两种布局都按“接口 → 邻居列表”接受。
    command = compile_read(_request(READ_LLDP_NEIGHBORS))
    payload = parse_read(command, json.dumps({"interface": {"eth1": []}}).encode())

    assert payload["adjacencies"] == []


def test_parse_lldp_skips_neighbor_without_chassis_name() -> None:
    # 远端没有设备名时不能把 chassis MAC 冒充成设备名；跳过这条，其余照常派生。
    command = compile_read(_request(READ_LLDP_NEIGHBORS))
    raw = json.dumps(
        {
            "interface": {
                "eth1": [
                    {"chassis": {"id": {"value": "00:11:22:33:44:55"}}, "port": {"descr": "x"}},
                    {
                        "chassis": {"name": "peer1"},
                        "port": {"id": {"value": "eth7"}},
                    },
                ]
            }
        }
    ).encode()

    payload = parse_read(command, raw)

    assert [row["remote_device"] for row in payload["adjacencies"]] == ["peer1"]


def test_parse_lldp_rejects_malformed_shapes() -> None:
    command = compile_read(_request(READ_LLDP_NEIGHBORS))
    for bad in (
        b"not json",
        b"[]",
        b'{"interface": "eth1"}',  # 接口集合不是对象
        b'{"interface": {"eth1": {"chassis": {}}}}',  # 邻接缺 port
    ):
        with pytest.raises(ValueError):
            parse_read(command, bad)


def test_parse_vrrp_status_realistic_dual_stack_schema() -> None:
    command = compile_read(_request(READ_VRRP_STATUS))
    raw = json.dumps(
        [
            {
                "vrid": 1,
                "version": 3,
                "autoconfigured": False,
                "shutdown": False,
                "preemptMode": True,
                "acceptMode": False,
                "interface": "eth0",
                "advertisementInterval": 1000,
                "v4": {
                    "interface": "eth0",
                    "vmac": "00:00:5e:00:01:01",
                    "primaryAddress": "192.0.2.254",
                    "status": "Master",
                    "effectivePriority": 100,
                    "masterAdverInterval": 1000,
                    "skewTime": 0,
                    "masterDownInterval": 3000,
                    "stats": {"adverTx": 3, "adverRx": 2, "garpTx": 1, "transitions": 1},
                    "addresses": [],
                },
                "v6": {
                    "interface": "eth0",
                    "vmac": "00:00:5e:00:02:01",
                    "primaryAddress": "::",
                    "status": "Init",
                    "effectivePriority": 100,
                    "masterAdverInterval": 1000,
                    "skewTime": 0,
                    "masterDownInterval": 3000,
                    "stats": {"adverTx": 0, "adverRx": 0, "neighborAdverTx": 0, "transitions": 0},
                    "addresses": [],
                },
            }
        ]
    ).encode()

    payload = parse_read(command, raw)

    assert payload["device"] == "CE"
    assert [item["family"] for item in payload["instances"]] == ["ipv4", "ipv6"]
    (v4, v6) = payload["instances"]
    assert v4["status"] == "Master" and v4["effective_priority"] == 100
    assert v6["status"] == "Init" and v6["primary_address"] == "::"


def test_parse_vrrp_empty_array_is_a_successful_empty_enumeration() -> None:
    # 空数组只出现在“命令确实成功且 vrrpd 确实在运行”时；它是正常回显，不是失败。
    command = compile_read(_request(READ_VRRP_STATUS))

    payload = parse_read(command, b"[]")

    assert payload == {
        "device": "CE",
        "instances": [],
        "completeness": "COMPLETE",
    }


@pytest.mark.parametrize(
    "raw",
    [
        b"vrrpd is not running",
        b"",
        b"{}",  # 顶层必须是实例数组
        b"[{}]",  # 实例缺 vrid
        b"null",
    ],
)
def test_parse_vrrp_never_accepts_unrecognised_output_as_empty(raw: bytes) -> None:
    command = compile_read(_request(READ_VRRP_STATUS))
    with pytest.raises(ValueError):
        parse_read(command, raw)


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
