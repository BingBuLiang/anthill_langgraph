"""Only a known parser with exact current captured sources may place a VRP fact on wire."""

import pytest

from anthill.contracts.enums import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.cli_topology import source_locator
from anthill.network.vrp_topology import PLATFORM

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
            return [query("FIND_ADDRESS", address="192.0.2.7")]
        if turn == 4:
            [lookup] = context["workbench"]["feedback"]
            assert lookup["result"]["nodes"], "Known interface schema is available even without VRRP attestation."
            nodes = context["workbench"]["topology"]["nodes"]
            assert any(node["object"]["object_type"] == "VRRP_INSTANCE" for node in nodes) is attested
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, {DEVICE: {IP_TABLE: IP_ROWS, VRRP: VRRP_ROWS}},
        platforms={DEVICE: PLATFORM} if attested else {},
    )
    assert result.status is CaseStatus.STOPPED
    assert reads == [(DEVICE, IP_TABLE), (DEVICE, VRRP)]
    with store.transaction(write=False) as tx:
        topology = tx.topology(CASE)
        reports = {row.observation_id: row for row in tx.observations(CASE)}
        assert not any(edge.relation_type in {"FLOW_TRANSITION", "ACTUAL_FORWARDING"}
                       for edge in topology.edges.values())
        instances = [row for row in topology.nodes.values() if row.object.object_type == "VRRP_INSTANCE"]
        if not attested:
            assert not instances
        else:
            [vrrp] = instances
            assert vrrp.object.identity == {
                "device": DEVICE, "interface": INTERFACE, "vrid": "7", "family": "ipv4",
            }
            assert vrrp.attributes["virtual_ip"] == "192.0.2.254"
            locators = [source_locator(ref) for source in vrrp.sources for ref in source.refs]
            assert locators and all(locators)
            for obs, digest, start, end in locators:
                assert digest == reports[obs].raw_output_refs[0].digest
                assert reports[obs].request.args["command"] == VRRP
                assert VRRP_ROWS.encode()[start:end].strip()
