"""Archived CLI extraction through the production commit and projection paths."""

import json
import os
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.evidence_access import topology_source_lookup
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_topology import extract_cli_topology, source_locator
from anthill.network.context import TopologyPool
from anthill.network.topology_query import TopologySelection, material_anchor, select_topology

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def make_capture(tmp_path):
    store = SQLiteDomainStore(tmp_path / "capture.sqlite")
    archive = store.raw_outputs("case:topology")

    def capture(
        command, stdout, *, device="PEER", platform="linux", truncated=False, source=None,
    ):
        ref = RawOutputRef(
            stream="stdout", digest=archive.put(stdout), captured_bytes=len(stdout),
            capture_complete=not truncated, truncated=truncated,
        )
        request = ReadRequest(
            case_id="case:topology", request_id=f"read:{device}", device=device,
            operation=READ_CLI, args={"command": command},
        )
        record = ObservationRecord(
            observation_id=f"obs:{device}", request_id=request.request_id, case_id=request.case_id,
            operation=READ_CLI, device=device, request=request, status="SUCCEEDED",
            collected_at=datetime.now(UTC), raw_archive_status="AVAILABLE",
            raw_output_refs=(ref,), truncated=truncated, payload={
                "platform": platform, "executed_command": command,
                "source": source,
                "config_epoch": "config:fixture", "state_epoch": "state:fixture",
            },
        )
        return record, extract_cli_topology(record, archive)

    return capture


def _attributes(writes, interface=None):
    return {key: value for obj, fields, _ in writes if obj.identity.get("name") == interface
            for key, value in fields.items()}


def test_linux_addresses_preserve_scope_and_duplicate_identities_with_partial_output(make_capture):
    stdout = (
        b"2: eth0@if20: <UP>\n"
        b"    link/ether 00:11:22:33:44:55\n"
        b"    inet 192.0.2.10/24 scope global eth0\n"
        b"    inet 192.0.2.11/24 scope global secondary eth0\n"
        b"    inet6 fe80::1/64 scope link\n"
        b"unknown trailing tokens\n"
        b"    inet 192.0.2.12/24"
    )
    first, writes = make_capture("ip addr", stdout, truncated=True)
    second, duplicate = make_capture("ip addr", stdout, device="OTHER", truncated=True)
    attributes = _attributes(writes, "eth0")
    assert attributes["mac_address"] == "00:11:22:33:44:55"
    assert [row["address"] for row in attributes["ip_addresses"]] == [
        "192.0.2.10/24", "192.0.2.11/24", "fe80::1/64",
    ]
    assert attributes["ip_addresses"][-1]["address_scope"] == "link"
    topology = TopologyPool(case_id=first.case_id).ingest(
        (), attributes=(*writes, *duplicate), locate=lambda ref: material_anchor(
            first if source_locator(ref)[0] == first.observation_id else second
        ),
    )
    assert {node.object.identity["device"] for node in topology.nodes.values()
            if node.object.object_type == "INTERFACE"} == {"PEER", "OTHER"}
    assert not topology.edges
    for _, _, source in writes:
        for locator in source.refs:
            origin, digest, start, end = source_locator(locator)
            assert origin == first.observation_id and digest == first.raw_output_refs[0].digest
            assert stdout[start:end].endswith(b"\n")
    assert not make_capture("ip addr", stdout, platform="unrecognized")[1]
    assert not make_capture("ip new-format", stdout)[1]


