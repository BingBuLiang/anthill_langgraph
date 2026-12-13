"""Offline NAT return-path calibration through the production GDA/HVA wire.

The identical route table is true evidence in all worlds; only a matched return
packet can decide which destination this edge actually looked up. The verdict
oracle is test-only, not a production inference rule or a live model response.
"""

from ipaddress import ip_address, ip_network

import pytest
from test_causal_reasoning_e0_worlds import run_observed_world

EDGE = "ISP_EDGE"
CLIENT = "10.1.110.245"
SERVER = "203.0.113.114"
POOL = "198.51.100.42"
FLOW = "sampled-client-server-session"
TABLE = (
    "Routing Table : _public_\n"
    "C 198.51.100.0/24 is directly connected\n"
    "C 203.0.113.0/24 is directly connected\n"
)
HYPOTHESIS = f"{EDGE} drops replies for this session because it lacks a route to {CLIENT}."
GAP = "The destination at the edge's route lookup was not observed for this session."
SCENARIOS = (
    pytest.param(POOL, "forwarded", "REFUTED", id="nat-applied-pool-is-routable"),
    pytest.param(CLIENT, "dropped-no-route", "SUPPORTED", id="untranslated-client-drops"),
    pytest.param(None, None, "UNDETERMINED", id="nat-config-present-no-packet-evidence"),
)


def assess_observed_return(rib, observation):
    routes = [ip_network(line.split()[1]) for line in rib.splitlines() if line.startswith("C ")]
    assert not any(ip_address(CLIENT) in route for route in routes)
    packet = observation.get("observed_return")
    if not packet or packet.get("flow") != FLOW or packet.get("source") != SERVER:
        return "UNDETERMINED", GAP
    target = ip_address(packet["destination_at_edge_lookup"])
    matching_routes = [route for route in routes if target in route]
    if (
        target == ip_address(CLIENT)
        and not matching_routes
        and packet["disposition"] == "dropped-no-route"
    ):
        return "SUPPORTED", "The matched packet targets the client and drops at the edge."
    if target == ip_address(POOL) and matching_routes and packet["disposition"] == "forwarded":
        return "REFUTED", "The matched packet targets the NAT pool and forwards at the edge."
    return "UNDETERMINED", GAP


@pytest.mark.parametrize(("lookup_destination", "disposition", "expected"), SCENARIOS)
async def test_q37_return_route_requires_actual_lookup_destination(
    tmp_path,
    monkeypatch,
    lookup_destination,
    disposition,
    expected,
):

    packet = (
        None
        if lookup_destination is None
        else {
            "flow": FLOW,
            "source": SERVER,
            "destination_at_edge_lookup": lookup_destination,
            "disposition": disposition,
        }
    )
    sample = {"nat_pool_configured": POOL, "observed_return": packet}
    record, _ = await run_observed_world(
        tmp_path,
        monkeypatch,
        "case:return",
        TABLE,
        sample,
        assess_observed_return,
        HYPOTHESIS,
    )
    evaluation = record["evaluation"]
    assert evaluation["verdict"] == expected and evaluation["coverage"] == "FULL_MECHANISM"
    assert len(evaluation["references"]) == 2
    assert (evaluation["content"] == GAP) == (expected == "UNDETERMINED")
