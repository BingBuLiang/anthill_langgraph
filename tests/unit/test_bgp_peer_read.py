r"""Step 1-a：单邻居精确读取（`READ_BGP_PEER`）。

这些用例固定五件事：

1. **精确选择子**：命令里必须出现请求的邻居地址；`peer` 是唯一定位条件；
2. **VRF 写法分两种**：默认 VRF 用文档化简写，非默认 VRF 用显式选择器；
3. **命令串不接受自由文本**：VRF 名必须是合法标识符，邻居必须是单个规范 IP；
4. **回显身份必须对齐**：查询 A 却返回 B 的状态时，不形成任何观测事实；
5. **截断仍可保留有效见证**：但必须以“目标 Peer 的唯一身份字段”为前提，
   而不是在文本里看见 `Established` 就算数。
"""

from __future__ import annotations

import json

import pytest

from anthill.contracts.enums import CoverageCompleteness
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.frr import (
    READ_BGP_PEER,
    compile_read,
    parse_read,
    salvage_truncated_read,
)

PEER = "192.0.2.2"


def request(
    *, vrf: str | None = "default", afi_safi: str | None = "ipv4", args=None
) -> ReadRequest:
    return ReadRequest(
        request_id="peer-1",
        case_id="case-peer",
        device="CE",
        operation=READ_BGP_PEER,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi),
        args={"peer": PEER} if args is None else args,
    )


def detail(**overrides) -> bytes:
    body = {
        "peer": PEER,
        "vrfName": "default",
        "vrfId": 0,
        "bgpState": "Established",
        "remoteAs": 65001,
        "localAs": 65000,
        "lastResetReason": "Cease/Administrative Shutdown",
    }
    body.update(overrides)
    return json.dumps(body).encode()


# ------------------------------------------------------------------- compilation


def test_default_vrf_uses_the_documented_short_form() -> None:
    command = compile_read(request())

    assert command.command == f"show bgp neighbors {PEER} json"
    assert command.argv() == (
        "vtysh",
        "-d",
        "bgpd",
        "-c",
        f"show bgp neighbors {PEER} json",
    )
    # Peer 是编译进命令的身份，不是解析时再猜的过滤条件。
    assert str(command.peer) == PEER
    assert command.vrf == "default"


def test_non_default_vrf_uses_the_explicit_selector() -> None:
    command = compile_read(request(vrf="blue"))

    # 不要求所有 FRR 版本都接受 `vrf default` 统一写法：非默认 VRF 用显式选择器。
    assert command.command == f"show bgp vrf blue neighbors {PEER} json"


@pytest.mark.parametrize(
    "args",
    [{}, {"peer": PEER, "afi_safi": "ipv4"}, {"prefix": "192.0.2.0/24"}],
)
def test_peer_argument_is_required_and_exclusive(args) -> None:
    with pytest.raises(ContractViolation):
        compile_read(request(args=args))


@pytest.mark.parametrize("peer", ["192.0.2.2/32", "192.0.2.2 192.0.2.3", "not-an-ip", ""])
def test_peer_must_be_a_single_canonical_address(peer) -> None:
    with pytest.raises(ContractViolation):
        compile_read(request(args={"peer": peer}))


@pytest.mark.parametrize("vrf", ["default;show version", "blue vrf", "blue\n", "a" * 65])
def test_vrf_must_be_a_plain_cli_identifier(vrf) -> None:
    # 命令不经过 shell，但仍不能让空格/分号进入 vtysh 的文本。
    with pytest.raises(ContractViolation):
        compile_read(request(vrf=vrf))


@pytest.mark.parametrize(
    ("vrf", "afi_safi"),
    [(None, "ipv4"), ("default", None), ("default", "ipv4-multicast")],
)
def test_scope_must_be_explicit_and_known(vrf, afi_safi) -> None:
    with pytest.raises(ContractViolation):
        compile_read(request(vrf=vrf, afi_safi=afi_safi))


def test_ipv6_peer_address_is_accepted_without_prefix_guessing() -> None:
    command = compile_read(
        request(afi_safi="ipv6", args={"peer": "2001:db8::2"})
    )

    assert command.command == "show bgp neighbors 2001:db8::2 json"
    assert command.afi_safi == "ipv6"


