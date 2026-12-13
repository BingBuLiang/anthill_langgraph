r"""Part-3 纵向切片：VRRP 观测与 VLAN 配置派生类型化网络关系。

这些测试固定五件事：

1. **VRRP 观测 → `VRRP_INSTANCE_ON_INTERFACE`**：实例身份用 `(device, interface,
   vrid, family)` 四元键，角色（Master/Backup）只留在 fact、不进身份；
2. **VLAN 材料只来自显式配置**：`READ_DEVICE_CONFIG` 观测的 `raw_lines` 里出现
   子接口命名（``interface eth0.100``）或块内 ``encapsulation dot1q <vlan>`` 才
   派生 `VLAN_CONFIGURED_ON_INTERFACE`；frr_config 里没有 VLAN 观测命令；
3. **查询/解析失败绝不当作“没有”**：非 SUCCEEDED 观测短路、载荷不合 Schema 记
   `MALFORMED_VRRP` / `MALFORMED_CONFIG` 缺口，空结果只派生零条关系；
4. **来源与版本跟记录走**：`source_refs` 是真实 `evidence_id`，锚点取观测
   config/state Epoch 与采集时间；
5. **`ObjectType.VLAN` 有注册的身份 Schema**：派生出的端点能通过对象注册表校验。
"""

from __future__ import annotations


from datetime import UTC, datetime

import pytest

from anthill.network.object_ref import ObjectRef
from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.network.read_types import ObjectType
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.topology.relations import NetworkRelationType, RelationOrigin
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.capabilities import (
    READ_DEVICE_CONFIG,
    READ_VRRP_STATUS,
)
from anthill.network.derivation import (
    DerivationGapReason,
    _explicit_vlan_bindings,
    relations_from_observation_evidence,
)
from anthill.network.objects import ObjectSchemaRegistry

_CASE = "case:vlan-vrrp-derivation"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DIGEST = "sha256:" + "c" * 64


def _observation(
    *,
    observation_id: str = "obs:1",
    operation: str,
    payload: dict | None = None,
    status: ObservationStatus = ObservationStatus.SUCCEEDED,
    device: str = "CE",
    error_code: str | None = None,
) -> ObservationRecord:
    return ObservationRecord(
        observation_id=observation_id,
        request_id=f"request:{observation_id}",
        case_id=_CASE,
        device=device,
        operation=operation,
        status=status,
        collected_at=_NOW,
        payload={} if payload is None else payload,
        error_code=error_code,
    )


def _evidence(observation: ObservationRecord, *, evidence_id: str = "ev:1") -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id,
        observation_id=observation.observation_id,
        case_id=_CASE,
        subject_key="subject:1",
        fact={},
        coverage=Coverage(
            domain="CE/config/all",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version=VersionAnchor(config_epoch="cfg-1", state_epoch="state-1", observed_at=_NOW),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="containerlab-frr-vrrp-v1",
    )


def _vrrp_payload(*instances: dict, completeness: str = "COMPLETE") -> dict:
    return {
        "device": "CE",
        "instances": list(instances),
        "completeness": completeness,
        "config_epoch": "cfg-1",
        "state_epoch": "state-1",
    }


def _config_payload(*raw_lines: str, completeness: str = "COMPLETE") -> dict:
    return {
        "section": "all",
        "view": "integrated-vtysh",
        "daemon": None,
        "command": "show running-config",
        "raw_lines": tuple(raw_lines),
        "banner_offset": 1,
        "source_config_digest": _DIGEST,
        "completeness": completeness,
        "config_epoch": "cfg-1",
        "platform_version": "8.4_git",
        "diagnostics": (),
    }


# ----------------------------------------------------------------- VRRP