def test_wide_interface_rows_keep_vpn_and_address_families(make_capture):
    command = "display ip interface brief"
    raw = (
        b"Interface Physical Protocol IP address/Mask VPN instance Description\n"
        b"Vlan-interface1 up up 192.0.2.1/24 blue customer network\n"
        b"Vlan-interface1 up up 192.0.2.2/24 blue secondary address\n"
        b"Vlan-interface1 up up 2001:db8::1/64 blue IPv6\n"
        b"Vlan-interface2 up up 192.0.2.1/24 red customer network\n"
        b"HGE1/0/1 down down -- -- none\n"
        b"HGE1/0/2 down down 0.0.0.0/0 -- none\n"
        b"HGE1/0/3 down down bad/24 -- malformed\n"
        b"unrecognized input\n"
        b"HGE1/0/4 down down 198.51.100.1/24 -- incomplete"
    )
    row, writes = make_capture(
        command, raw, platform="ctbench-display", source="CTBENCH_STATIC_REPLAY", truncated=True,
    )
    graph = TopologyPool(case_id=row.case_id).ingest(
        (), attributes=writes, locate=lambda _: material_anchor(row),
    )
    view = TopologySelection((), tuple(graph.nodes.values()))
    assert len(view.find_interface_address("192.0.2.1", None, None)) == 2
    [blue] = view.find_interface_address("192.0.2.1", None, "blue")
    assert blue["object"]["identity"]["name"] == "Vlan-interface1"
    [v6] = view.find_interface_address("2001:db8::1", None, "blue")
    assert v6["id"] == blue["id"] and view.find_interface_address("192.0.2.2", None, "blue")
    assert not view.find_interface_address("2001:db8::1", None, "red")
    assert not view.find_interface_address("0.0.0.0", None, None)
    assert not view.find_interface_address("198.51.100.1", None, None)
    assert not graph.edges
    assert _attributes(writes, "HGE1/0/3") == {"physical_state": "down", "protocol_state": "down"}
    assert not make_capture(command, raw, platform="unknown", source="CTBENCH_STATIC_REPLAY")[1]
    assert not make_capture(command, raw.split(b"\n", 1)[1], platform="ctbench-display",
                            source="CTBENCH_STATIC_REPLAY")[1]


def test_linux_gateway_table_and_reported_neighbor_mappings_are_local_clues(make_capture):
    _, routes = make_capture("ip route", (
        b"default via 192.0.2.1 dev eth0\n"
        b"192.0.2.0/24 dev eth0 scope link\n"
        b"198.51.100.0/24 table blue proto static\n"
        b"    nexthop via 192.0.2.2 dev eth0 weight 1\n"
        b"    nexthop via 192.0.2.3 dev eth0 weight 1\n"
        b"blackhole 203.0.113.0/24\n"
    ))
    fields = _attributes(routes, "eth0")
    assert fields["route_hints:main"] == [
        {"prefix": "0.0.0.0/0", "routing_context": "main",
         "out_interface": "eth0", "next_hop": "192.0.2.1"},
        {"prefix": "192.0.2.0/24", "routing_context": "main", "out_interface": "eth0"},
    ]
    assert {row["next_hop"] for row in fields["route_hints:blue"]} == {"192.0.2.2", "192.0.2.3"}
    _, neighbors = make_capture("ip neigh show dev eth0", (
        b"192.0.2.1 lladdr aa:bb:cc:dd:ee:ff STALE\n"
        b"192.0.2.2 dev eth0 INCOMPLETE\n"
        b"192.0.2.3 dev eth0 lladdr aa:bb:cc:dd:ee:ff FAILED\n"
        b"192.0.2.4 dev eth7 lladdr aa:bb:cc:dd:ee:ff REACHABLE\n"
    ))
    assert _attributes(neighbors, "eth0")["reported_neighbors"] == [
        {"ip": "192.0.2.1", "mac": "aa:bb:cc:dd:ee:ff", "state": "STALE"},
    ]
    assert not _attributes(neighbors, "eth7")


@pytest.mark.parametrize(("command", "platform", "stdout"), [
    ("display ip routing-table", "vrp", (
        b"Routing Table : blue\n"
        b"203.0.113.0/24 Static 60 0 D 192.0.2.1 Eth0\n"
        b"               Static 60 0 D 192.0.2.2 Eth0\n"
        b"Routing Table : red\n"
        b"203.0.113.0/24 Static 60 0 D 192.0.2.3 Eth0\n"
        b"198.51.100.0/24 Static 60 0 DB 0.0.0.0 NULL0\n"
    )),
    ("show ip route", "ios-xe", (
        b"Routing Table: blue\n"
        b"S  203.0.113.0/24 [1/0] via 192.0.2.1, Eth0\n"
        b"                 [1/0] via 192.0.2.2, Eth0\n"
        b"Routing Table: red\n"
        b"S  203.0.113.0/24 [1/0] via 192.0.2.3, Eth0\n"
        b"S  198.51.100.0/24 is directly connected, Null0\n"
    )),
])
def test_vendor_route_hints_preserve_context_and_all_observed_next_hops(make_capture, command, platform, stdout):
    _, writes = make_capture(command, stdout, platform=platform)
    attrs = _attributes(writes, "Eth0")
    assert {row["next_hop"] for row in attrs["route_hints:blue"]} == {"192.0.2.1", "192.0.2.2"}
    assert [row["next_hop"] for row in attrs["route_hints:red"]] == ["192.0.2.3"]
    assert not _attributes(writes, "Null0")
    assert all(row["prefix"] == "203.0.113.0/24" for values in attrs.values() for row in values)