def test_route_and_summary_templates_stay_restricted_to_default_vrf() -> None:
    # 扩大单邻居读取的 VRF 支持，不等于顺手放宽其他两个操作。
    summary = ReadRequest(
        request_id="s",
        case_id="c",
        device="CE",
        operation="READ_BGP_PEER_STATUS",
        scope=ReadScope(vrf="blue", afi_safi="ipv4"),
    )
    with pytest.raises(UnsupportedCapability):
        compile_read(summary)


# ---------------------------------------------------------------------- parsing


def test_detail_payload_is_normalised_for_the_capability_contract() -> None:
    command = compile_read(request())

    payload = parse_read(command, detail())

    assert payload == {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peer": PEER,
        "bgp_state": "Established",
        "remote_as": 65001,
        "local_as": 65000,
        "last_reset_reason": "Cease/Administrative Shutdown",
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def test_optional_fields_may_be_absent_but_are_never_invented() -> None:
    command = compile_read(request())

    payload = parse_read(command, json.dumps({"peer": PEER, "bgpState": "Active"}).encode())

    assert payload["remote_as"] is None
    assert payload["local_as"] is None
    assert payload["last_reset_reason"] is None
    assert payload["bgp_state"] == "Active"


def test_empty_reset_reason_is_not_a_reason() -> None:
    command = compile_read(request())

    payload = parse_read(command, detail(lastResetReason=""))

    assert payload["last_reset_reason"] is None


def test_response_for_another_peer_is_rejected() -> None:
    command = compile_read(request())

    with pytest.raises(ValueError, match="not the requested peer"):
        parse_read(command, detail(peer="192.0.2.9"))


def test_missing_peer_echo_is_rejected() -> None:
    command = compile_read(request())
    body = json.loads(detail())
    body.pop("peer")

    with pytest.raises(ValueError, match="does not echo the peer identity"):
        parse_read(command, json.dumps(body).encode())


@pytest.mark.parametrize(
    "overrides",
    [
        {"bgpState": None},
        {"bgpState": "Up"},
        {"remoteAs": "65001"},
        {"remoteAs": 0},
        {"localAs": 2**32},
        {"lastResetReason": 42},
        {"vrfName": "blue"},
        {"vrfId": "0"},
    ],
)
def test_unrecognisable_detail_fields_fail_closed(overrides) -> None:
    command = compile_read(request())
    body = json.loads(detail())
    body.update(overrides)

    with pytest.raises(ValueError):
        parse_read(command, json.dumps(body).encode())


def test_vrf_echo_is_optional_but_must_match_when_present() -> None:
    command = compile_read(request(vrf="blue"))
    body = {"peer": PEER, "bgpState": "Established"}

    # 单邻居详情不一定回显 VRF；作用域由已校验的 argv 保证，而不是伪造“已确认”。
    assert parse_read(command, json.dumps(body).encode())["vrf"] == "blue"


# --------------------------------------------------------------- truncated output


def test_truncated_detail_preserves_a_valid_state_witness() -> None:
    command = compile_read(request())
    raw = (
        b'{"peer":"192.0.2.2","bgpState":"Established","remoteAs":6500'
        b'1,"lastResetReason":"Cease/Admin'
    )

    payload = salvage_truncated_read(command, raw)

    assert payload is not None
    assert payload["peer"] == PEER
    assert payload["bgp_state"] == "Established"
    # 截断输出永远不能证明覆盖完整；数字字段无法证明闭合，因此留空。
    assert payload["completeness"] == str(CoverageCompleteness.PARTIAL)
    assert payload["remote_as"] is None
    assert payload["last_reset_reason"] is None


def test_truncated_text_without_the_target_peer_is_not_a_witness() -> None:
    command = compile_read(request())
    raw = b'{"peer":"192.0.2.9","bgpState":"Established","remoteAs":65001'

    # 别的 Peer 已建立，不能当成目标 Peer 的见证。
    assert salvage_truncated_read(command, raw) is None


def test_truncated_state_without_closing_quote_is_not_a_witness() -> None:
    command = compile_read(request())
    raw = b'{"peer":"192.0.2.2","bgpState":"Establ'

    assert salvage_truncated_read(command, raw) is None


def test_truncated_text_with_several_peer_records_is_ambiguous() -> None:
    command = compile_read(request())
    raw = (
        b'{"peers":[{"peer":"192.0.2.2","bgpState":"Established"},'
        b'{"peer":"192.0.2.6","bgpState":"Active"}]'
    )

    # 同一段保留文本里出现多条邻居记录：无法判断状态属于哪一条，放弃。
    assert salvage_truncated_read(command, raw) is None
