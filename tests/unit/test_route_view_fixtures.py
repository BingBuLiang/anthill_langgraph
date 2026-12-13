"""Request and compiler contracts for route views."""

import pytest
from fixtures.route_evidence import ip_route_request, route_request

from anthill.contracts.errors import ContractViolation
from anthill.network.errors import UnsupportedCapability
from anthill.network.capabilities import READ_BGP_ROUTE, READ_IP_ROUTE, containerlab_capabilities
from anthill.network.frr import compile_read

DEVICE = "CE"
PEER = "192.0.2.6"
Q = "10.20.20.0/24"


def test_per_peer_view_requires_peer_in_capability() -> None:
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
    request = route_request(DEVICE, "adj_rib_in_pre_policy", Q)
    # 能力侧在 scope 编排层就用通用参数错误拒绝（逐 Peer 视图必需 peer）；
    # 编译侧给出明确的原因。
    with pytest.raises(ContractViolation):
        capability.validate_request(request)
    with pytest.raises(ContractViolation, match="peer"):
        compile_read(request)


def test_loc_rib_forbids_peer_in_capability() -> None:
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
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
    capability = containerlab_capabilities().get(READ_BGP_ROUTE)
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
    capability = containerlab_capabilities().get(READ_IP_ROUTE)
    request = ip_route_request(DEVICE, "ip_rib", "10.10.10.10/32", "covering_prefixes")
    with pytest.raises(UnsupportedCapability):
        capability.validate_request(request)
