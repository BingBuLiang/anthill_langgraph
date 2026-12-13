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
