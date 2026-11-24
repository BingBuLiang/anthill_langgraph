r"""Step 1-a：单邻居精确读取（`READ_BGP_PEER`）。

这些用例固定五件事：

1. **精确选择子**：命令里必须出现请求的邻居地址；`peer` 是唯一定位条件；
2. **VRF 写法分两种**：默认 VRF 用文档化简写，非默认 VRF 用显式选择器；
3. **命令串不接受自由文本**：VRF 名必须是合法标识符，邻居必须是单个规范 IP；
4. **回显身份必须对齐**：查询 A 却返回 B 的状态时，不形成任何观测事实；
   实测 FRR 以邻居地址作为唯一顶层键，两个键或空对象都拒绝；
5. **截断仍可保留有效见证**：但必须以“目标 Peer 的唯一顶层键/身份字段”为前提，
   而不是在文本里看见 `Established` 就算数。
"""

from __future__ import annotations

import json

import pytest

from anthill.contracts.enums import (
    BgpPeerState,
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import (
    READ_BGP_PEER,
    READ_BGP_PEER_STATUS,
    BgpPeerReadCapability,
    BgpPeerScope,
    BgpPeerSessionScope,
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.network.frr import (
    compile_read,
    parse_read,
    salvage_truncated_read,
)
from anthill.verification.facts import PEER_EQUALS_ATTRIBUTES, BgpPeerFact, peer_attribute_snapshot
from anthill.verification.objects import BgpSessionState

PEER = "192.0.2.2"
CASE = "case-peer"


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


def detail(*, peer: str = PEER, **overrides) -> bytes:
    r"""按**实测** FRR 形状构造单邻居详情：顶层键就是 Peer 地址。

    2026-11-22 在 ebgp-evidence-p0 上核对过：没有顶层 ``peer`` 字段，
    重置原因叫 ``lastResetDueTo``，还带大量与本轮事实无关的计时器/统计字段。
    """
    body = {
        "remoteAs": 65001,
        "localAs": 65000,
        "bgpState": "Established",
        "lastResetDueTo": "Cease/Administrative Shutdown",
        "vrfName": "default",
        "vrfId": 0,
        "bgpTimerLastRead": 17857000,
        "messageStats": {"opensSent": 0},
    }
    body.update(overrides)
    return json.dumps({peer: body}).encode()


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


def test_summary_accepts_non_default_vrf_with_explicit_selector() -> None:
    # 邻居摘要与路由查询一样，VRF 保留显式写法（含 default），并接受非默认 VRF：
    # 模板能力不再是“只写 default VRF / IPv4”，默认作用域属于部署层。
    summary = ReadRequest(
        request_id="s",
        case_id="c",
        device="CE",
        operation="READ_BGP_PEER_STATUS",
        scope=ReadScope(vrf="blue", afi_safi="ipv4"),
    )

    command = compile_read(summary)

    assert command.command == "show bgp vrf blue ipv4 unicast summary json"
    assert command.vrf == "blue"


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

    payload = parse_read(command, json.dumps({PEER: {"bgpState": "Active"}}).encode())

    assert payload["remote_as"] is None
    assert payload["local_as"] is None
    assert payload["last_reset_reason"] is None
    assert payload["bgp_state"] == "Active"


def test_empty_reset_reason_is_not_a_reason() -> None:
    command = compile_read(request())

    payload = parse_read(command, detail(lastResetDueTo=""))

    assert payload["last_reset_reason"] is None


def test_deployed_frr_detail_shape_is_accepted() -> None:
    r"""真实镜像回显（截取关键字段）：顶层键是地址，其余字段必须被忽略。"""
    raw = json.dumps(
        {
            "192.0.2.6": {
                "remoteAs": 65020,
                "localAs": 65010,
                "bgpState": "Active",
                "lastResetDueTo": "Waiting for NHT",
                "lastResetCode": 27,
                "gracefulRestartInfo": {"endOfRibSend": {}},
                "addressFamilyInfo": {"ipv4Unicast": {"acceptedPrefixCounter": 0}},
                "messageStats": {"opensSent": 0},
            }
        }
    ).encode()
    command = compile_read(request(args={"peer": "192.0.2.6"}))

    payload = parse_read(command, raw)

    assert payload["peer"] == "192.0.2.6"
    assert payload["bgp_state"] == "Active"
    assert payload["remote_as"] == 65020
    assert payload["local_as"] == 65010
    assert payload["last_reset_reason"] == "Waiting for NHT"
    assert payload["completeness"] == str(CoverageCompleteness.COMPLETE)


def test_response_for_another_peer_is_rejected() -> None:
    command = compile_read(request())

    with pytest.raises(ValueError, match="not the requested peer"):
        parse_read(command, detail(peer="192.0.2.9"))


@pytest.mark.parametrize(
    "body",
    [
        {},
        {PEER: {"bgpState": "Established"}, "192.0.2.9": {"bgpState": "Active"}},
        {PEER: "Active"},
    ],
)
def test_detail_without_one_unambiguous_peer_is_rejected(body) -> None:
    command = compile_read(request())

    # 空对象、两个邻居键、记录体不是对象：三种都不能确定“就是被请求的那一个”。
    with pytest.raises(ValueError, match="BGP peer detail"):
        parse_read(command, json.dumps(body).encode())


@pytest.mark.parametrize(
    "overrides",
    [
        {"bgpState": None},
        {"bgpState": "Up"},
        {"remoteAs": "65001"},
        {"remoteAs": 0},
        {"localAs": 2**32},
        {"lastResetDueTo": 42},
        {"vrfName": "blue"},
        {"vrfId": "0"},
        {"lastResetDueTo": "one", "lastResetReason": "another"},
    ],
)
def test_unrecognisable_detail_fields_fail_closed(overrides) -> None:
    command = compile_read(request())
    body = json.loads(detail())[PEER]
    body.update(overrides)

    with pytest.raises(ValueError):
        parse_read(command, json.dumps({PEER: body}).encode())


def test_vrf_echo_is_optional_but_must_match_when_present() -> None:
    command = compile_read(request(vrf="blue"))
    body = {PEER: {"bgpState": "Established"}}

    # 单邻居详情不一定回显 VRF；作用域由已校验的 argv 保证，而不是伪造“已确认”。
    assert parse_read(command, json.dumps(body).encode())["vrf"] == "blue"


# --------------------------------------------------------------- truncated output


def test_truncated_detail_preserves_a_valid_state_witness() -> None:
    command = compile_read(request())
    # 实测形状：顶层键就是 Peer 地址，后面跟着未闭合的数字字段。
    raw = (
        b'{\n  "192.0.2.2":{\n    "bgpState":"Established",\n'
        b'    "remoteAs":6500'
    )

    payload = salvage_truncated_read(command, raw)

    assert payload is not None
    assert payload["peer"] == PEER
    assert payload["bgp_state"] == "Established"
    # 截断输出永远不能证明覆盖完整；数字字段无法证明闭合，因此留空。
    assert payload["completeness"] == str(CoverageCompleteness.PARTIAL)
    assert payload["remote_as"] is None
    assert payload["last_reset_reason"] is None


def test_truncated_closed_reset_reason_is_salvaged() -> None:
    command = compile_read(request())
    raw = (
        b'{\n  "192.0.2.2":{\n    "bgpState":"Active",\n'
        b'    "lastResetDueTo":"Waiting for NHT",\n    "remoteAs":6500'
    )

    payload = salvage_truncated_read(command, raw)

    assert payload is not None
    assert payload["last_reset_reason"] == "Waiting for NHT"


def test_truncated_keyed_text_without_the_target_peer_is_not_a_witness() -> None:
    command = compile_read(request())
    raw = b'{\n  "192.0.2.9":{\n    "bgpState":"Established",\n'

    # 顶层键是别的 Peer：状态再完整也不能当目标 Peer 的见证。
    assert salvage_truncated_read(command, raw) is None


def test_truncated_text_without_the_target_peer_is_not_a_witness() -> None:
    command = compile_read(request())
    raw = b'{"peer":"192.0.2.9","bgpState":"Established","remoteAs":65001'

    # 兼容形态（显式 peer 字段）下别的 Peer 已建立，同样不能当成目标 Peer 的见证。
    assert salvage_truncated_read(command, raw) is None


def test_truncated_state_without_closing_quote_is_not_a_witness() -> None:
    command = compile_read(request())
    raw = b'{\n  "192.0.2.2":{\n    "bgpState":"Establ'

    assert salvage_truncated_read(command, raw) is None


def test_truncated_text_with_several_peer_records_is_ambiguous() -> None:
    command = compile_read(request())

    # 同一段保留文本里出现多条邻居记录：无法判断状态属于哪一条，放弃。
    for raw in (
        b'{"peers":[{"peer":"192.0.2.2","bgpState":"Established"},'
        b'{"peer":"192.0.2.6","bgpState":"Active"}]',
        b'{\n "192.0.2.2":{"bgpState":"Established"},\n'
        b' "192.0.2.6":{"bgpState":"Active"',
    ):
        assert salvage_truncated_read(command, raw) is None


# ------------------------------------------------------------------- capability


def capability() -> BgpPeerReadCapability:
    return BgpPeerReadCapability(
        parser_version="frr/1", semantic_model_version="bgp-peer-session/1"
    )


def detail_payload(**overrides) -> dict:
    body = {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peer": PEER,
        "bgp_state": "Established",
        "remote_as": 65001,
        "local_as": 65000,
        "last_reset_reason": "Cease/Administrative Shutdown",
        "completeness": "COMPLETE",
    }
    body.update(overrides)
    return body


def test_capability_is_a_verification_read_not_a_discovery_tool() -> None:
    declared = capability()

    assert declared.operation == READ_BGP_PEER
    assert declared.required_parameters == ("peer",)
    # 必须先知道 Peer 才能读：允许它参与发现会让规划层以为可以靠它枚举邻居。
    assert declared.discovery_intents == frozenset()
    # 单对象读取不能证明对象不存在，这一条不接受配置。
    assert declared.negative_proof is NegativeProofStatus.OPEN_WORLD
    assert declared.response_model.__name__ == "BgpPeerDetailResponse"


def test_session_domain_is_not_the_neighbour_listing_domain() -> None:
    listing = BgpPeerScope(device="CE", vrf="default", afi_safi="ipv4")
    session = BgpPeerSessionScope(
        device="CE", vrf="default", afi_safi="ipv4", peer=PEER
    )

    assert session.domain == '["BGP_PEER","CE","default","ipv4","192.0.2.2"]'
    # 四段 vs 五段：一次枚举观测永远不会落进单 Peer 的证据域。
    assert session.domain != listing.domain
    assert listing.domain == '["BGP_PEER","CE","default","ipv4"]'


def test_established_peer_becomes_one_observed_session_fact() -> None:
    result = capability().interpret_payload(request(), detail_payload())

    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.coverage is not None
    assert result.coverage.completeness is CoverageCompleteness.COMPLETE
    assert result.coverage.negative_proof is NegativeProofStatus.OPEN_WORLD
    draft = result.evidence
    assert draft is not None
    assert draft.origin is EvidenceOrigin.OBSERVED_STATE
    assert draft.fact == {
        "peer": PEER,
        "session_state": "Established",
        "remote_as": 65001,
        "local_as": 65000,
        "last_reset_reason": "Cease/Administrative Shutdown",
    }
    # 事实必须能被 L3 的事实模型解释，否则 Checker 只能猜键。
    assert peer_attribute_snapshot(draft.fact) == BgpPeerFact(
        peer=PEER,
        session_state=BgpSessionState.ESTABLISHED,
        remote_as=65001,
        local_as=65000,
        last_reset_reason="Cease/Administrative Shutdown",
    )


def test_partial_detail_is_a_witness_but_not_a_complete_observation() -> None:
    result = capability().interpret_payload(
        request(), detail_payload(completeness="PARTIAL")
    )

    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence is not None
    assert result.evidence.fact["session_state"] == "Established"
    assert result.coverage is not None
    # 截断不能变成“Peer 不存在”的证明：闭域声明固定为 OPEN_WORLD。
    assert not result.coverage.can_prove_absence(result.coverage.domain)


def test_deleted_peer_does_not_become_a_state_fact() -> None:
    result = capability().interpret_payload(request(), detail_payload(bgp_state="Deleted"))

    # Deleted 是观测域的短暂标记，不是 FSM 状态；宁可 INCOMPLETE，也不写成状态。
    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence is None
    assert result.coverage is not None


def test_response_for_another_peer_is_rejected_by_the_capability() -> None:
    with pytest.raises(ContractViolation, match="does not match the requested peer"):
        capability().interpret_payload(request(), detail_payload(peer="192.0.2.9"))


@pytest.mark.parametrize("overrides", [{"vrf": "blue"}, {"afi_safi": "ipv6-unicast"}])
def test_response_outside_the_requested_scope_is_rejected(overrides) -> None:
    with pytest.raises(ContractViolation, match="outside the requested peer scope"):
        capability().interpret_payload(request(), detail_payload(**overrides))


def test_missing_peer_state_is_a_contract_violation_not_an_idle_peer() -> None:
    body = detail_payload()
    body.pop("bgp_state")

    with pytest.raises(ContractViolation, match="invalid BGP peer detail response"):
        capability().interpret_payload(request(), body)


def test_request_without_a_peer_is_rejected_before_execution() -> None:
    with pytest.raises(ContractViolation):
        capability().validate_request(request(args={}))


# ------------------------------------------------------------------ fact schema


def test_every_fsm_state_is_assertable_and_deleted_is_not() -> None:
    assert {state.value for state in BgpSessionState} == {
        state.value for state in BgpPeerState if state is not BgpPeerState.DELETED
    }


def test_fact_model_is_closed_and_rejects_deleted() -> None:
    assert peer_attribute_snapshot({"peer": PEER, "session_state": "Established"}) is not None
    # 多出的键说明产出方与本模型对不上：不静默忽略。
    assert peer_attribute_snapshot(
        {"peer": PEER, "session_state": "Established", "uptime": "1d"}
    ) is None
    # Deleted 不属于断言属性域。
    assert peer_attribute_snapshot({"peer": PEER, "session_state": "Deleted"}) is None


def test_only_session_state_is_checkable_by_equals_this_round() -> None:
    assert PEER_EQUALS_ATTRIBUTES == frozenset({"session_state"})
    # 能保存不等于能裁决：其余字段仍在事实模型里，但不在白名单。
    assert {"remote_as", "local_as", "last_reset_reason"} <= set(BgpPeerFact.model_fields)


# ------------------------------------------------------- observation → evidence


async def test_observation_becomes_evidence_in_the_session_domain() -> None:
    catalog = CapabilityRegistry([capability()])
    gateway = FakeReadGateway(
        {("CE", READ_BGP_PEER): FakeResponse(payload=detail_payload())}
    )
    read = request()

    observation = await gateway.read(read)
    result = ObservationInterpreter(catalog).interpret_result(read, observation)

    assert observation.status is ObservationStatus.SUCCEEDED
    assert result.status is EvidenceReadStatus.ACQUIRED
    (record,) = result.records
    assert record.subject_key == BgpPeerSessionScope(
        device="CE", vrf="default", afi_safi="ipv4", peer=PEER
    ).domain
    assert record.fact["session_state"] == "Established"
    assert record.origin is EvidenceOrigin.OBSERVED_STATE
    # 能力指纹必须绑定：否则下游无法找回同一个能力解释这份 fact。
    assert record.capability == READ_BGP_PEER
    assert record.parser_version == "frr/1"
    assert record.semantic_model_version == "bgp-peer-session/1"


async def test_deleted_state_produces_no_evidence_record() -> None:
    catalog = CapabilityRegistry([capability()])
    gateway = FakeReadGateway(
        {("CE", READ_BGP_PEER): FakeResponse(payload=detail_payload(bgp_state="Deleted"))}
    )
    read = request()

    observation = await gateway.read(read)
    result = ObservationInterpreter(catalog).interpret_result(read, observation)

    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.records == ()


def test_installed_capabilities_expose_both_peer_operations() -> None:
    operations = containerlab_capabilities().operations

    assert READ_BGP_PEER in operations
    assert READ_BGP_PEER_STATUS in operations
