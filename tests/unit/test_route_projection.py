import hashlib
import json
from datetime import UTC, datetime

import pytest

from anthill.contracts.errors import ContractViolation
from anthill.network.reads import ReadRequest, ReadScope
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.network.capabilities import BgpRouteCapability
from anthill.network.frr import compile_read
from anthill.network.route_projection import project_bgp_route, project_peer_route
from fixtures.route_evidence import (
    ACCEPTED_Q_RAW, ADVERTISED_RAW, LOC_RIB_RAW, RECEIVED_RAW,
    RECEIVED_LIST_VARIANT_RAW, SOFT_RECONFIG_WARNING_RAW, BAD_PEER_WARNING_RAW,
)


def capture(table, body, *, complete=True, prefix="10.0.0.0/24"):
    args = {"prefix": prefix, "semantics": "exact_prefix"}
    if table != "loc_rib":
        args["peer"] = "192.0.2.1"
    request = ReadRequest(case_id="c", request_id="r", device="CE", operation="READ_BGP_ROUTE",
                          scope=ReadScope(vrf="default", afi_safi="ipv4", table=table), args=args)
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    observation = ObservationRecord(case_id="c", request_id="r", observation_id="o", device="CE",
        operation=request.operation, request=request, status="SUCCEEDED", collected_at=datetime.now(UTC),
        raw_archive_status="AVAILABLE",
        payload={"capture_scope": compile_read(request).capture_scope(), "config_epoch": "c1", "state_epoch": "s1"},
        raw_output_refs=(RawOutputRef(stream="stdout", digest=hashlib.sha256(raw).hexdigest(),
                        captured_bytes=len(raw), capture_complete=complete),))
    return request, observation, raw


@pytest.mark.parametrize("table,key,row", [
    ("loc_rib", "routes", [{"valid": True, "bestpath": True}]),
    ("adj_rib_in_post_policy", "routes", [{"valid": True, "bestpath": True}]),
    ("adj_rib_in_pre_policy", "receivedRoutes", {"nextHop": "192.0.2.1"}),
    ("adj_rib_out", "advertisedRoutes", {"nextHop": "192.0.2.1"}),
])
def test_projection_only_exact_prefix(table, key, row):
    extra = "10.0.0.128/25" if table == "loc_rib" else "203.0.113.0/24"
    request, obs, raw = capture(table, {key: {"10.0.0.0/24": row, extra: row}, "totalPrefixCounter": 2})
    result = project_bgp_route(request, obs, raw)
    assert len(result["routes"]) == 1
    assert extra not in str(result)
    assert "totalPrefixCounter" not in str(result)
    assert result["completeness"] == "COMPLETE"
    assert result["config_epoch"] == "c1"
    capability = BgpRouteCapability(parser_version="containerlab-frr-v3", semantic_model_version="bgp-route-v4")
    assert capability.interpret_payload(request, result).evidence[0].fact["present"] is True


def test_missing_completeness_cannot_prove_absence():
    request, obs, raw = capture("loc_rib", {"routes": {}})
    result = project_bgp_route(request, obs, raw)
    assert result["completeness"] == "UNKNOWN"
    capability = BgpRouteCapability(parser_version="v", semantic_model_version="v", negative_proof="CLOSED_WORLD")
    assert not capability.interpret_payload(request, result).evidence


@pytest.mark.parametrize("body", [
    {"routes": {}, "warning": "failed"},
    {"routes": {"not-a-prefix": []}},
    {"routes": {"10.0.0.0/24": "bad"}},
    {"routes": {"203.0.113.0/24": [{"valid": True, "bestpath": True}]}},
])
def test_invalid_capture_rejected(body):
    request, obs, raw = capture("loc_rib", body)
    with pytest.raises(ContractViolation):
        project_bgp_route(request, obs, raw)


