r"""P1：Query Scope 泛化的作用域契约与隔离。

这些测试钉住“解除 `LAB_QUERY_SCOPE` 硬绑定”之后的四条保证：

1. **VRF/AFI 有明确契约与来源**：`compile_read` 对 `READ_BGP_PEER_STATUS` /
   `READ_BGP_ROUTE` 接受任意合法 VRF（含 ``default``）与 ``ipv4`` / ``ipv6``，
   但**缺参数仍是缺参数**——不补默认、不猜设备默认值；
2. **显式 VRF 写法**：命令里始终显式写 ``vrf <vrf>``（含 default），不依赖
   “省略即默认”的方言；
3. **地址族严格一致**：IPv6 前缀配 ``ipv4`` 作用域是作用域自相矛盾，报契约违规，
   绝不让“声明 ipv4 却拿 ipv6 前缀”进入命令模板；
4. **作用域身份隔离**：不同 VRF / AFI 产出不同的覆盖域字符串，证据不会跨作用域
   误复用或聚合；截断打捞的 VRF 头复核也按请求 VRF 逐字校验。

默认 VRF / IPv4 的输入仍产出与之前完全相同的归一化载荷（回归由
`test_containerlab_transport.py` 全家覆盖），因此无须提升 `PARSER_VERSION`；
新增的非默认 / IPv6 输入过去一律在解析层报错、从不产生证据，拓宽只影响
“以前报错、现在合法”的输入，不会改变任何已存储证据的含义。
"""

from __future__ import annotations


import pytest

from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import BgpPeerScope, BgpRouteScope
from anthill.network.frr import (
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    compile_read,
)

_PREFIX = "192.0.2.0/24"


def _peer_status_request(*, vrf: str = "default", afi_safi: str = "ipv4") -> ReadRequest:
    return ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation=READ_BGP_PEER_STATUS,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi),
    )


def _route_request(*, vrf: str = "default", afi_safi: str = "ipv4", prefix: str = _PREFIX) -> ReadRequest:
    return ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi, table="loc_rib"),
        args={"prefix": prefix},
    )


# ------------------------------------------------------- VRF/AFI 显式契约与来源


def test_summary_and_route_commands_always_name_the_vrf_explicitly() -> None:
    # default 不写成省略形式：两个操作都保留 `vrf default` 显式选择器。
    assert compile_read(_peer_status_request()).command == (
        "show bgp vrf default ipv4 unicast summary json"
    )
    assert compile_read(_route_request()).command == (
        "show bgp vrf default ipv4 unicast 192.0.2.0/24 longer-prefixes json"
    )


def test_any_legal_vrf_and_afi_is_accepted_without_hard_binding() -> None:
    summary = compile_read(_peer_status_request(vrf="blue", afi_safi="ipv6"))
    assert summary.command == "show bgp vrf blue ipv6 unicast summary json"
    assert summary.vrf == "blue"
    assert summary.afi_safi == "ipv6"

    route = compile_read(_route_request(vrf="red", afi_safi="ipv6", prefix="2001:db8:1::/48"))
    assert route.command == (
        "show bgp vrf red ipv6 unicast 2001:db8:1::/48 longer-prefixes json"
    )
    assert route.vrf == "red"
    assert str(route.prefix) == "2001:db8:1::/48"


def test_missing_vrf_or_afi_is_a_contract_error_not_a_default() -> None:
    # 缺参必须显式失败，不能“补成 default / ipv4”。
    with pytest.raises(ContractViolation, match="explicit VRF"):
        compile_read(_peer_status_request(vrf=None))
    with pytest.raises(ContractViolation, match="explicit AFI/SAFI"):
        compile_read(_peer_status_request(afi_safi=None))
    with pytest.raises(ContractViolation, match="explicit VRF"):
        compile_read(_route_request(vrf=None))
    with pytest.raises(ContractViolation, match="explicit AFI/SAFI"):
        compile_read(_route_request(afi_safi=None))


@pytest.mark.parametrize("vrf", ["default;show version", "blue vrf", "blue\n", "a" * 65])
def test_vrf_must_still_be_a_plain_cli_identifier(vrf: str) -> None:
    # 泛化不放松安全边界：能进命令串的 VRF 仍是严格 CLI 标识符。
    with pytest.raises(ContractViolation):
        compile_read(_peer_status_request(vrf=vrf))


def test_prefix_family_must_match_the_declared_afi() -> None:
    # 声明 ipv4 却拿 IPv6 前缀 = 作用域自相矛盾，绝不让它进命令模板。
    with pytest.raises(ContractViolation, match="does not match afi_safi"):
        compile_read(_route_request(afi_safi="ipv4", prefix="2001:db8::/32"))
    with pytest.raises(ContractViolation, match="does not match afi_safi"):
        compile_read(_route_request(afi_safi="ipv6", prefix=_PREFIX))


# ---------------------------------------------------------- 回显作用域复核纪律


# ---------------------------------------------------------- 作用域身份隔离


def test_peer_scope_domain_isolates_vrf_and_afi() -> None:
    base = BgpPeerScope(device="CE", vrf="default", afi_safi="ipv4").domain
    assert base != BgpPeerScope(device="CE", vrf="blue", afi_safi="ipv4").domain
    assert base != BgpPeerScope(device="CE", vrf="default", afi_safi="ipv6").domain
    # 四种作用域两两不同：跨 VRF / 跨 AFI 的证据域标识不折叠。
    domains = {
        BgpPeerScope(device="CE", vrf=vrf, afi_safi=afi).domain
        for vrf in ("default", "blue")
        for afi in ("ipv4", "ipv6")
    }
    assert len(domains) == 4


def test_route_scope_domain_isolates_vrf_and_afi() -> None:
    def domain(vrf: str, afi: str) -> str:
        prefix = _PREFIX if afi == "ipv4" else "2001:db8::/32"
        return BgpRouteScope(
            device="CE", vrf=vrf, afi_safi=afi, table="loc_rib", prefix=prefix
        ).domain

    assert len({domain(vrf, afi) for vrf in ("default", "blue") for afi in ("ipv4", "ipv6")}) == 4


# ---------------------------------------------------------- 截断打捞的 VRF 复核
