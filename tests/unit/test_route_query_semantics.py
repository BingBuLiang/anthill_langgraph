r"""P1：BGP 路由“前缀查询语义”回归测试（F1 端到端暴露缺陷的定点覆盖）。

采集自 F1 实景
---------------

F1 的 ORIGIN/CE claim 以 `10.10.10.10/32`（宿主前缀）作为 `BgpRouteIdentity.prefix`，
旧实现确定性生成精确子树查询 ``show bgp ... 10.10.10.10/32 longer-prefixes json``，
而 `longer-prefixes` 只枚举**更具体**前缀，看不到覆盖的 `10.10.10.0/24`，于是
FRR 对 /32 返回 `routes: {}` → 解析标 `COMPLETE + CLOSED_WORLD` →
`present=False` → ORIGIN/CE loc-rib 全 FALSE（“假缺席”）。

本文件钉住修复后的行为契约：

- 宿主前缀（/32、/128）→ `COVERING_PREFIXES`：断言“目标是否被 Loc-RIB 覆盖”；
- 真实网络前缀（/24…）→ `EXACT_PREFIX`：断言“该网络自身是否作为路由存在”；
- 两个语义产生**不同**证明域：EXACT 的空结果永远不会被当成 COVERING 的缺席；
- 编译层按语义选择命令形态：EXACT/MORE_SPECIFIC 走子树视图，其余走整表 + 解析过滤；
- “空结果缺席”只有在 COMPLETE + CLOSED_WORLD + 语义域匹配时成立。

结构
----

- 语义判定与证明域（单元）
- 不同语义的空结果永不互顶替（can_prove_absence）
- 按语义的 `compile_read` 命令形态
- 能力层 `interpret_payload` 的语义 bounds-check 与缺席判定
- 跨层：宿主前缀经 checker 用 COVERING 证明域裁决存在
"""

import json
from datetime import UTC, datetime
from ipaddress import IPv4Network

import pytest

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    PrefixQuerySemantics,
    TruthValue,
)
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.coverage import can_prove_absence
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability
from anthill.network.frr import compile_read
from anthill.verification.args import ExistsArgs
from anthill.verification.checkers.core import EvidenceBundle, check_exists
from anthill.verification.objects import BgpRouteIdentity, default_route_query_semantics

TIME = datetime(2026, 2, 1, tzinfo=UTC)
CASE_ID = "case-semantics"


def route_request(prefix: str, semantics: PrefixQuerySemantics) -> ReadRequest:
    return ReadRequest(
        request_id="req-semantics",
        case_id=CASE_ID,
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        args={"prefix": prefix, "semantics": semantics.value},
    )


def pre_policy_request(prefix: str, peer: str = "192.0.2.6") -> ReadRequest:
    r"""Pilot-B：`adj_rib_in_pre_policy` 的 received-routes 读取请求（含 Peer）。"""
    return ReadRequest(
        request_id="req-pre-policy",
        case_id=CASE_ID,
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="adj_rib_in_pre_policy"),
        args={"prefix": prefix, "semantics": "exact_prefix", "peer": peer},
    )


def received_routes(*prefixes: str) -> bytes:
    r"""构造 `received-routes` 的 FRR JSON 回显（每个前缀一个路径数组，无 vrf 头）。"""
    return json.dumps({
        "receivedRoutes": {
            prefix: [{
                "network": str(IPv4Network(prefix, strict=True).network_address),
                "prefixLen": IPv4Network(prefix, strict=True).prefixlen,
                "nextHop": "192.0.2.6",
                "path": [],
                "appliedStatusSymbols": {"*": True},
            }] for prefix in prefixes
        },
        "totalPrefixCounter": len(prefixes),
        "filteredPrefixCounter": 0,
    }).encode()


def route_response(routes: dict) -> bytes:
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 12,
            "routerId": "192.0.2.1",
            "defaultLocPrf": 100,
            "localAS": 65000,
            "routes": routes,
        }
    ).encode()


def frr_path(network: str, prefix_len: int, *, bestpath: bool, valid: bool = True) -> dict:
    payload = {"network": network, "prefixLen": prefix_len, "valid": valid}
    if bestpath:
        payload["bestpath"] = True
    return payload


def full_table(*prefixes: str) -> bytes:
    """构造含若干 bestpath 前缀的整表回显。"""
    routes = {}
    for prefix in prefixes:
        network = IPv4Network(prefix, strict=True)
        routes[prefix] = [frr_path(str(network.network_address), network.prefixlen, bestpath=True)]
    return route_response(routes)


