r"""T02：`InvestigationTarget` 与对象身份的结构映射。

覆盖三件事：

1. **表达力**：已注册对象类型（`INTERFACE` / `VRRP_INSTANCE` / `ROUTE_MAP_ENTRY`）
   的完整身份能构造出精确目标，不再因“目标缺字段”而返回 `None`。
2. **唯一改名点**：`INTERFACE.name → InvestigationTarget.interface`；`name` 不会
   在别的对象类型里被误当成接口名，目标里也不存在多余的 `name` 字段。
3. **精确匹配不放松**：未指定维度只匹配未指定的，跨设备仍然越权；表达成功
   不等于授权。

> 这里断言的是**目标投影与授权判定**，不是“VRRP 已可验证”。谓词与能力仍缺失时，
> 真实运行应在更早的位置给出 `INVALID_CLAIM` / `CHECKER_UNAVAILABLE`。
"""

from __future__ import annotations

import pytest

from anthill.case.orchestration.verification_admission import (
    _OPTION_SELECTORS,
    _investigation_target,
    _option_target,
)
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import InvalidClaim
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.verification.objects import (
    IncompleteObjectIdentity,
    InterfaceIdentity,
    ObjectSchemaRegistry,
    RouteMapEntryIdentity,
    VrrpInstanceIdentity,
    investigation_selectors,
)
from anthill.verification.predicates import build_first_registry
from anthill.verification.requirements import EvidenceQueryOption


def claim(
    object_type: str,
    identity: dict[str, object],
    *,
    predicate: str = "EXISTS",
    args: dict[str, object] | None = None,
    scope: dict[str, object] | None = None,
) -> AtomicClaim:
    """构造一条与生产路径同样形状的 Claim。

    `ObjectRef.identity` 的取值空间是**字符串**（`iota: K -> Sigma+`），所以这里
    照生产路径把数字身份键写成十进制字符串；目标侧负责把它们还原成整数。
    """
    return AtomicClaim.model_validate(
        {
            "predicate": predicate,
            "subject": {
                "object_type": object_type,
                "identity": {key: str(value) for key, value in identity.items()},
            },
            "args": {} if args is None else args,
            "scope": {"device": identity["device"]} if scope is None else scope,
        }
    )


# ---------------------------------------------------------------------------
# 1. 新增对象类型能表达完整身份
# ---------------------------------------------------------------------------


def test_interface_name_maps_to_the_interface_selector() -> None:
    """`INTERFACE.name` 只能改名为 `interface`，不能靠再加一个 `name` 字段糊过去。"""
    target = _investigation_target(
        claim("INTERFACE", {"device": "Core_SW_01", "name": "Vlanif120"})
    )

    assert target is not None
    assert target.device == "Core_SW_01"
    assert target.interface == "Vlanif120"
    # 目标里没有 `name`：同一个概念不允许有两个字段。
    assert "name" not in InvestigationTarget.model_fields


def test_vrrp_instance_keeps_integer_identity_keys() -> None:
    """VRID 是整数身份键：不字符串化、不补默认值。"""
    target = _investigation_target(
        claim(
            "VRRP_INSTANCE",
            {
                "device": "Core_SW_01",
                "interface": "Vlanif120",
                "vrid": "12",
                "family": "IPv4",
            },
        )
    )

    assert target is not None
    assert target.interface == "Vlanif120"
    assert target.vrid == 12
    assert isinstance(target.vrid, int)
    assert target.family == "ipv4"