def test_vrrp_observation_derives_instance_on_interface_relations() -> None:
    observation = _observation(
        operation=READ_VRRP_STATUS,
        payload=_vrrp_payload(
            {
                "vrid": 1,
                "interface": "eth0",
                "family": "ipv4",
                "status": "Master",
                "effective_priority": 100,
                "primary_address": "192.0.2.254",
                "addresses": [],
            },
            {
                "vrid": 1,
                "interface": "eth0",
                "family": "ipv6",
                "status": "Init",
                "effective_priority": 100,
                "primary_address": "::",
                "addresses": [],
            },
        ),
    )
    evidence = _evidence(observation)

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.gaps == ()
    (v4, v6) = derivation.relations
    for relation in (v4, v6):
        assert relation.relation_type is NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE
        assert relation.material.origin is RelationOrigin.OBSERVATION_DERIVED
        assert relation.material.refs == ("ev:1",)
        assert observation.payload["config_epoch"] == "cfg-1"
        assert observation.payload["state_epoch"] == "state-1"
        assert relation.source_object.object_type is ObjectType.VRRP_INSTANCE
        assert relation.target_object.object_type is ObjectType.INTERFACE
    # 实例身份用四元键，角色状态不进身份。
    assert v4.source_object.identity == {
        "device": "CE",
        "interface": "eth0",
        "vrid": "1",
        "family": "ipv4",
    }
    assert v4.target_object.identity == {"device": "CE", "name": "eth0"}
    # 双地址族是两条关系，同一实例不合并。
    assert len(derivation.relations) == 2


def test_vrrp_empty_instances_derive_zero_relations() -> None:
    observation = _observation(operation=READ_VRRP_STATUS, payload=_vrrp_payload())
    evidence = _evidence(observation)

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    assert derivation.gaps == ()


@pytest.mark.parametrize(
    "payload",
    [
        {"device": "CE", "instances": "not-a-list", "completeness": "COMPLETE"},
        {"device": "CE", "instances": [{"interface": "eth0"}], "completeness": "COMPLETE"},
        {"device": "CE", "instances": [{"vrid": 1, "interface": "eth0"}], "completeness": "COMPLETE"},
        {"device": "CE", "instances": [{"vrid": 99, "interface": "eth0", "family": "ipv4"}], "completeness": "COMPLETE"},
    ],
)
def test_vrrp_malformed_payload_records_gap_not_relations(payload: dict) -> None:
    observation = _observation(operation=READ_VRRP_STATUS, payload=payload)
    evidence = _evidence(observation)

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.MALFORMED_VRRP


def test_vrrp_observation_with_failed_status_is_not_empty_vrrp() -> None:
    observation = _observation(
        operation=READ_VRRP_STATUS,
        status=ObservationStatus.FAILED,
        error_code="COMMAND_FAILED",
    )
    evidence = _evidence(observation)

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.OBSERVATION_NOT_SUCCEEDED


# ----------------------------------------------------------------- VLAN


def test_config_derives_vlan_bound_to_subinterface() -> None:
    observation = _observation(
        operation=READ_DEVICE_CONFIG,
        payload=_config_payload(
            "!",
            "interface eth0.100",
            " encapsulation dot1q 100",
            " vrf blue",
            " ip address 192.0.2.1/24",
            "!",
            "router bgp 65000",
        ),
    )
    evidence = _evidence(observation, evidence_id="ev:cfg:1")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.gaps == ()
    (relation,) = derivation.relations
    assert relation.relation_type is NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE
    assert relation.material.origin is RelationOrigin.OBSERVATION_DERIVED
    assert relation.material.refs == ("ev:cfg:1",)
    assert relation.source_object.object_type is ObjectType.VLAN
    assert relation.source_object.identity == {"device": "CE", "vlan_id": "100"}
    assert relation.target_object.identity == {"device": "CE", "name": "eth0.100"}
    assert observation.payload["config_epoch"] == "cfg-1"


def test_config_derives_vlan_only_from_encapsulation_lines() -> None:
    observation = _observation(
        operation=READ_DEVICE_CONFIG,
        payload=_config_payload(
            "!",
            "interface eth0.100",
            " encapsulation dot1q 5",
            "!",
        ),
    )
    evidence = _evidence(observation, evidence_id="ev:cfg:2")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    (relation,) = derivation.relations
    # 块内 dot1q 声明优先表达 VLAN 5 承载在 eth0.100 上；子接口名 100 不再被重复绑定。
    assert relation.source_object.identity == {"device": "CE", "vlan_id": "5"}
    assert relation.target_object.identity == {"device": "CE", "name": "eth0.100"}


