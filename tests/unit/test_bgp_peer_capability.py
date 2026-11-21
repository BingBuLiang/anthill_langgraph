r"""P3-B1：BGP 邻居枚举能力——一项真实的发现能力，而不是“按前缀查路由”。

这些测试固定五件事：

1. **能发现**：不需要任何操作参数，设备与作用域由请求确定；
2. **作用域封闭**：回显的 VRF / AFI-SAFI 与请求不一致即越界，不能靠“同一台设备”
   把结果解释成另一个视图；
3. **空集合不等于无邻居**：只有覆盖 `COMPLETE` 且闭域成立时才形成负向事实；
4. **状态取值封闭**：自由文本、未知状态一律拒绝，不能被当成“某类状态”；
5. **登记不是事实**：能力存在不表示任何邻居已被观察到。
"""

from __future__ import annotations

import pytest

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import (
    READ_BGP_PEER_STATUS,
    BgpPeerScope,
    BgpPeerStatusCapability,
    CapabilityRegistry,
)

_CASE = "case:peers"


def capability(
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN,
) -> BgpPeerStatusCapability:
    return BgpPeerStatusCapability(
        parser_version="frr/1",
        semantic_model_version="bgp-peer/1",
        negative_proof=negative_proof,
    )


def request(
    *,
    device: str = "CE",
    vrf: str | None = "default",
    afi_safi: str | None = "ipv4",
    args: dict | None = None,
) -> ReadRequest:
    return ReadRequest(
        request_id="req-1",
        case_id=_CASE,
        device=device,
        operation=READ_BGP_PEER_STATUS,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi),
        args=args or {},
    )


def payload(**overrides) -> dict:
    body = {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "router_id": "192.0.2.1",
        "local_as": 65000,
        "peers": [
            {"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"},
            {"peer": "192.0.2.6", "remote_as": 65002, "state": "Active"},
        ],
        "total_peers": 2,
        "displayed_peers": 2,
        "completeness": "COMPLETE",
    }
    body.update(overrides)
    return body


# ------------------------------------------------------------------ declaration


def test_capability_declares_itself_as_discovery_and_needs_no_parameters() -> None:
    declared = capability()

    # 只有声明了可发现性的能力才会被规划层用来发现；空参数说明它枚举而不是检验。
    assert declared.discovery_intents
    assert declared.required_parameters == ()
    assert declared.response_model.__name__ == "BgpPeerResponse"


def test_registering_the_capability_is_not_an_observation() -> None:
    registry = CapabilityRegistry([capability()])

    assert registry.operations == frozenset({READ_BGP_PEER_STATUS})


# ---------------------------------------------------------------- request scope


def test_scope_identity_excludes_the_table_dimension() -> None:
    scope = BgpPeerScope(device="CE", vrf="default", afi_safi="ipv4")

    # 邻居视图按 (设备, VRF, AFI) 划分；把 table 塞进域标识会拆散同一份视图。
    assert scope.domain == '["BGP_PEER","CE","default","ipv4"]'


def test_operation_arguments_are_rejected() -> None:
    with pytest.raises(ContractViolation):
        capability().validate_request(request(args={"peer": "192.0.2.2"}))


@pytest.mark.parametrize(("vrf", "afi_safi"), [(None, "ipv4"), ("default", None)])
def test_scope_must_be_explicit(vrf, afi_safi) -> None:
    with pytest.raises(ContractViolation):
        capability().validate_request(request(vrf=vrf, afi_safi=afi_safi))


def test_request_for_another_operation_is_rejected() -> None:
    foreign = request().model_copy(update={"operation": "READ_BGP_ROUTE"})

    with pytest.raises(ContractViolation):
        capability().validate_request(foreign)


# ---------------------------------------------------------------- interpretation


def test_peer_listing_becomes_a_state_bearing_fact() -> None:
    result = capability().interpret_payload(request(), payload())

    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.coverage is not None
    assert result.coverage.domain == BgpPeerScope(
        device="CE", vrf="default", afi_safi="ipv4"
    ).domain
    draft = result.evidence
    assert draft is not None
    assert draft.origin is EvidenceOrigin.OBSERVED_STATE
    assert draft.subject_key == result.coverage.domain
    assert draft.fact["peer_count"] == 2
    assert draft.fact["peers"] == [
        {"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"},
        {"peer": "192.0.2.6", "remote_as": 65002, "state": "Active"},
    ]


def test_partial_listing_is_evidence_but_not_a_complete_inventory() -> None:
    result = capability().interpret_payload(
        request(),
        payload(
            peers=[{"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"}],
            total_peers=3,
            displayed_peers=1,
            completeness="PARTIAL",
        ),
    )

    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence is not None


def test_empty_listing_with_unknown_coverage_does_not_prove_absence() -> None:
    result = capability().interpret_payload(
        request(),
        payload(peers=[], total_peers=None, displayed_peers=None, completeness="UNKNOWN"),
    )

    # 没有邻居表 + 覆盖未知：只能说“没枚举完”，不能说“没有邻居”。
    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence is None
    assert result.coverage is not None
    assert result.coverage.completeness is CoverageCompleteness.UNKNOWN


def test_empty_listing_with_closed_world_complete_coverage_is_a_negative_fact() -> None:
    result = capability(NegativeProofStatus.CLOSED_WORLD).interpret_payload(
        request(), payload(peers=[], total_peers=0, displayed_peers=0)
    )

    assert result.status is EvidenceReadStatus.ACQUIRED
    assert result.evidence is not None
    assert result.evidence.fact["peer_count"] == 0
    assert result.evidence.fact["peers"] == []


def test_closed_world_alone_cannot_turn_partial_coverage_into_absence() -> None:
    result = capability(NegativeProofStatus.CLOSED_WORLD).interpret_payload(
        request(),
        payload(peers=[], total_peers=2, displayed_peers=0, completeness="PARTIAL"),
    )

    # 闭域声明是必要条件，不是充分条件：覆盖不完整时仍然不能证明不存在。
    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"total_peers": None},
        {"peers": [], "total_peers": 2, "displayed_peers": 0},
        {"peers": [payload()["peers"][0]] * 2},
    ],
)
def test_complete_peer_listing_requires_consistent_counts_and_unique_peers(
    overrides: dict,
) -> None:
    with pytest.raises(ContractViolation, match="invalid BGP peer response"):
        capability(NegativeProofStatus.CLOSED_WORLD).interpret_payload(
            request(), payload(**overrides)
        )


# ------------------------------------------------------------ response scoping


@pytest.mark.parametrize(
    "overrides",
    [
        {"vrf": "blue"},
        {"afi_safi": "ipv6-unicast"},
    ],
)
def test_response_outside_the_requested_scope_is_rejected(overrides) -> None:
    with pytest.raises(ContractViolation, match="outside the requested peer scope"):
        capability().interpret_payload(request(), payload(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"peers": [{"peer": "192.0.2.2", "remote_as": 65001, "state": "Up"}]},
        {"peers": [{"peer": "192.0.2.2/32", "remote_as": 65001, "state": "Established"}]},
        {"peers": [{"peer": "192.0.2.2", "remote_as": 0, "state": "Established"}]},
    ],
)
def test_unrecognisable_peer_rows_are_contract_violations(overrides) -> None:
    # 状态是封闭枚举、邻居是地址、AS 是正整数：任一不符合都说明回显不可解释，
    # 不能“跳过坏行、返回剩下的”，那会让不完整列表看起来像完整列表。
    with pytest.raises(ContractViolation):
        capability().interpret_payload(request(), payload(**overrides))