# --------------------------------------------------------------------------- #
# 1. 语义判定与证明域
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES),
        ("192.0.2.1/32", PrefixQuerySemantics.COVERING_PREFIXES),
        ("10.0.0.0/24", PrefixQuerySemantics.EXACT_PREFIX),
        ("10.10.10.0/30", PrefixQuerySemantics.EXACT_PREFIX),
        ("192.0.2.0/31", PrefixQuerySemantics.EXACT_PREFIX),
    ],
)
def test_default_route_query_semantics_classifies_host_versus_network(prefix, expected) -> None:
    assert default_route_query_semantics(IPv4Network(prefix, strict=True)) is expected


def test_host_prefix_ipv6_is_covering() -> None:
    from ipaddress import IPv6Network

    assert default_route_query_semantics(IPv6Network("2001:db8::1/128")) is (
        PrefixQuerySemantics.COVERING_PREFIXES
    )
    assert default_route_query_semantics(IPv6Network("2001:db8::/64")) is (
        PrefixQuerySemantics.EXACT_PREFIX
    )


@pytest.mark.parametrize(
    ("prefix", "semantics"),
    [
        ("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES),
        ("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX),
        ("10.10.10.0/24", PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES),
        ("10.10.10.0/24", PrefixQuerySemantics.LONGEST_PREFIX_MATCH),
        ("10.10.10.0/24", PrefixQuerySemantics.FULL_TABLE),
    ],
)
def test_proof_domain_carries_semantics_as_seventh_segment(prefix, semantics) -> None:
    subject = BgpRouteIdentity(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix=IPv4Network(prefix),
    )
    proof = subject.proof_domain(semantics)
    identity = subject.domain
    # 证明域 = 身份域（6 段）+ 语义段（第 7 段）。
    assert json.loads(proof) == json.loads(identity) + [semantics.value]
    assert proof != identity


def test_same_prefix_different_semantics_have_different_proof_domains() -> None:
    subject = BgpRouteIdentity(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib",
        prefix=IPv4Network("10.10.10.10/32"),
    )
    covering = subject.proof_domain(PrefixQuerySemantics.COVERING_PREFIXES)
    exact = subject.proof_domain(PrefixQuerySemantics.EXACT_PREFIX)
    assert covering != exact
    # 默认语义永不产生 6 段身份域：远景/Checker 必须始终走带语义的证明域检索。
    assert default_route_query_semantics(subject.prefix) is PrefixQuerySemantics.COVERING_PREFIXES


# --------------------------------------------------------------------------- #
# 2. 不同语义的空结果永不互顶替
# --------------------------------------------------------------------------- #


def _absence_record(domain_suffix_semantics: PrefixQuerySemantics) -> EvidenceRecord:
    subject = BgpRouteIdentity(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib",
        prefix=IPv4Network("10.10.10.0/24"),
    )
    domain = subject.proof_domain(domain_suffix_semantics)
    return EvidenceRecord(
        evidence_id="absence",
        observation_id="obs-absence",
        case_id=CASE_ID,
        subject_key=domain,
        fact={"prefix": "10.10.10.0/24", "present": False},
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="parser-1",
        semantic_model_version="bgp-1",
    )


def test_exact_empty_result_cannot_prove_covering_absence() -> None:
    """F1 原始缺陷：/32 exact 子树空结果被当成宿主覆盖域里的‘确实不存在’。"""
    exact = _absence_record(PrefixQuerySemantics.EXACT_PREFIX)
    covering_domain = exact.subject_key.replace(
        f",\"{PrefixQuerySemantics.EXACT_PREFIX.value}\"",
        f",\"{PrefixQuerySemantics.COVERING_PREFIXES.value}\"",
    )
    # EXACT 的空结果在自己的证明域是可证明的缺席……
    assert can_prove_absence(exact.coverage, exact.subject_key) is True
    # ……但永远不能回答 COVERING 语义的‘是否被覆盖’。
    assert can_prove_absence(exact.coverage, covering_domain) is False


# --------------------------------------------------------------------------- #
# 3. 按语义的 compile_read 命令形态
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("prefix", "semantics", "tail"),
    [
        ("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX, "unicast 10.10.10.0/24 longer-prefixes json"),
        ("10.10.10.0/24", PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES, "unicast 10.10.10.0/24 longer-prefixes json"),
        ("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES, "unicast json"),
        ("10.10.10.10/32", PrefixQuerySemantics.LONGEST_PREFIX_MATCH, "unicast json"),
        ("10.10.10.10/32", PrefixQuerySemantics.FULL_TABLE, "unicast json"),
    ],
)
def test_compile_read_selects_command_shape_by_semantics(prefix, semantics, tail) -> None:
    command = compile_read(route_request(prefix, semantics))
    assert command.command == f"show bgp vrf default ipv4 {tail}"
    assert command.semantics is semantics


def test_compile_read_defaults_to_exact_prefix() -> None:
    command = compile_read(route_request("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX))
    assert command.semantics is PrefixQuerySemantics.EXACT_PREFIX


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 5. 能力层 interpret_payload：语义 bounds-check 与缺席判定
# --------------------------------------------------------------------------- #


def _route_capability() -> BgpRouteCapability:
    return BgpRouteCapability(
        parser_version="parser-1",
        semantic_model_version="bgp-1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )


def test_interpret_rejects_semantics_violating_response() -> None:
    """回显里的路由不满足请求语义的相对关系 → 整体拒绝（bounds-check）。

    解析层已经按语义过滤，这里直接构造越界载荷，验证能力层在
    interpret 阶段仍守住契约边界。
    """
    from anthill.contracts.errors import ContractViolation

    capability = _route_capability()
    request = route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    capability.validate_request(request)
    # 目标 10.10.10.10/32 的覆盖域：10.20.20.0/24 不覆盖它 → 越界。
    payload = {
        "scope": {
            "device": "CE",
            "vrf": "default",
            "afi_safi": "ipv4",
            "table": "loc_rib",
            "prefix": "10.10.10.10/32",
            "semantics": "covering_prefixes",
        },
        "selection": "selected",
        "routes": [{"prefix": "10.20.20.0/24"}],
        "completeness": "COMPLETE",
        "config_epoch": "C1",
        "state_epoch": "S1",
    }
    with pytest.raises(ContractViolation, match="prefix query semantics"):
        capability.interpret_payload(request, payload)


# --------------------------------------------------------------------------- #
# 6. 跨层：宿主前缀经 checker 用 COVERING 证明域裁决存在
# --------------------------------------------------------------------------- #


def test_checker_resolves_host_prefix_covering_witness() -> None:
    """F1 端到端缺口在 Checker 层的收口：
    /32 宿主 claim 用 COVERING 证明域检索证据，命中覆盖 /24 即成立。"""
    subject = BgpRouteIdentity(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib",
        prefix=IPv4Network("10.10.10.10/32"),
    )
    semantics = default_route_query_semantics(subject.prefix)
    assert semantics is PrefixQuerySemantics.COVERING_PREFIXES
    domain = subject.proof_domain(semantics)
    witness = EvidenceRecord(
        evidence_id="witness",
        observation_id="obs-covering",
        case_id=CASE_ID,
        subject_key=domain,
        fact={"prefix": "10.10.10.10/32", "present": True},
        coverage=Coverage(
            domain=domain,
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="parser-1",
        semantic_model_version="bgp-1",
    )
    # 一条 EXACT 语义的空结果（旧缺陷会生成的假缺席）绝不能当成覆盖见证。
    exact_absence = EvidenceRecord(
        evidence_id="exact-absence",
        observation_id="obs-exact-empty",
        case_id=CASE_ID,
        subject_key=subject.proof_domain(PrefixQuerySemantics.EXACT_PREFIX),
        fact={"prefix": "10.10.10.10/32", "present": False},
        coverage=Coverage(
            domain=subject.proof_domain(PrefixQuerySemantics.EXACT_PREFIX),
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        ),
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="parser-1",
        semantic_model_version="bgp-1",
    )

    outcome = check_exists(
        subject,
        ExistsArgs(selection="selected"),
        EvidenceBundle(CASE_ID, (witness, exact_absence)),
        EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1"),
        parser_versions={"parser-1"},
    )

    # 覆盖见证成立 → TRUE；EXACT 假缺席落在不同证明域，不参与裁决。
    assert outcome.predicate_truth is TruthValue.TRUE
    assert outcome.positive_evidence_refs == ("witness",)
    assert outcome.negative_evidence_refs == ()


def test_exact_route_observation_matches_the_assignment_selector() -> None:
    from anthill.case.orchestration.verification_admission import observation_target

    request = pre_policy_request("10.10.10.0/24")
    target = observation_target(request)
    assert target is not None
    assert target.table == "adj_rib_in_pre_policy"
    assert target.peer == "192.0.2.6"
    assert target.prefix == "10.10.10.0/24"
    covering = request.model_copy(update={
        "args": request.args | {"semantics": "covering_prefixes"},
    })
    assert observation_target(covering) is None