def test_route_map_entry_keeps_sequence_as_integer() -> None:
    target = _investigation_target(
        claim("ROUTE_MAP_ENTRY", {"device": "CE", "policy_name": "FROM-ISP", "sequence": "5"})
    )

    assert target is not None
    assert target.policy_name == "FROM-ISP"
    assert target.sequence == 5
    assert isinstance(target.sequence, int)


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        (
            {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
             "prefix": "10.10.10.0/24"},
            {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
             "prefix": "10.10.10.0/24"},
        ),
        (
            {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.1"},
            {"vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.1"},
        ),
        (
            {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "stage": "bgp_import",
             "policy_name": "FROM-ISP"},
            {"vrf": "default", "afi_safi": "ipv4", "stage": "bgp_import",
             "policy_name": "FROM-ISP"},
        ),
    ],
    ids=["bgp_route", "bgp_peer", "routing_policy"],
)
def test_existing_bgp_mappings_are_unchanged(identity, expected) -> None:
    """新增字段不得改变原有 BGP Route / Peer / Policy 的投影结果。"""
    selectors = investigation_selectors(ObjectType(identity_object_type(identity)), identity)

    assert selectors == {"device": "CE", **expected}


def identity_object_type(identity: dict[str, object]) -> str:
    if "prefix" in identity:
        return "BGP_ROUTE"
    if "peer" in identity:
        return "BGP_PEER"
    return "ROUTING_POLICY"


# ---------------------------------------------------------------------------
# 2. `name` 不跨对象类型误映射
# ---------------------------------------------------------------------------


def test_name_key_is_ignored_for_object_types_without_that_identity() -> None:
    """`BGP_ROUTE` 上没有 `name` 这个身份键：多出来的键不能被当成接口。"""
    selectors = investigation_selectors(
        ObjectType.BGP_ROUTE,
        {
            "device": "CE",
            "vrf": "default",
            "afi_safi": "ipv4",
            "table": "loc_rib",
            "prefix": "10.10.10.0/24",
            "name": "Vlanif120",
        },
    )

    assert selectors is not None
    assert "interface" not in selectors
    assert "name" not in selectors


def test_identity_without_a_device_has_no_target() -> None:
    """没有宿主设备就构造不出精确目标，不猜设备。"""
    assert investigation_selectors(ObjectType.INTERFACE, {"name": "Vlanif120"}) is None


# ---------------------------------------------------------------------------
# 3. 缺身份键仍然拦在 schema 层
# ---------------------------------------------------------------------------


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
        registry.validate_claim(claim(object_type, identity))

    assert excinfo.value.missing_keys == frozenset(missing)


def test_validated_identities_match_the_mapping_table() -> None:
    """身份模型的字段与投影表一致：改名后仍能读出全部身份键。"""
    registry = ObjectSchemaRegistry()
    cases = [
        (
            "INTERFACE",
            {"device": "Core_SW_01", "name": "Vlanif120"},
            {"device": "Core_SW_01", "interface": "Vlanif120"},
        ),
        (
            "VRRP_INSTANCE",
            {"device": "Core_SW_01", "interface": "Vlanif120", "vrid": 12, "family": "ipv4"},
            {"device": "Core_SW_01", "interface": "Vlanif120", "vrid": 12, "family": "ipv4"},
        ),
        (
            "ROUTE_MAP_ENTRY",
            {"device": "CE", "policy_name": "FROM-ISP", "sequence": 5},
            {"device": "CE", "policy_name": "FROM-ISP", "sequence": 5},
        ),
    ]
    for object_type, identity, expected in cases:
        subject = registry.validate_claim(claim(object_type, identity))
        assert isinstance(
            subject, (InterfaceIdentity, VrrpInstanceIdentity, RouteMapEntryIdentity)
        )
        assert investigation_selectors(ObjectType(object_type), subject) == expected


def test_vrid_outside_the_protocol_range_is_rejected() -> None:
    """VRID 越界时目标构造失败（返回 None），不静默裁剪到合法区间。"""
    assert (
        _investigation_target(
            claim(
                "VRRP_INSTANCE",
                {"device": "Core_SW_01", "interface": "Vlanif120", "vrid": 300, "family": "ipv4"},
            )
        )
        is None
    )


# ---------------------------------------------------------------------------
# 4. 表达成功 ≠ 授权
# ---------------------------------------------------------------------------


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
    target = _investigation_target(
        claim("INTERFACE", {"device": "Core_SW_01", "name": "Vlanif120"})
    )

    assert target is not None
    assert scope.contains_exact_target(target)
    assert scope.admits(target)


