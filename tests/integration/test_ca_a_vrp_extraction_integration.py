"""Attested VRP facts remain scoped to the observation until explicitly submitted."""

import pytest

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.vrp_topology import PLATFORM, vrp_facts

from test_ca_a_structural_discovery import DEVICE, query, read, run_captures
from test_runtime_evaluation import CASE, WAIT

INTERFACE = "Vlanif10"
IP_TABLE = "display ip interface brief"
VRRP = "display vrrp verbose"
IP_ROWS = "Interface IP Address/Mask Physical Protocol VPN\nVlanif10 192.0.2.7/24 up up --\n"
VRRP_ROWS = "Vlanif10 | Virtual Router 7\nState : Master\nVirtual IP : 192.0.2.254\nPriorityRun : 100\n"


@pytest.mark.parametrize("attested", [True, False], ids=["attested", "unrecognized-platform"])
async def test_vrp_parses_only_legitimate_captured_source_and_keeps_unobserved_forwarding_out(
    attested, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "vrp.db")
    turn = 0

    def respond(context):
        nonlocal turn
        turn += 1
        if turn == 1:
            return [read(IP_TABLE)]
        if turn == 2:
            return [read(VRRP)]
        if turn == 3:
            return [query(address="192.0.2.7")]
        if turn == 4:
            [lookup] = context["workbench"]["feedback"]
            assert not lookup["result"].get("nodes")
            assert [n["id"] for n in context["workbench"]["topology"]["nodes"]] == [DEVICE]
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {DEVICE: {IP_TABLE: IP_ROWS, VRRP: VRRP_ROWS}},
        platforms={DEVICE: PLATFORM} if attested else {},
    )
    assert result.status is CaseStatus.STOPPED
    assert reads == [(DEVICE, IP_TABLE), (DEVICE, VRRP)]
    with store.transaction(write=False) as tx:
        topology = tx.topology(CASE)
        assert list(topology.nodes) == [DEVICE] and not topology.nodes[DEVICE].properties and not topology.edges
        _, report = tx.observations(CASE)
        facts = tuple(vrp_facts(report).values())
        assert bool(facts) is attested
        if attested:
            [vrrp] = [fact for fact in facts if fact.binding == "vrrp_interface"]
            assert vrrp.object.identity == {
                "device": DEVICE, "interface": INTERFACE, "vrid": "7", "family": "ipv4",
            }
            assert vrrp.attributes["virtual_ip"] == "192.0.2.254"
            assert vrrp.ranges and all(VRRP_ROWS.encode()[a:b].strip() for a, b in vrrp.ranges)