@pytest.mark.parametrize("table,raw,prefix,present,completeness", [
    ("adj_rib_in_pre_policy", RECEIVED_RAW, "10.10.10.0/24", True, "COMPLETE"),
    ("adj_rib_in_pre_policy", RECEIVED_RAW, "203.0.113.0/24", False, "COMPLETE"),
    ("adj_rib_in_pre_policy", RECEIVED_LIST_VARIANT_RAW, "10.10.10.0/24", True, "UNKNOWN"),
    ("adj_rib_out", ADVERTISED_RAW, "192.0.2.0/30", True, "COMPLETE"),
    ("adj_rib_out", ADVERTISED_RAW, "10.10.10.0/24", False, "COMPLETE"),
    ("adj_rib_in_post_policy", ACCEPTED_Q_RAW, "10.20.20.0/24", True, "UNKNOWN"),
    ("adj_rib_in_post_policy", ACCEPTED_Q_RAW, "10.10.10.0/24", False, "UNKNOWN"),
])
def test_real_peer_samples(table, raw, prefix, present, completeness):
    request, obs, raw = capture(table, raw, prefix=prefix)
    result = project_bgp_route(request, obs, raw)
    assert bool(result["routes"]) is present
    assert result["completeness"] == completeness
    capability = BgpRouteCapability(parser_version="v", semantic_model_version="v", negative_proof="CLOSED_WORLD")
    evidence = capability.interpret_payload(request, result).evidence
    assert bool(evidence) is (present or completeness == "COMPLETE")


def test_loc_rib_sample_restricted_to_requested_subtree():
    # A prefix-and-more-specifics capture cannot include an unrelated prefix.
    body = json.loads(LOC_RIB_RAW)
    del body["routes"]["192.0.2.0/30"]
    request, obs, raw = capture("loc_rib", body, prefix="10.20.20.0/24")
    result = project_bgp_route(request, obs, raw)
    assert result["routes"][0]["prefix"] == "10.20.20.0/24"
    assert result["completeness"] == "UNKNOWN"


@pytest.mark.parametrize("raw", [SOFT_RECONFIG_WARNING_RAW, BAD_PEER_WARNING_RAW])
def test_real_peer_warnings_rejected(raw):
    request, obs, raw = capture("adj_rib_in_pre_policy", raw)
    with pytest.raises(ContractViolation):
        project_bgp_route(request, obs, raw)


def test_unverified_bestpath_object_rejected():
    request, obs, raw = capture("loc_rib", {
        "routes": {"10.0.0.0/24": [{"valid": True, "bestpath": {"overall": True}}]},
        "totalPrefixCounter": 1,
    })
    with pytest.raises(ContractViolation):
        project_bgp_route(request, obs, raw)


def test_digest_and_capture_scope_are_bound():
    request, obs, raw = capture("loc_rib", {"routes": {}})
    with pytest.raises(ContractViolation):
        project_bgp_route(request, obs, raw + b" ")
    with pytest.raises(ContractViolation):
        project_bgp_route(request, obs.model_copy(update={"payload": {}}), raw)


@pytest.mark.parametrize("body", [
    b'{"advertisedRoutes":{"10.0.0.0/24":{},"10.0.0.0/24":{}}}',
    b'{"advertisedRoutes":{},"totalPrefixCounter":NaN}',
    {"advertisedRoutes": {"10.0.0.0/24": {"network": "203.0.113.0/24"}}},
    {"advertisedRoutes": {"10.0.0.0/24": {"neighbor": "192.0.2.99"}}},
    {"advertisedRoutes": {"2001:db8::/64": {}}},
    {"advertisedRoutes": {}, "vrfName": "blue"},
    {"advertisedRoutes": {}, "view": "adj_rib_in_pre_policy"},
    {"advertisedRoutes": {"10.0.0.0/24": [[{"weight": 0}]]}},
    {"advertisedRoutes": {"10.0.0.0/24": {"warnings": ["partial output"]}}},
])
def test_scoped_peer_projection_rejects_untrusted_capture(body):
    request, observation, raw = capture("adj_rib_out", body)
    with pytest.raises(ContractViolation):
        project_peer_route(request, observation, raw)


@pytest.mark.parametrize("counter,presence", [(None, "INDETERMINATE"), (0, "NOT_OBSERVED_IN_VIEW")])
def test_peer_projection_presence_is_separate_from_capture_complete(counter, presence):
    body = {"advertisedRoutes": {}}
    if counter is not None:
        body["totalPrefixCounter"] = counter
    request, observation, raw = capture("adj_rib_out", body)
    assert project_peer_route(request, observation, raw)["presence"] == presence


@pytest.mark.parametrize("complete", [None, False])
def test_peer_projection_requires_trusted_complete_stream(complete):
    request, observation, raw = capture("adj_rib_out", {"advertisedRoutes": {}}, complete=complete)
    with pytest.raises(ContractViolation):
        project_peer_route(request, observation, raw)