@pytest.mark.asyncio
async def test_q37_archived_outputs_write_minimal_topology_and_filter_revoked_sources(tmp_path, monkeypatch):
    configured = os.environ.get("ANTHILL_R1_Q37_ARCHIVE")
    archive = Path(configured) if configured else ROOT / ".anthill/ctbench/20261209-082017-Q37"
    if not configured and not (archive / "state.sqlite3").is_file():
        pytest.skip("Recorded Q37 SDK, SQLite and raw archive required")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from run_p3_stabilization_replay import replay

    directory = tmp_path / "q37-topology"
    result = await replay(Namespace(
        archive=archive, run_dir=directory, model="deepseek-flash", stop_after=12,
        disable_query_reuse=False, capture_root=ROOT / "CTBench_question/37",
    ))
    store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    case_id = result.case_id
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        pool = tx.topology(case_id)
        observations = {row.observation_id: row for row in tx.observations(case_id)}
        evidence = tx.evidence(case_id)
    assert len(evidence) == len(observations) == 9
    assert not pool.edges
    by_device = {(node.object.identity["device"], node.object.identity.get("name")): node
                 for node in pool.nodes.values()}
    client = by_device["EMPLOYEE_WIFI_CLIENT02", "eth0"].attributes
    assert client["ip_addresses"][0]["address"] == "10.1.110.245/24"
    assert client["route_hints:main"][0]["next_hop"] == "10.1.110.254"
    assert {row["ip"] for row in client["reported_neighbors"]} == {"10.1.110.253", "10.1.110.254"}
    assert by_device["CORE_SW_01", "Vlanif202"].attributes["route_hints:default"][0]["prefix"] == "0.0.0.0/0"
    [default] = by_device["BJHQ_CSR1000V_GW_01", None].attributes["route_hints:default"]
    assert default["next_hop"] == "100.100.100.254"
    assert "out_interface" not in default

    captures = store.raw_outputs(case_id)
    for node in pool.nodes.values():
        for sources in node.attribute_sources.values():
            for source in sources:
                for locator in source.refs:
                    origin, digest, start, end = source_locator(locator)
                    [blob] = [item for item in observations[origin].raw_output_refs if item.stream == "stdout"]
                    assert digest == blob.digest and 0 <= start < end <= blob.captured_bytes
                    assert captures.read_range(digest, blob.captured_bytes, start, end).data.strip()

    wire = json.loads((directory / "0013-request.json").read_bytes())
    view = json.loads(wire["messages"][-1]["content"])["context_pack"]["topology"]
    assert view["nodes"]
    revoked = "CORE_SW_01"
    epoch = ContextEpochs(**{key: next(iter(observations.values())).payload[key]
                             for key in ContextEpochs.model_fields})
    ledger = InMemoryEvidenceLedger()
    for record in evidence:
        ledger.append_once(record)

    def permitted(row):
        return row.device != revoked

    selection = select_topology(
        topology=pool, observations=tuple(observations.values()), ledger=ledger,
        epochs=epoch, capabilities=CapabilityRegistry(()), permits=permitted,
        raw_material=topology_source_lookup(
            store, case, DiagnosisTrace(case_id, None), epoch, allow_text=True, scan_limit=1_048_576,
            permits_observation=permitted,
        ),
    )
    assert selection.nodes and all(node.object.identity["device"] != revoked for node in selection.nodes)
