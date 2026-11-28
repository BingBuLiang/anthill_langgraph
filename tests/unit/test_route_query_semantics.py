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
- 按语义的 `parse_read` 过滤（含 F1 核心回归：/32 COVERING 读到 /24）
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
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability
from anthill.network.frr import compile_read, parse_read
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
# 4. 按语义的 parse_read 过滤
# --------------------------------------------------------------------------- #


def test_parse_covering_exists_reads_the_covering_network() -> None:
    """F1 核心回归：/32 宿主前缀 COVERING 查询必须能看到覆盖它的 10.10.10.0/24。

    整表回显包含无关前缀 10.20.20.0/24；解析层应按 COVERING 语义只保留覆盖
    目标 10.10.10.10/32 的前缀。
    """
    command = compile_read(
        route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    )
    payload = parse_read(
        command, full_table("10.10.10.0/24", "10.20.20.0/24")
    )

    assert payload["scope"]["semantics"] == PrefixQuerySemantics.COVERING_PREFIXES.value
    assert payload["scope"]["prefix"] == "10.10.10.10/32"
    # 命中覆盖该目标的前缀；无关的 10.20.20.0/24 被按语义跳过。
    assert payload["routes"] == [{"prefix": "10.10.10.0/24"}]
    assert payload["completeness"] == "COMPLETE"


