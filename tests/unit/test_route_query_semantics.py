"""Route read semantics, exact assignment selectors and evidence coverage."""

import json
from datetime import UTC, datetime
from ipaddress import IPv4Network

import pytest

from anthill.contracts.enums import (
    NegativeProofStatus,
    PrefixQuerySemantics,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability
from anthill.network.frr import compile_read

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


def test_exact_empty_result_does_not_cover_a_covering_prefix_query():
    capability = _route_capability()
    prefix = "10.10.10.10/32"

    def coverage(semantics):
        request = route_request(prefix, semantics)
        return capability.interpret_payload(request, {
            "scope": {**request.scope.model_dump(), "device": request.device,
                      "prefix": prefix, "semantics": semantics},
            "selection": "selected",
            "routes": [],
            "completeness": "COMPLETE",
        }).coverage

    exact = coverage(PrefixQuerySemantics.EXACT_PREFIX)
    covering = coverage(PrefixQuerySemantics.COVERING_PREFIXES)
    assert exact.can_prove_absence(exact.domain)
    assert not exact.can_prove_absence(covering.domain)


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
