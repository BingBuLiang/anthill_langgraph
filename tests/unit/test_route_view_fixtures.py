r"""Pilot-B 真实回显（tests/fixtures/route_evidence.py）的确定性单测。

所有用例都从真实生产链路派生事实：`compile_read` → `parse_read` →
`containerlab_capabilities().interpret_payload`，绝不手造 `EvidenceRecord`。
配合 `adapter._normalize` 的 warning 归类与 `single_record_support` 的
跨视图不复用契约，钉住 §16 真实非 LLM 验收要求的各项语义。
"""

import json
from datetime import UTC, datetime

import pytest
from fixtures.route_evidence import (
    ACCEPTED_Q_RAW,
    ADVERTISED_RAW,
    BAD_PEER_WARNING_RAW,
    FIB_MAIN_RAW,
    IP_RIB_ABSENT_RAW,
    IP_RIB_FULL_RAW,
    IP_RIB_Q_PRESENT_RAW,
    LOC_RIB_RAW,
    RECEIVED_LIST_VARIANT_RAW,
    RECEIVED_RAW,
    SOFT_RECONFIG_WARNING_RAW,
    ip_route_request,
    parse_route_fixture,
    route_request,
)

from anthill.contracts.enums import (
    CoverageCompleteness,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import ObservationRecord
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    READ_IP_ROUTE,
    containerlab_capabilities,
)
from anthill.network.containerlab import Capture
from anthill.network.frr import RouteViewUnsupported, compile_read
from anthill.verification.args import ExistsArgs
from anthill.verification.checkers.core import single_record_support
from anthill.verification.objects import (
    BgpRouteIdentity,
    IpRouteIdentity,
)

DEVICE = "CE"
PEER = "192.0.2.6"
P = "10.10.10.0/24"
Q = "10.20.20.0/24"
EPOCHS = {"config_epoch": "C1", "state_epoch": "S1"}
EVALUATION = EvaluationContext(
    config_epoch="C1", state_epoch="S1", checker_model_version="test",
)


def _caps():
    return containerlab_capabilities()


def _interpret(request, raw):
    payload = parse_route_fixture(request, raw) | dict(EPOCHS)
    capability = _caps().get(request.operation)
    return capability.interpret_payload(request, payload)


def _single(evidence):
    (draft,) = evidence
    return draft


def _records_from(request, raw) -> tuple:
    r"""走真实 L2 装配：解释器把能力草稿绑定成完整 `EvidenceRecord`
    （版本、解析器版本、能力名不再手填）。"""
    payload = parse_route_fixture(request, raw) | dict(EPOCHS)
    interpreter = ObservationInterpreter(_caps())
    observation = ObservationRecord(
        observation_id=f"obs:{request.case_id}:{request.request_id}",
        request_id=request.request_id,
        case_id="case",
        device=request.device,
        operation=request.operation,
        status=ObservationStatus.SUCCEEDED,
        collected_at=datetime(2026, 11, 27, 0, 0, tzinfo=UTC),
        payload=payload,
        request=request,
    )
    result = interpreter.interpret_result(request, observation)
    return result, result.records


# --------------------------------------------------------------------------- #
# 逐 Peer BGP 路由视图：解析 + 能力解释（真实回显）
# --------------------------------------------------------------------------- #


def test_received_pre_policy_object_shape_both_prefixes_present() -> None:
    r"""f1v2 实测：received-routes 逐前缀为单对象，P、Q 都在收到的集合里。

    `filteredPrefixCounter=1` 表示 P 已被人向策略过滤，但 **pre-policy** 集合仍
    保有它——“收到”与“被受理”是两个事实，这正是逐 Peer 视图存在的意义。
    """
    for prefix in (P, Q):
        request = route_request(DEVICE, "adj_rib_in_pre_policy", prefix, peer=PEER)
        payload = parse_route_fixture(request, RECEIVED_RAW)
        assert payload["scope"]["table"] == "adj_rib_in_pre_policy"
        assert payload["scope"]["peer"] == PEER
        assert payload["scope"]["semantics"] == "exact_prefix"
        assert payload["completeness"] == "COMPLETE"
        draft = _single(_interpret(request, RECEIVED_RAW).evidence)
        assert draft.fact["present"] is True
        assert draft.fact["observed_prefixes"] == [prefix]


