"""Exact investigation selectors and network object validation."""

from __future__ import annotations

import pytest

from anthill.network.selectors import (
    _OPTION_SELECTORS,
    observation_target,
)
from anthill.network.object_ref import ObjectRef
from anthill.network.reads import ReadRequest, ReadScope
from anthill.network.read_types import InvestigationTarget
from anthill.host.scopes import InvestigationScope
from anthill.network.objects import (
    IncompleteObjectIdentity,
    ObjectSchemaRegistry,
)


@pytest.mark.parametrize(
    ("object_type", "identity", "missing"),
    [
        ("VRRP_INSTANCE", {"device": "Core_SW_01", "interface": "Vlanif120", "family": "ipv4"},
         {"vrid"}),
        ("ROUTE_MAP_ENTRY", {"device": "CE", "policy_name": "FROM-ISP"}, {"sequence"}),
        ("INTERFACE", {"device": "Core_SW_01"}, {"name"}),
    ],
    ids=["vrrp_without_vrid", "route_map_without_sequence", "interface_without_name"],
)
def test_missing_identity_keys_still_raise_incomplete_identity(
    object_type: str, identity: dict[str, object], missing: set[str]
) -> None:
    """缺身份键时不能靠目标模型补默认值，必须在对象 schema 层报缺键。"""
    registry = ObjectSchemaRegistry()
    with pytest.raises(IncompleteObjectIdentity) as excinfo:
        registry.validate_object(ObjectRef(object_type=object_type, identity=identity))

    assert excinfo.value.missing_keys == frozenset(missing)


def granted_scope(*targets: InvestigationTarget) -> InvestigationScope:
    """构造一个精确授权范围；足迹取目标自身的设备，避免大小写差异干扰断言。"""
    return InvestigationScope(
        scope_id="scope:ce:0",
        case_id="case:ce",
        revision=1,
        targets=targets,
        observation_targets=frozenset(target.device for target in targets),
    )


def test_granted_interface_target_admits_the_same_target() -> None:
    scope = granted_scope(InvestigationTarget(device="Core_SW_01", interface="Vlanif120"))
    target = InvestigationTarget(device="Core_SW_01", interface="Vlanif120")

    assert target is not None
    assert scope.contains_exact_target(target)
    assert scope.admits(target)


def test_unspecified_dimension_does_not_match_a_specified_one() -> None:
    """设备级授权不等于任何接口都可读：未指定只匹配未指定。"""
    scope = granted_scope(InvestigationTarget(device="Core_SW_01"))
    target = InvestigationTarget(device="Core_SW_01", interface="Vlanif120")

    assert target is not None
    assert not scope.contains_exact_target(target)
    assert not scope.admits(target)


def test_cross_device_target_is_still_out_of_scope() -> None:
    scope = granted_scope(
        InvestigationTarget(device="CE", interface="Vlanif120", vrid=12, family="ipv4")
    )
    target = InvestigationTarget(device="Core_SW_01", interface="Vlanif120", vrid=12, family="ipv4")

    assert target is not None
    assert not scope.contains_exact_target(target)
    assert not scope.admits(target)


def test_same_device_different_vrid_is_not_granted() -> None:
    scope = granted_scope(
        InvestigationTarget(device="CORE_SW_01", interface="Vlanif120", vrid=12, family="ipv4")
    )
    target = InvestigationTarget(device="Core_SW_01", interface="Vlanif120", vrid=13, family="ipv4")

    assert target is not None
    assert not scope.admits(target)


def test_option_selectors_are_real_target_fields() -> None:
    """白名单里的每个名字都必须是目标的真实字段，否则比对永远失败。"""
    assert _OPTION_SELECTORS <= set(InvestigationTarget.model_fields)
    assert "device" not in _OPTION_SELECTORS


def test_option_target_rejects_unknown_arguments() -> None:
    option = ReadRequest(
        case_id="case", request_id="request",
        operation="READ_BGP_ROUTE",
        device="CE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "10.10.10.0/24", "cli": "show run"},
    )

    assert observation_target(option) is None