def test_parse_exact_keeps_exactly_the_requested_prefix() -> None:
    command = compile_read(
        route_request("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX)
    )
    payload = parse_read(
        command,
        route_response(
            {
                "10.10.10.0/24": [frr_path("10.10.10.0", 24, bestpath=True)],
                "10.10.10.0/25": [frr_path("10.10.10.0", 25, bestpath=True)],
            }
        ),
    )
    assert payload["scope"]["semantics"] == PrefixQuerySemantics.EXACT_PREFIX.value
    assert payload["routes"] == [{"prefix": "10.10.10.0/24"}]


def test_parse_more_specific_excludes_the_target_itself() -> None:
    command = compile_read(
        route_request("10.10.10.0/24", PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES)
    )
    payload = parse_read(
        command,
        route_response(
            {
                "10.10.10.0/24": [frr_path("10.10.10.0", 24, bestpath=True)],
                "10.10.10.0/25": [frr_path("10.10.10.0", 25, bestpath=True)],
                "10.10.10.0/26": [frr_path("10.10.10.0", 26, bestpath=True)],
            }
        ),
    )
    # 更具体语义 = 目标真子前缀；目标自身（/24）不属于结果集合。
    assert payload["routes"] == [
        {"prefix": "10.10.10.0/25"},
        {"prefix": "10.10.10.0/26"},
    ]


def test_parse_longest_prefix_match_keeps_only_the_longest_covering() -> None:
    command = compile_read(
        route_request("10.10.10.10/32", PrefixQuerySemantics.LONGEST_PREFIX_MATCH)
    )
    payload = parse_read(
        command, full_table("10.0.0.0/8", "10.10.0.0/16", "10.10.10.0/24")
    )
    assert payload["routes"] == [{"prefix": "10.10.10.0/24"}]


def test_parse_full_table_keeps_all_routes() -> None:
    command = compile_read(
        route_request("10.10.10.0/24", PrefixQuerySemantics.FULL_TABLE)
    )
    payload = parse_read(command, full_table("10.10.10.0/24", "10.20.20.0/24", "192.0.2.0/30"))
    assert payload["routes"] == [
        {"prefix": "10.10.10.0/24"},
        {"prefix": "10.20.20.0/24"},
        {"prefix": "192.0.2.0/30"},
    ]


def test_parse_covering_empty_result_is_authoritative_on_the_table() -> None:
    command = compile_read(
        route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    )
    payload = parse_read(command, full_table())
    # 整表全量读回、无任何覆盖前缀：在 COVERING 证明域里这才是权威缺席。
    assert payload["routes"] == []
    assert payload["completeness"] == "COMPLETE"
    assert payload["scope"]["semantics"] == PrefixQuerySemantics.COVERING_PREFIXES.value


def test_parse_exact_subtree_rejects_unrelated_route() -> None:
    """子树视图出现目标子树之外的前缀 = 读到了错误的表/VRF，整体拒绝。"""
    command = compile_read(
        route_request("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX)
    )
    raw = route_response(
        {
            "10.10.10.0/24": [frr_path("10.10.10.0", 24, bestpath=True)],
            "10.99.0.0/24": [frr_path("10.99.0.0", 24, bestpath=True)],
        }
    )
    with pytest.raises(ValueError, match="outside the requested subtree"):
        parse_read(command, raw)


def test_parse_covering_tolerates_unrelated_whole_table_routes() -> None:
    """整表视图天然包含无关前缀；COVERING 语义下不该把它们当异常。"""
    command = compile_read(
        route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    )
    payload = parse_read(command, full_table("10.10.10.0/24", "10.20.20.0/24", "198.51.100.0/24"))
    assert payload["routes"] == [{"prefix": "10.10.10.0/24"}]


# --------------------------------------------------------------------------- #
# 5. 能力层 interpret_payload：语义 bounds-check 与缺席判定
# --------------------------------------------------------------------------- #


def _route_capability() -> BgpRouteCapability:
    return BgpRouteCapability(
        parser_version="parser-1",
        semantic_model_version="bgp-1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )


def test_interpret_covering_absent_is_present_false_in_covering_domain() -> None:
    capability = _route_capability()
    request = route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    command = compile_read(request)
    payload = parse_read(command, full_table())
    result = capability.interpret_payload(request, payload)

    assert result.coverage.domain == json.dumps(
        ["BGP_ROUTE", "CE", "default", "ipv4", "loc_rib", "10.10.10.10/32", "covering_prefixes"],
        separators=(",", ":"),
    )
    assert can_prove_absence(result.coverage, result.coverage.domain) is True
    (draft,) = result.evidence
    assert draft.fact == {"prefix": "10.10.10.10/32", "present": False}


def test_interpret_covering_finds_the_covering_network() -> None:
    capability = _route_capability()
    request = route_request("10.10.10.10/32", PrefixQuerySemantics.COVERING_PREFIXES)
    command = compile_read(request)
    payload = parse_read(command, full_table("10.10.10.0/24", "10.20.20.0/24"))
    result = capability.interpret_payload(request, payload)

    (draft,) = result.evidence
    assert draft.fact["prefix"] == "10.10.10.10/32"
    assert draft.fact["present"] is True
    assert draft.fact["observed_prefixes"] == ["10.10.10.0/24"]
    assert capability.summarize_fact(draft.fact, limit=1).fields == {
        "prefix": "10.10.10.10/32", "present": True,
        "observed_prefixes": ["10.10.10.0/24"], "observed_prefix_count": 1,
    }


def test_interpret_exact_partial_empty_is_incomplete_not_absence() -> None:
    capability = _route_capability()
    request = route_request("10.10.10.0/24", PrefixQuerySemantics.EXACT_PREFIX)
    command = compile_read(request)
    payload = parse_read(command, full_table())
    payload["completeness"] = "PARTIAL"
    result = capability.interpret_payload(request, payload)

    # 覆盖不完整 + 空结果：不伪造缺失，返回 INCOMPLETE 且不产出事实。
    assert result.evidence == ()
    assert result.coverage.completeness is CoverageCompleteness.PARTIAL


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


@pytest.mark.parametrize(("variant", "truth"), [
    ("present", TruthValue.TRUE),
    ("absent", TruthValue.FALSE),
    ("partial_absence", TruthValue.UNKNOWN),
    ("wrong_peer", TruthValue.UNKNOWN),
    ("wrong_view", TruthValue.UNKNOWN),
    ("legacy_selection", TruthValue.UNKNOWN),
    ("wrong_parser", TruthValue.UNKNOWN),
])
def test_pre_policy_membership_proves_only_the_observed_peer_view(variant, truth) -> None:
    request = pre_policy_request("10.10.10.0/24")
    command = compile_read(request)
    has_route = variant not in {"absent", "partial_absence"}
    payload = parse_read(command, received_routes(*(["10.10.10.0/24"] if has_route else [])))
    assert payload["selection"] == "any"
    capability = _route_capability()
    (draft,) = capability.interpret_payload(request, payload).evidence
    assert draft.fact["selection"] == "any"
    subject = BgpRouteIdentity(
        device="CE", vrf="default", afi_safi="ipv4",
        table="adj_rib_in_pre_policy", peer="192.0.2.6", prefix=IPv4Network("10.10.10.0/24"),
    )
    target = subject
    if variant == "wrong_peer":
        target = subject.model_copy(update={"peer": "192.0.2.10"})
    if variant == "wrong_view":
        target = subject.model_copy(update={"table": "adj_rib_out"})

    fact = dict(draft.fact)
    if variant == "legacy_selection":
        fact.pop("selection")
    coverage = draft.coverage
    if variant == "partial_absence":
        coverage = coverage.model_copy(update={"completeness": CoverageCompleteness.PARTIAL})
    record = EvidenceRecord(
        evidence_id="route-input", observation_id="received-routes", case_id=CASE_ID,
        subject_key=draft.subject_key, fact=fact, coverage=coverage,
        version=VersionAnchor(observed_at=TIME, config_epoch="C1", state_epoch="S1"),
        origin=draft.origin, parser_version=capability.parser_version,
        semantic_model_version=capability.semantic_model_version,
    )
    outcome = check_exists(
        target, ExistsArgs(selection="any"), EvidenceBundle(CASE_ID, (record,)),
        EvaluationContext(
            config_epoch="C1", state_epoch="S1",
            checker_model_version=capability.semantic_model_version,
        ),
        parser_versions={"other"} if variant == "wrong_parser" else {capability.parser_version},
    )
    assert outcome.predicate_truth is truth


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


def test_malformed_received_routes_view_cannot_prove_absence() -> None:
    command = compile_read(pre_policy_request("10.10.10.0/24"))
    with pytest.raises(ValueError, match="unrecognised prefix"):
        parse_read(command, b'{"receivedRoutes":{"malformed":{}}}')


@pytest.mark.parametrize(("variant", "error"), [
    ("actual", None),
    ("what_if", None),
    ("host", "ROUTE_INPUT_TARGET_MISMATCH"),
    ("missing", "ROUTE_INPUT_EVIDENCE_UNAVAILABLE"),
    ("stale", "ROUTE_INPUT_EVIDENCE_UNAVAILABLE"),
    ("ambiguous", "ROUTE_INPUT_UNRESOLVED"),
    ("wrong_vrf", "ROUTE_INPUT_TARGET_MISMATCH"),
    ("wrong_device", "ROUTE_INPUT_SCOPE_MISMATCH"),
    ("undelivered", None),
    ("duplicate", None),
    ("one_delivered", None),
])
def test_policy_target_requires_a_unique_current_observed_nlri(variant, error) -> None:
    from anthill.case.orchestration.diagnosis import _bind_delivered_route_input, _route_input_issue
    from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
    from anthill.contracts.context_pack import ContextEpochs
    from anthill.contracts.scopes import InvestigationScope
    from anthill.diagnosis.hypothesis_verification.tool import VerificationCall

    device = "ISP" if variant == "wrong_device" else "CE"
    # Pilot-B：`bgp_import` 的路由输入是“从 Peer 收到、还没过入向策略”的 NLRI，
    # 必须来自 adj_rib_in_pre_policy（8 段域，含 Peer）。这里用真正的
    # received-routes 解析产物构造证据。
    request = pre_policy_request("10.10.10.0/24")
    request = request.model_copy(update={"device": device})
    payload = parse_read(compile_read(request), received_routes("10.10.10.0/24"))
    (draft,) = _route_capability().interpret_payload(request, payload).evidence
    case = CaseRecord(case_id="case", task=TaskContract(
        question="The destination is unreachable.",
        goal=DiagnosisGoal.single_symptom("Reachability failure"),
        readable_devices={"CE"},
    ))
    scope = InvestigationScope(
        scope_id="scope", case_id=case.case_id, revision=0, observation_targets={"CE"},
    )
    ledger = InMemoryEvidenceLedger()
    if variant != "missing":
        fact = dict(draft.fact)
        if variant == "ambiguous":
            # 两条候选 NLRI：无法唯一绑定本次策略输入，等价于“选哪条该策略”。
            fact["observed_prefixes"] = ["10.10.10.0/24", "10.0.0.0/16"]
        ledger.append_once(EvidenceRecord(
            evidence_id="ev:route", observation_id="obs:route", case_id=case.case_id,
            subject_key=draft.subject_key, fact=fact, coverage=draft.coverage,
            origin=draft.origin, capability="READ_BGP_ROUTE",
            version=VersionAnchor(
                observed_at=TIME, config_epoch="C1",
                state_epoch="older" if variant == "stale" else "S1",
            ),
            parser_version="parser-1", semantic_model_version="bgp-1",
        ))
    call = VerificationCall.model_validate({
        "requested_operation": "READ_DEVICE_CONFIG",
        "targets": [{
            "device": "CE", "vrf": "other" if variant == "wrong_vrf" else "default",
            "afi_safi": "ipv4", "stage": "bgp_import",
            "peer": "192.0.2.6",
            "prefix": "10.10.10.10/32"
            if variant in {"host", "what_if"}
            else "10.10.10.0/24",
        }],
        "goal": {
            "question": "Check the policy action for its route input.",
            "purpose": "DISCOVER_DEPENDENCY",
            "expected_decision_impact": "Locate loss.",
            "route_input_evidence_ref": None if variant == "what_if" else "ev:route",
        },
    })
    issue = _route_input_issue(
        call, case, scope, ledger, ContextEpochs(config_epoch="C1", state_epoch="S1"),
    )
    assert (issue.code if issue else None) == error

    # Host receives candidates from the proposal snapshot and may only use delivered IDs.
    if variant in {"duplicate", "one_delivered"}:
        ledger.append_once(ledger.get("ev:route").model_copy(update={
            "evidence_id": "ev:second", "observation_id": "obs:second",
        }))
    candidates = ("ev:route", "ev:second")
    delivered = set(candidates) if variant != "undelivered" else set()
    if variant == "one_delivered":
        delivered.remove("ev:second")
    unbound = call.model_copy(update={"goal": call.goal.model_copy(update={
        "route_input_evidence_ref": None,
    })})
    bound = _bind_delivered_route_input(
        unbound, candidates, delivered, case, scope, ledger,
        ContextEpochs(config_epoch="C1", state_epoch="S1"),
    )
    expected = "ev:route" if variant in {"actual", "one_delivered"} else None
    assert bound.goal.route_input_evidence_ref == expected