def test_received_pre_policy_list_variant_is_accepted() -> None:
    r"""部分 FRR 发行按路径数组回显 received-routes；两种形状都必须被解析。"""
    request = route_request(DEVICE, "adj_rib_in_pre_policy", P, peer=PEER)
    payload = parse_route_fixture(request, RECEIVED_LIST_VARIANT_RAW)
    assert [r["prefix"] for r in payload["routes"]] == [P]
    draft = _single(_interpret(request, RECEIVED_LIST_VARIANT_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == [P]


def test_advertised_view_present_only_when_prefix_is_advertised() -> None:
    r"""CE 只向 ISP 通告自己的 192.0.2.0/30；10.x 前缀不在 advertised 集合。"""
    present = route_request(DEVICE, "adj_rib_out", "192.0.2.0/30", peer=PEER)
    draft = _single(_interpret(present, ADVERTISED_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == ["192.0.2.0/30"]
    absent = route_request(DEVICE, "adj_rib_out", Q, peer=PEER)
    draft_absent = _single(_interpret(absent, ADVERTISED_RAW).evidence)
    assert draft_absent.fact["present"] is False
    assert "observed_prefixes" not in draft_absent.fact


def test_post_policy_accepted_requires_valid_bestpath_path() -> None:
    r"""post-policy 只在存在 valid+bestpath 的“被受理”路径时 present。"""
    request = route_request(DEVICE, "adj_rib_in_post_policy", Q, peer=PEER)
    payload = parse_route_fixture(request, ACCEPTED_Q_RAW)
    assert [r["prefix"] for r in payload["routes"]] == [Q]
    draft = _single(_interpret(request, ACCEPTED_Q_RAW).evidence)
    assert draft.fact["present"] is True
    # P 不在 accepted 集合里（被 deny-5 过滤）：post-policy 视图明确无 P。
    request_p = route_request(DEVICE, "adj_rib_in_post_policy", P, peer=PEER)
    draft_p = _single(_interpret(request_p, ACCEPTED_Q_RAW).evidence)
    assert draft_p.fact["present"] is False


def test_per_peer_covering_discovers_effective_route() -> None:
    r"""v4：逐 Peer 视图新增 `COVERING_PREFIXES`，回答“邻居是否通告了某条覆盖该主机的
    路由”。f1v2 实测：CE received 集合里有 10.10.10.0/24 / 10.20.20.0/24。

    这是真实实验中模型卡的根因（三次运行全用 10.10.10.10/32 EXACT 查逐 Peer 视图，
    凭证“/32 不在集合”误判“没人通告该地址”）。覆盖查询让它可以先发现覆盖 /24，
    再用 EXACT /24 复确认，不再误读。
    """
    host = "10.10.10.10/32"
    request = route_request(DEVICE, "adj_rib_in_pre_policy", host, peer=PEER,
                            semantics="covering_prefixes")
    payload = parse_route_fixture(request, RECEIVED_RAW)
    assert [r["prefix"] for r in payload["routes"]] == [P]
    draft = _single(_interpret(request, RECEIVED_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == [P]


def test_per_peer_covering_absent_host_is_authoritative_negative() -> None:
    r"""逐 Peer 覆盖查询没有任何匹配前缀时：`present=False`，配 COMPLETE 的能力
    可作负向（“该邻居没通告覆盖该主机的路由”），不是“没读到”。"""
    request = route_request(DEVICE, "adj_rib_in_pre_policy", "10.99.99.99/32",
                            peer=PEER, semantics="covering_prefixes")
    draft = _single(_interpret(request, RECEIVED_RAW).evidence)
    assert draft.fact["present"] is False
    assert "observed_prefixes" not in draft.fact


def test_per_peer_covering_post_policy_discriminates_p_vs_q() -> None:
    r"""决定性判别：accepted 集合只有 Q（10.20.20.0/24）。

    - 覆盖 10.20.20.10/32 → present True（Q 被受理，有覆盖路由）；
    - 覆盖 10.10.10.10/32 → present False（P 被入向策略拒，accepted 无覆盖路由）。
    区分“邻居通告了”（pre-policy 覆盖 present True）与“被受理了”（post-policy
    覆盖 present False）正是 import-policy 根因的闭环证据。
    """
    q_host = route_request(DEVICE, "adj_rib_in_post_policy", "10.20.20.10/32",
                           peer=PEER, semantics="covering_prefixes")
    q_draft = _single(_interpret(q_host, ACCEPTED_Q_RAW).evidence)
    assert q_draft.fact["present"] is True
    assert q_draft.fact["observed_prefixes"] == [Q]
    p_host = route_request(DEVICE, "adj_rib_in_post_policy", "10.10.10.10/32",
                           peer=PEER, semantics="covering_prefixes")
    p_draft = _single(_interpret(p_host, ACCEPTED_Q_RAW).evidence)
    assert p_draft.fact["present"] is False


def test_per_peer_more_specific_filters_inside_collection() -> None:
    r"""v4：逐 Peer 视图支持 `MORE_SPECIFIC_PREFIXES`（本地过滤更具体的路由）。

    received 集合有 10.10.10.0/24 与 10.20.20.0/24：查询 10.0.0.0/8 的更具体 →
    两条 /24 都在 → present True、observed 为两条；查询 172.16.0.0/12 的更具体 → 无。
    """
    broad = route_request(DEVICE, "adj_rib_in_pre_policy", "10.0.0.0/8",
                          peer=PEER, semantics="more_specific_prefixes")
    draft = _single(_interpret(broad, RECEIVED_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == [P, Q]
    narrow = route_request(DEVICE, "adj_rib_in_pre_policy", "172.16.0.0/12",
                           peer=PEER, semantics="more_specific_prefixes")
    draft_narrow = _single(_interpret(narrow, RECEIVED_RAW).evidence)
    assert draft_narrow.fact["present"] is False


def test_loc_rib_unchanged_semantics() -> None:
    r"""Loc-RIB 链路不受 Pilot-B 影响：Q 在最优路由里，P 缺席。"""
    request = route_request(DEVICE, "loc_rib", Q, semantics="covering_prefixes")
    payload = parse_route_fixture(request, LOC_RIB_RAW)
    assert payload["scope"]["table"] == "loc_rib"
    draft = _single(_interpret(request, LOC_RIB_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == [Q]


# --------------------------------------------------------------------------- #
# IP RIB / FIB：解析 + 能力解释（真实回显）
# --------------------------------------------------------------------------- #


def test_ip_rib_exact_absent_is_authoritative() -> None:
    r"""`show ip route <p> json` 对缺席前缀回 ``{}``：权威缺失，配 CLOSED_WORLD
    可构成负向证明，绝不能当成解析失败。"""
    request = ip_route_request(DEVICE, "ip_rib", P, "exact_prefix")
    payload = parse_route_fixture(request, IP_RIB_ABSENT_RAW)
    assert payload["routes"] == []
    draft = _single(_interpret(request, IP_RIB_ABSENT_RAW).evidence)
    assert draft.fact["present"] is False
    assert "observed_prefixes" not in draft.fact
    coverage = Coverage(
        domain=draft.coverage.domain,
        completeness=draft.coverage.completeness,
        negative_proof=draft.coverage.negative_proof,
    )
    assert coverage.completeness is CoverageCompleteness.COMPLETE
    assert coverage.negative_proof is NegativeProofStatus.CLOSED_WORLD


def test_ip_rib_exact_present_zebra_shape() -> None:
    r"""zebra 路径用 `prefix`（完整 CIDR）标识、没有 `network` 字段。"""
    request = ip_route_request(DEVICE, "ip_rib", Q, "exact_prefix")
    draft = _single(_interpret(request, IP_RIB_Q_PRESENT_RAW).evidence)
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == [Q]


def test_ip_rib_full_membership() -> None:
    r"""整张 RIB：目标前缀是否在表里由成员判定，不是“表非空”。"""
    request_q = ip_route_request(DEVICE, "ip_rib", Q, "full_table")
    draft_q = _single(_interpret(request_q, IP_RIB_FULL_RAW).evidence)
    assert draft_q.fact["present"] is True
    assert Q in draft_q.fact["observed_prefixes"]
    request_p = ip_route_request(DEVICE, "ip_rib", P, "full_table")
    draft_p = _single(_interpret(request_p, IP_RIB_FULL_RAW).evidence)
    assert draft_p.fact["present"] is False
    assert "observed_prefixes" not in draft_p.fact


def test_fib_membership_array_absent_prefix() -> None:
    r"""FIB 顶层是 JSON 数组；按 `dst` 成员判定。10.10.10.0/24 不在 FIB。

    默认路由 `dst == "default"` 归一化成 ``0.0.0.0/0`` 参与枚举：默认路由是否安装
    是转发平面的真实事实，不能被当作“无法识别”丢弃，也不能在成员判定里缺席。
    """
    request_q = ip_route_request(DEVICE, "fib", Q, "full_table")
    draft_q = _single(_interpret(request_q, FIB_MAIN_RAW).evidence)
    assert draft_q.fact["present"] is True
    assert Q in draft_q.fact["observed_prefixes"]
    assert "0.0.0.0/0" in draft_q.fact["observed_prefixes"]
    request_p = ip_route_request(DEVICE, "fib", P, "full_table")
    draft_p = _single(_interpret(request_p, FIB_MAIN_RAW).evidence)
    assert draft_p.fact["present"] is False
    assert "observed_prefixes" not in draft_p.fact


def test_ip_route_facts_carry_distinct_proof_domain() -> None:
    r"""ip_rib 与 fib 是不同证明域，跟 BGP Loc-RIB 也不相混。"""
    q_iprib = ip_route_request(DEVICE, "ip_rib", Q, "exact_prefix")
    q_fib = ip_route_request(DEVICE, "fib", Q, "full_table")
    iprib_domain = _single(_interpret(q_iprib, IP_RIB_Q_PRESENT_RAW).evidence).coverage.domain
    fib_domain = _single(_interpret(q_fib, FIB_MAIN_RAW).evidence).coverage.domain
    assert iprib_domain != fib_domain
    assert iprib_domain.startswith("[" + json.dumps("IP_ROUTE"))
    assert fib_domain.startswith("[" + json.dumps("IP_ROUTE"))


# --------------------------------------------------------------------------- #
# warning / 视图不可用
# --------------------------------------------------------------------------- #


def test_soft_reconfig_warning_raises_route_view_unsupported() -> None:
    r"""未开启 inbound soft-reconfiguration 时 FRR 只回 warning。这是“视图不可用”，
    不是“没有路由”；解析层抛 `RouteViewUnsupported`。"""
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q, peer=PEER)
    with pytest.raises(RouteViewUnsupported):
        parse_route_fixture(request, SOFT_RECONFIG_WARNING_RAW)


def test_adapter_normalize_soft_reconfig_warning_is_unsupported() -> None:
    r"""适配器把 `RouteViewUnsupported` 归为 `UNSUPPORTED`，解释器映射为
    `EvidenceReadStatus.UNSUPPORTED`（查询不了，不是查不到）。"""
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q, peer=PEER)
    command = compile_read(request)
    parsed, status, error = ContainerlabReadGateway._normalize(
        command,
        Capture(
            stdout=SOFT_RECONFIG_WARNING_RAW,
            stderr=b"% Can't open configuration file /etc/frr/vtysh.conf.\\n",
            exit_code=0,
            status="SUCCESS",
        ),
        raw_only=False,
    )
    assert parsed == {}
    assert status == "UNSUPPORTED"
    assert "soft reconfiguration" in (error or "")


def test_adapter_normalize_bad_peer_warning_is_failed() -> None:
    r"""FRR 明确报邻居不存在时，错误码贯通至证据解释结果。"""
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q, peer="192.0.2.99")
    command = compile_read(request)
    parsed, status, error = ContainerlabReadGateway._normalize(
        command,
        Capture(stdout=BAD_PEER_WARNING_RAW, stderr=b"", exit_code=0, status="SUCCESS"),
        raw_only=False,
    )
    assert parsed == {}
    assert status == "FAILED"
    assert error == "PEER_NOT_FOUND"
    observation = ObservationRecord(
        observation_id="obs:bad-peer", request_id=request.request_id,
        case_id=request.case_id, device=request.device, operation=request.operation,
        status=ObservationStatus.SUCCEEDED, collected_at=datetime.now(UTC),
        payload=parsed, request=request, normalization_status=status,
        normalization_error=error,
    )
    result = ObservationInterpreter(_caps()).interpret_result(request, observation)
    assert result.error_code == "PEER_NOT_FOUND"
    assert not result.records


@pytest.mark.parametrize("raw", [
    b'{}',
    b'{"warning":"No such neighbor in this view/vrf; other failure"}',
    b'{"warning":"No such neighbor in this view/vrf","error":"other failure"}',
    b'not json',
])
def test_other_peer_errors_are_not_peer_not_found(raw: bytes) -> None:
    request = route_request(DEVICE, "adj_rib_in_post_policy", Q, peer=PEER)
    _, status, error = ContainerlabReadGateway._normalize(
        compile_read(request), Capture(stdout=raw, stderr=b"", exit_code=0, status="SUCCESS"),
        raw_only=False,
    )
    assert status == "FAILED"
    assert error == "DEVICE_OUTPUT_UNRECOGNISED"


def test_peer_detail_explicit_missing_warning() -> None:
    from anthill.contracts.network import ReadRequest, ReadScope
    from anthill.network.capabilities import READ_BGP_PEER

    request = ReadRequest(
        request_id="peer-missing", case_id="case", device=DEVICE,
        operation=READ_BGP_PEER, scope=ReadScope(vrf="default", afi_safi="ipv4"),
        args={"peer": PEER},
    )
    _, status, error = ContainerlabReadGateway._normalize(
        compile_read(request),
        Capture(stdout=BAD_PEER_WARNING_RAW, stderr=b"", exit_code=0, status="SUCCESS"),
        raw_only=False,
    )
    assert (status, error) == ("FAILED", "PEER_NOT_FOUND")


# --------------------------------------------------------------------------- #
# 能力契约：视图 ↔ Peer 编排
# --------------------------------------------------------------------------- #


def test_per_peer_view_requires_peer_in_capability() -> None:
    capability = _caps().get(READ_BGP_ROUTE)
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q)
    # 能力侧在 scope 编排层就用通用参数错误拒绝（逐 Peer 视图必需 peer）；
    # 编译侧给出明确的原因。
    with pytest.raises(ContractViolation):
        capability.validate_request(request)
    with pytest.raises(ContractViolation, match="peer"):
        compile_read(request)


def test_loc_rib_forbids_peer_in_capability() -> None:
    capability = _caps().get(READ_BGP_ROUTE)
    request = route_request(DEVICE, "loc_rib", Q, peer=PEER)
    with pytest.raises(ContractViolation):
        capability.validate_request(request)
    with pytest.raises(ContractViolation, match="peer argument is not allowed"):
        compile_read(request)


def test_per_peer_view_accepts_covering_but_rejects_full_table() -> None:
    r"""逐 Peer 视图的语义面（v4）放宽为精确/覆盖/更具体三种：

    - `COVERING_PREFIXES` 允许：`10.10.10.10/32 ⊆ 10.10.10.0/24` 可在“收到的集合”
      里直接取证，避免把“精确 /32 不在集合”误读成“没人通告该地址”；
    - `FULL_TABLE` 仍拒绝：整集合非空 ≠ 目标存在，绝不把“集合非空”当“目标在”。
    """
    capability = _caps().get(READ_BGP_ROUTE)
    covering = route_request(DEVICE, "adj_rib_in_pre_policy", "10.10.10.10/32", peer=PEER,
                             semantics="covering_prefixes")
    capability.validate_request(covering)  # must not raise
    full = route_request(DEVICE, "adj_rib_in_pre_policy", Q, peer=PEER,
                         semantics="full_table")
    with pytest.raises(ContractViolation):
        capability.validate_request(full)


def test_ip_route_rejects_non_default_vrf() -> None:
    request = ip_route_request(DEVICE, "ip_rib", Q, "exact_prefix", vrf="blue")
    with pytest.raises(ContractViolation, match="default VRF"):
        compile_read(request)


def test_ip_rib_exact_is_expressible_but_unsupported_semantics() -> None:
    r"""COVERING/MORE_SPECIFIC/LONGEST 不在 READ_IP_ROUTE 支持面：能力校验拒绝，
    而不是退回一次退化查询。"""
    capability = _caps().get(READ_IP_ROUTE)
    request = ip_route_request(DEVICE, "ip_rib", "10.10.10.10/32", "covering_prefixes")
    with pytest.raises(UnsupportedCapability):
        capability.validate_request(request)


# --------------------------------------------------------------------------- #
# 跨视图不复用：pre-policy / ip_rib / fib 证据不能顶替 Loc-RIB 断言
# --------------------------------------------------------------------------- #


def test_pre_policy_evidence_never_satisfies_a_loc_rib_claim() -> None:
    r"""逐 Peer 视图的证据落在另一个证明域（多了 Peer 段、语义 EXACT）：不能当作
    Loc-RIB 之上的存在见证。"""
    loc_rib_identity = BgpRouteIdentity(
        device=DEVICE, vrf="default", afi_safi="ipv4", prefix=Q, table="loc_rib"
    )
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q, peer=PEER)
    _, (record,) = _records_from(request, RECEIVED_RAW)
    support, reason = single_record_support(
        record,
        loc_rib_identity,
        ExistsArgs(selection="selected"),
        EVALUATION,
        case_id="case",
        parser_versions={record.parser_version},
    )
    assert support is None
    assert reason == "APPLICABILITY.SUBJECT_MISMATCH"


def test_ip_route_evidence_never_satisfies_a_loc_rib_claim() -> None:
    r"""IP RIB 是独立对象类型，域以 IP_ROUTE 开头：与 BGP Loc-RIB 证明域正交。"""
    loc_rib_identity = BgpRouteIdentity(
        device=DEVICE, vrf="default", afi_safi="ipv4", prefix=Q, table="loc_rib"
    )
    request = ip_route_request(DEVICE, "ip_rib", Q, "exact_prefix")
    _, (record,) = _records_from(request, IP_RIB_Q_PRESENT_RAW)
    support, reason = single_record_support(
        record,
        loc_rib_identity,
        ExistsArgs(selection="selected"),
        EVALUATION,
        case_id="case",
        parser_versions={record.parser_version},
    )
    assert support is None
    assert reason == "APPLICABILITY.SUBJECT_MISMATCH"


def test_fib_evidence_never_satisfies_an_ip_rib_claim() -> None:
    r"""FIB 的安装事实（转发平面）不能证明 zebra IP RIB 里有最优路径——两个域分开。"""
    ip_rib_identity = IpRouteIdentity(
        device=DEVICE, vrf="default", afi_safi="ipv4", prefix=Q, table="ip_rib"
    )
    request = ip_route_request(DEVICE, "fib", Q, "full_table")
    _, (record,) = _records_from(request, FIB_MAIN_RAW)
    support, reason = single_record_support(
        record,
        ip_rib_identity,
        ExistsArgs(selection="selected"),
        EVALUATION,
        case_id="case",
        parser_versions={record.parser_version},
    )
    assert support is None
    assert reason == "APPLICABILITY.SUBJECT_MISMATCH"