def test_config_without_interface_blocks_derives_no_vlan() -> None:
    observation = _observation(
        operation=READ_DEVICE_CONFIG,
        payload=_config_payload(
            "!",
            "router bgp 65000",
            " bgp router-id 192.0.2.1",
            "!",
            "end",
        ),
    )
    evidence = _evidence(observation, evidence_id="ev:cfg:3")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    assert derivation.gaps == ()


def test_config_missing_vlan_markers_derives_no_vlan() -> None:
    # 只有普通接口块、没有子接口 / dot1q 声明 → 零条 VLAN 绑定。
    observation = _observation(
        operation=READ_DEVICE_CONFIG,
        payload=_config_payload(
            "!",
            "interface eth0",
            " ip address 192.0.2.1/24",
            "!",
        ),
    )
    evidence = _evidence(observation, evidence_id="ev:cfg:4")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    assert derivation.gaps == ()


def test_vlan_malformed_payload_records_gap() -> None:
    observation = _observation(
        operation=READ_DEVICE_CONFIG,
        payload={"section": "bgp", "raw_lines": ("!",)},  # 不是 ConfigSnapshotResponse
    )
    evidence = _evidence(observation, evidence_id="ev:cfg:5")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.MALFORMED_CONFIG


def test_explicit_vlan_bindings_are_conservative() -> None:
    # 只认显式写法：越界、多段点号、非接口顶层行都不产出绑定；重复写法去重。
    bindings = _explicit_vlan_bindings(
        (
            "interface eth0.100",  # 合法子接口
            " encapsulation dot1q 100",  # 与上面同接口同 VLAN，去重
            "interface eth0.200",
            " encapsulation dot1q 200",
            "interface eth0.4095",  # 越界
            "interface eth0.10.20",  # 多段点号
            "interface eth0.",  # 空尾巴
            "hostname edge",  # 非 interface 行
            "interface eth0",
            " encapsulation dot1q 7",
        )
    )

    assert bindings == [("eth0.100", 100), ("eth0.200", 200), ("eth0", 7)]


# ------------------------------------------------------ VLAN object identity


def test_vlan_object_identity_is_registered_and_validated() -> None:
    registry = ObjectSchemaRegistry()
    ref = ObjectRef(object_type=ObjectType.VLAN, identity={"device": "CE", "vlan_id": "100"})

    identity = registry.validate_object(ref)

    assert identity.device == "CE"
    assert identity.vlan_id == 100


def test_separate_masters_remain_local_to_each_observation():
    from datetime import timedelta
    from anthill.topology.pool import TopologyPool

    graph = TopologyPool(case_id=_CASE)
    for index, device in enumerate(("CE", "PE")):
        when = _NOW + timedelta(minutes=index * 5)
        payload = _vrrp_payload(dict(
            vrid=1, interface="eth0", family="ipv4", status="Master",
            effective_priority=100, primary_address="192.0.2.254", addresses=[],
        ))
        payload.update(device=device, config_epoch=f"cfg-{index}")
        observation = _observation(
            device=device, observation_id=f"obs:{device}", operation=READ_VRRP_STATUS, payload=payload,
        ).model_copy(update={"collected_at": when})
        evidence = _evidence(observation, evidence_id=f"ev:{device}").model_copy(update={
            "version": VersionAnchor(config_epoch=f"cfg-{index}", state_epoch="state-1", observed_at=when),
        })
        result = relations_from_observation_evidence(observation, (evidence,))
        [relation] = result.relations
        assert relation.relation_type == NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE
        graph = graph.ingest(result.relations)
    assert len(graph.edges) == 2
    for edge in graph.edges.values():
        source, target = graph.endpoints(edge)
        assert source.identity["device"] == target.identity["device"]
        [material] = edge.sources
        assert material.refs == (f"ev:{source.identity['device']}",)