def test_unspecified_dimension_does_not_match_a_specified_one() -> None:
    """设备级授权不等于任何接口都可读：未指定只匹配未指定。"""
    scope = granted_scope(InvestigationTarget(device="Core_SW_01"))
    target = _investigation_target(
        claim("INTERFACE", {"device": "Core_SW_01", "name": "Vlanif120"})
    )

    assert target is not None
    assert not scope.contains_exact_target(target)
    assert not scope.admits(target)


def test_cross_device_target_is_still_out_of_scope() -> None:
    scope = granted_scope(
        InvestigationTarget(device="CE", interface="Vlanif120", vrid=12, family="ipv4")
    )
    target = _investigation_target(
        claim(
            "VRRP_INSTANCE",
            {"device": "CORE_SW_01", "interface": "Vlanif120", "vrid": 12, "family": "ipv4"},
        )
    )

    assert target is not None
    assert not scope.contains_exact_target(target)
    assert not scope.admits(target)


def test_same_device_different_vrid_is_not_granted() -> None:
    scope = granted_scope(
        InvestigationTarget(device="CORE_SW_01", interface="Vlanif120", vrid=12, family="ipv4")
    )
    target = _investigation_target(
        claim(
            "VRRP_INSTANCE",
            {"device": "CORE_SW_01", "interface": "Vlanif120", "vrid": 13, "family": "ipv4"},
        )
    )

    assert target is not None
    assert not scope.admits(target)


# ---------------------------------------------------------------------------
# 5. 查询参数白名单与目标字段同步
# ---------------------------------------------------------------------------


def test_option_selectors_are_real_target_fields() -> None:
    """白名单里的每个名字都必须是目标的真实字段，否则比对永远失败。"""
    assert _OPTION_SELECTORS <= set(InvestigationTarget.model_fields)
    assert "device" not in _OPTION_SELECTORS


def test_option_target_accepts_interface_and_integer_selectors() -> None:
    option = EvidenceQueryOption(
        operation="READ_VRRP_INSTANCE",
        device="CORE_SW_01",
        scope=ReadScope(vrf="default", afi_safi="ipv4"),
        args={"interface": "Vlanif120", "vrid": 12, "family": "ipv4"},
        need_ids=["need:1"],
    )

    target = _option_target(option)

    assert target is not None
    assert target.interface == "Vlanif120"
    assert target.vrid == 12
    assert target.family == "ipv4"


def test_option_target_rejects_unknown_arguments() -> None:
    option = EvidenceQueryOption(
        operation="READ_BGP_ROUTE",
        device="CE",
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": "10.10.10.0/24", "cli": "show run"},
        need_ids=["need:1"],
    )

    assert _option_target(option) is None


# ---------------------------------------------------------------------------
# 6. 目标可表达 ≠ 该对象已可验证
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("object_type", "identity", "predicate"),
    [
        (
            "VRRP_INSTANCE",
            {"device": "CORE_SW_01", "interface": "Vlanif120", "vrid": 12, "family": "ipv4"},
            "EXISTS",
        ),
        ("ROUTE_MAP_ENTRY", {"device": "CE", "policy_name": "FROM-ISP", "sequence": 5}, "EXISTS"),
        ("INTERFACE", {"device": "CORE_SW_01", "name": "Vlanif120"}, "IN_SET"),
    ],
    ids=["vrrp_has_no_predicate", "route_map_entry_has_no_predicate", "in_set_is_reserved"],
)
def test_expressive_target_does_not_imply_a_verifiable_object(
    object_type: str, identity: dict[str, object], predicate: str
) -> None:
    """目标能被表达，只说明“不再被误判越权”，不代表 Checker / 谓词已就位。"""
    with pytest.raises(InvalidClaim):
        build_first_registry().validate(claim(object_type, identity, predicate=predicate))
