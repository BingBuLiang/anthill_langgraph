"""Canonical route and peer coverage keys remain unambiguous."""

import json
from ipaddress import ip_network

import pytest

from anthill.network.capabilities import BgpPeerScope, BgpRouteScope
from anthill.network.read_types import PrefixQuerySemantics
from anthill.network.objects import (
    BgpRouteIdentity,
)

# 相邻的自由文本维度 (device, vrf) 是"朴素拼接"最容易碰撞的位置，
# 三个族都必须在这种输入下保持无歧义。
COLLIDING_PAIRS = (
    ("CE", "edge,default"),
    ("CE,edge", "default"),
)


@pytest.mark.parametrize(
    ("device", "vrf", "afi_safi", "prefix"),
    [
        ("CE", "default", "ipv4", "192.0.2.0/24"),
        ("PE-1", "blue", "ipv4", "198.51.100.0/25"),
        ("PE-1", "default", "ipv6", "2001:db8::/32"),
    ],
)
def test_bgp_route_scope_and_identity_share_one_domain(
    device: str, vrf: str, afi_safi: str, prefix: str
) -> None:
    r"""L2 作用域与 L3 身份对同一条路由必须给出同一个域键。

    写入端（能力层产出证据）与比对端（`check_exists` 的 `subject_key`）用的是
    两个不同的类；只要字段顺序或分隔编码有一处不同，证据就会被整体判为不适用。
    """
    scope = BgpRouteScope(device=device, vrf=vrf, afi_safi=afi_safi, table="loc_rib", prefix=prefix)
    identity = BgpRouteIdentity(
        device=device, vrf=vrf, afi_safi=afi_safi, table="loc_rib", prefix=ip_network(prefix)
    )
    semantics = PrefixQuerySemantics.EXACT_PREFIX

    # L2 覆盖域 = L3 身份域 + 查询语义（判别维度）；比对端用 proof_domain 重建。
    assert json.loads(scope.domain)[:-1] == json.loads(identity.domain)
    assert scope.domain != identity.domain
    # 同时钉住编码形状本身：紧凑 JSON 数组、字段顺序固定。
    assert json.loads(scope.domain) == [
        "BGP_ROUTE",
        device,
        vrf,
        afi_safi,
        "loc_rib",
        prefix,
        semantics.value,
    ]
    assert json.loads(identity.domain) == [
        "BGP_ROUTE",
        device,
        vrf,
        afi_safi,
        "loc_rib",
        prefix,
    ]


def test_bgp_peer_domain_is_the_scope_encoding_used_as_subject_key() -> None:
    r"""邻居视图只有作用域编码，没有身份侧对应实现。

    `BgpPeerIdentity` 目前不暴露 `domain`，因此邻居证据的 `subject_key` 只能来自
    `BgpPeerScope.domain`。这里钉住它的形状，并确认它与路由域不会互相顶替：
    两者前缀不同（`BGP_PEER` / `BGP_ROUTE`），维度数也不同（无 `table`/`prefix`）。
    """
    peer = BgpPeerScope(device="CE", vrf="default", afi_safi="ipv4")
    route = BgpRouteScope(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix="192.0.2.0/24"
    )

    assert json.loads(peer.domain) == ["BGP_PEER", "CE", "default", "ipv4"]
    assert peer.domain != route.domain


@pytest.mark.parametrize("device, vrf", COLLIDING_PAIRS)
def test_domain_key_encoding_is_not_ambiguous_when_names_contain_delimiters(
    device: str, vrf: str
) -> None:
    r"""分隔符出现在名称里时，三个族的域键都必须保持可区分。

    这两组 `(device, vrf)` 在"逗号拼接"实现下会得到完全相同的字符串；
    JSON 编码用引号与转义把它们分开。这是"为什么不用字符串拼接"的可执行说明。
    """
    keys = {
        "route": BgpRouteScope(
            device=device, vrf=vrf, afi_safi="ipv4", table="loc_rib", prefix="192.0.2.0/24"
        ).domain,
        "peer": BgpPeerScope(device=device, vrf=vrf, afi_safi="ipv4").domain,
    }
    naive = {name: ",".join(json.loads(key)) for name, key in keys.items()}

    other = COLLIDING_PAIRS[1] if (device, vrf) == COLLIDING_PAIRS[0] else COLLIDING_PAIRS[0]
    other_keys = {
        "route": BgpRouteScope(
            device=other[0], vrf=other[1], afi_safi="ipv4", table="loc_rib", prefix="192.0.2.0/24"
        ).domain,
        "peer": BgpPeerScope(device=other[0], vrf=other[1], afi_safi="ipv4").domain,
    }

    for name in keys:
        assert keys[name] != other_keys[name], f"{name} 域键在不同 (device, vrf) 下发生了碰撞"
        # 朴素拼接会把两组输入折叠成同一个字符串：这正是 JSON 编码要避免的情形。
        assert naive[name] == ",".join(json.loads(other_keys[name]))
