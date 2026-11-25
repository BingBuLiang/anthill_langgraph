r"""跨模块 Domain Key 一致性测试。

同一个"证据主体域"在三处被**独立手写**编码：

- L2 能力层：`BgpRouteScope.domain` / `BgpPeerScope.domain`
  （`anthill/network/capabilities.py`）；
- L3 对象身份层：`BgpRouteIdentity.domain` / `RoutingPolicyIdentity.domain`
  （`anthill/verification/objects.py`）；
- 策略检查器：`PolicyScope.subject_key`
  （`anthill/verification/checkers/policy.py`）。

写入端与比对端分处不同模块，编码必须逐字节一致：

- `BgpRouteCapability.interpret_payload` 用 `scope.domain`（覆盖域，含查询语义）
  写入 `EvidenceRecord.subject_key` / `coverage.domain`；
- `check_exists` / `route_support` 用 `subject.proof_domain(semantics)`（= 覆盖域）
  作为 `subject_key` 调 `assess_applicability`；
- `VerificationRuntime._policy` 把 `RoutingPolicyIdentity` 转成 `PolicyScope`，
  再由 `subject_key(policy_name)` 反查策略证据。

对 BGP 路由，`BgpRouteScope.domain`（覆盖域）比 `BgpRouteIdentity.domain`
（身份域）多一个前缀查询语义段：不同语义的空结果必须落进不同域，
防止 `EXACT_PREFIX` 的空结果被当成 `COVERING_PREFIXES` 的缺席证明。

**为什么必须用测试钉住**：编码漂移不会抛异常，也不会被类型检查发现——字符串
依旧合法，只是永远等不上一份证据，最终表现成静默的 `UNKNOWN`（"证据不足"），
而不是"编码不一致"。这是本项目里最难从现象反推的失败模式之一。

本模块只断言既有等价关系，不改动任何编码实现；若将来需要统一编码，应先让这些
测试以"契约"身份存在，再变更实现。
"""

import json
from ipaddress import ip_network

import pytest

from anthill.network.capabilities import BgpPeerScope, BgpRouteScope
from anthill.verification.checkers.policy import PolicyScope
from anthill.verification.objects import (
    BgpRouteIdentity,
    RoutingPolicyIdentity,
    default_route_query_semantics,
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
    semantics = default_route_query_semantics(ip_network(prefix))

    # L2 覆盖域 = L3 身份域 + 查询语义（判别维度）；比对端用 proof_domain 重建。
    assert scope.domain == identity.proof_domain(semantics)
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


@pytest.mark.parametrize(
    ("device", "vrf", "stage", "policy_name"),
    [
        ("CE", "default", "bgp_import", "RM-IMPORT"),
        ("PE-1", "blue", "bgp_import", "RM-BLUE-IN"),
    ],
)
def test_routing_policy_scope_and_identity_share_one_domain(
    device: str, vrf: str, stage: str, policy_name: str
) -> None:
    r"""策略检查器的主体键必须等于策略身份域键。

    `VerificationRuntime._policy` 把 `RoutingPolicyIdentity` 拆成 `PolicyScope`
    再调 `subject_key(policy_name)`；两者编码不一致时，策略证据永远查不到，
    结论静默退化为 `UNKNOWN`。
    """
    scope = PolicyScope(device=device, vrf=vrf, afi_safi="ipv4", stage=stage)
    identity = RoutingPolicyIdentity(
        device=device, vrf=vrf, afi_safi="ipv4", stage=stage, policy_name=policy_name
    )

    assert scope.subject_key(policy_name) == identity.domain
    assert json.loads(identity.domain) == [
        "ROUTING_POLICY",
        device,
        vrf,
        "ipv4",
        stage,
        policy_name,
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
        "policy": PolicyScope(
            device=device, vrf=vrf, afi_safi="ipv4", stage="bgp_import"
        ).subject_key("RM-A"),
    }
    naive = {name: ",".join(json.loads(key)) for name, key in keys.items()}

    other = COLLIDING_PAIRS[1] if (device, vrf) == COLLIDING_PAIRS[0] else COLLIDING_PAIRS[0]
    other_keys = {
        "route": BgpRouteScope(
            device=other[0], vrf=other[1], afi_safi="ipv4", table="loc_rib", prefix="192.0.2.0/24"
        ).domain,
        "peer": BgpPeerScope(device=other[0], vrf=other[1], afi_safi="ipv4").domain,
        "policy": PolicyScope(
            device=other[0], vrf=other[1], afi_safi="ipv4", stage="bgp_import"
        ).subject_key("RM-A"),
    }

    for name in keys:
        assert keys[name] != other_keys[name], f"{name} 域键在不同 (device, vrf) 下发生了碰撞"
        # 朴素拼接会把两组输入折叠成同一个字符串：这正是 JSON 编码要避免的情形。
        assert naive[name] == ",".join(json.loads(other_keys[name]))
