"""Archived CLI extraction through the production commit and projection paths."""

import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import connect

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.topology.relations import RouteObservation
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.cli_topology import (
    extract_cli_topology,
    scoped_public_ipv4_route,
    source_locator,
)
from anthill.topology.pool import TopologyPool
from anthill.network.raw_outputs import RawOutputStore
from anthill.topology.query import TopologySelection, material_anchor, select_topology

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def make_capture(tmp_path):
    store = SQLiteDomainStore(tmp_path / "capture.sqlite")
    archive = store.raw_outputs("case:topology")

    def capture(
        command, stdout, *, device="PEER", platform="linux", truncated=False, source=None, label="",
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
            observation_id=f"obs:{device}{label}", request_id=request.request_id, case_id=request.case_id,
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
    attrs = {}
    for obj, fields, _ in writes:
        if isinstance(obj, ObjectRef) and obj.identity.get("name") == interface:
            attrs.update(fields)
    return attrs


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


def _routes(writes, interface, table):
    from anthill.topology.relations import RelationInput, RouteNextHopRef

    return [
        row.target_object.model_dump(exclude={"kind", "observer"}, exclude_none=True)
        for row, _, _ in writes if isinstance(row, RelationInput)
        and isinstance(row.target_object, RouteNextHopRef)
        and row.target_object.routing_context == table
        and row.target_object.out_interface == interface
    ]


def test_linux_gateway_table_and_reported_neighbor_mappings_are_local_clues(make_capture):
    _, routes = make_capture("ip route", (
        b"default via 192.0.2.1 dev eth0\n"
        b"192.0.2.0/24 dev eth0 scope link\n"
        b"198.51.100.0/24 table blue proto static\n"
        b"    nexthop via 192.0.2.2 dev eth0 weight 1\n"
        b"    nexthop via 192.0.2.3 dev eth0 weight 1\n"
        b"blackhole 203.0.113.0/24\n"
    ))
    assert _routes(routes, "eth0", "main") == [
        {"prefix": "0.0.0.0/0", "routing_context": "main",
         "out_interface": "eth0", "next_hop": "192.0.2.1"},
        {"prefix": "192.0.2.0/24", "routing_context": "main", "out_interface": "eth0"},
    ]
    assert {row["next_hop"] for row in _routes(routes, "eth0", "blue")} == {
        "192.0.2.2", "192.0.2.3",
    }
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
    blue, red = (_routes(writes, "Eth0", table) for table in ("blue", "red"))
    assert {row["next_hop"] for row in blue} == {"192.0.2.1", "192.0.2.2"}
    assert [row["next_hop"] for row in red] == ["192.0.2.3"]
    assert not _routes(writes, "Null0", "red")
    assert all(row["prefix"] == "203.0.113.0/24" for row in blue + red)


def test_exact_public_route_proof_uses_only_complete_cited_p7_rows():
    directory = ROOT / ".anthill/ctbench/c0-p7-live-20261209/run-01"
    if not (directory / "state.sqlite3").is_file():
        pytest.skip("Recorded P7 SDK, SQLite and raw archive required")
    case_id = json.loads((directory / "run-01.json").read_bytes())["case_id"]
    # Historical observation fixtures are immutable; do not open v13 as a v14 graph.
    original = directory / "state.sqlite3"
    with closing(connect(original.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (13,)
        observations = [ObservationRecord.model_validate_json(payload) for (payload,) in db.execute(
            "SELECT payload FROM observations WHERE case_id = ?", (case_id,),
        )]
    [row] = [row for row in observations if row.device == "CORE_SW_01"
             and row.request.args.get("command") == "display ip routing-table"]
    [stdout] = [ref for ref in row.raw_output_refs if ref.stream == "stdout"]
    archive = RawOutputStore(directory / "state.sqlite3.raw_outputs", case_id)
    data = archive.read_capture(stdout.digest, stdout.captured_bytes, account=lambda _: None)
    expected = RouteObservation(
        prefix="0.0.0.0/0", routing_context="default",
        next_hop="10.1.200.5", out_interface="Vlanif202",
    )
    witnesses = ((243, 268), (425, 527))
    assert scoped_public_ipv4_route(row, stdout, data, [(0, 4096)], expected) == witnesses
    assert scoped_public_ipv4_route(row, stdout, data, [(0, 451), (451, 4096)], expected) == witnesses
    assert not scoped_public_ipv4_route(row, stdout, data, [(0, 451), (452, 4096)], expected)
    assert not scoped_public_ipv4_route(row, stdout, data, [(425, 4096)], expected)
    assert not scoped_public_ipv4_route(row, stdout, data, [(4096, len(data))], expected)
    assert not scoped_public_ipv4_route(
        row, stdout, data, [(0, 4096)], expected.model_copy(update={"next_hop": "10.1.200.6"}),
    )
    writes = extract_cli_topology(row, archive)
    routes = _routes(writes, "Vlanif202", "default")
    assert len(routes) == 4
    from anthill.topology.relations import RelationInput, RouteNextHopRef

    source_ranges = {
        relation.target_object.prefix: {
            source_locator(locator)[2:] for locator in source.refs
        }
        for relation, _, source in writes
        if isinstance(relation, RelationInput) and isinstance(relation.target_object, RouteNextHopRef)
        and relation.target_object.routing_context == "default"
        and relation.target_object.out_interface == "Vlanif202"
    }
    assert source_ranges[expected.prefix] == set(witnesses)
    assert all((425, 527) not in spans for prefix, spans in source_ranges.items()
               if prefix != expected.prefix)


def test_scoped_route_report_and_remote_address_visibility(make_capture):
    rib, routes = make_capture("display ip routing-table", (
        b"Routing Table : blue\n"
        b"0.0.0.0/0 Static 60 0 D 192.0.2.2 Eth0\n"
    ), device="CORE", platform="vrp", label="-rib")
    lldp, neighbors = make_capture("display lldp neighbor brief", (
        b"Local Interface Exptime(s) Neighbor Interface Neighbor Device\n"
        b"Eth0 120 Eth1 PEER\n"
    ), device="CORE", platform="vrp", label="-lldp")
    peer, addresses = make_capture("display ip interface brief", (
        b"Interface Physical Protocol IP address/Mask VPN instance Description\n"
        b"Eth1 up up 192.0.2.2/24 blue link\n"
    ), platform="ctbench-display", source="CTBENCH_STATIC_REPLAY", label="-ip")
    observations = {row.observation_id: row for row in (rib, lldp, peer)}

    def source(ref):
        identity, digest, start, end = source_locator(ref)
        raw, = observations[identity].raw_output_refs
        return identity if digest == raw.digest and 0 <= start < end <= raw.captured_bytes else None

    def locate(ref):
        identity = source(ref)
        return material_anchor(observations[identity]) if identity else None

    known = frozenset({"CORE", "PEER"})
    combined = TopologyPool(case_id=rib.case_id).ingest(
        (), attributes=(*routes, *neighbors, *addresses), locate=locate,
    )
    [original] = [edge for edge in combined.edges.values() if edge.relation_type == "ROUTE_NEXT_HOP"]
    assert not any(edge.relation_type == "PHYSICAL_LINK" for edge in combined.edges.values())
    epochs = ContextEpochs(config_epoch="config:fixture", state_epoch="state:fixture")

    def projection(permitted, rows=None):
        return select_topology(
            topology=combined, observations=tuple(rows or observations.values()), ledger=InMemoryEvidenceLedger(),
            epochs=epochs, capabilities=CapabilityRegistry(()), raw_material=source,
            devices=known, permits=permitted,
        )

    visible = projection(lambda row: True)
    [match] = visible.reference_associations(original.id).matches
    assert match.endpoint.identity == {"device": "PEER", "name": "Eth1"}
    assert match.address_observation_refs == (peer.observation_id,)
    expired = peer.model_copy(update={"payload": {**peer.payload, "state_epoch": "state:retired"}})
    for restricted in (
        projection(lambda row: row.device != "PEER"),
        projection(lambda row: True, (rib, lldp, expired)),
    ):
        assert not restricted.reference_associations(original.id).matches
        [report] = restricted.find_reported_next_hops("192.0.2.2", "CORE", "blue")
        assert report.id == original.id and report.resolution == "UNRESOLVED"
    assert visible.find_reported_next_hops("192.0.2.2", "CORE", "blue")[0].id == original.id
    assert not visible.find_interface_address("192.0.2.2", "CORE", "blue")
    assert not visible.find_reported_next_hops("192.0.2.2", "CORE", "red")


@pytest.mark.parametrize(("device", "command", "platform", "next_hop"), [
    ("FW_02", "display ip routing-table", "ctbench-display", "10.1.200.22"),
    ("BJHQ_CSR1000V_GW_01", "show ip route", "ctbench-show", "100.100.100.254"),
])
def test_q37_default_route_keeps_local_egress_and_capture_source(make_capture, device, command, platform, next_hop):
    filename = command.replace(" ", "_") + ".txt"
    raw = (ROOT / "CTBench_question" / "37" / device / filename).read_bytes()
    record, writes = make_capture(command, raw, device=device, platform=platform, source="CTBENCH_STATIC_REPLAY")

    def locate(ref):
        ident, digest, start, end = source_locator(ref)
        assert ident == record.observation_id and digest == record.raw_output_refs[0].digest
        assert 0 <= start < end <= len(raw)
        return material_anchor(record)

    graph = TopologyPool(case_id=record.case_id).ingest((), attributes=writes, locate=locate)
    [original] = [e for e in graph.edges.values() if getattr(e.target, "prefix", "") == "0.0.0.0/0"]
    assert original.target.observer == device and original.target.next_hop == next_hop
    assert all(locate(ref) for source in original.sources for ref in source.refs)
    assert not any(e.relation_type == "PHYSICAL_LINK" for e in graph.edges.values())
    if command == "show ip route":
        assert original.target.out_interface is None
        assert original.attributes["connected_egress_candidate"] == {
            "routing_context": "default", "connected_prefix": "100.100.100.0/24",
            "interface": "GigabitEthernet1"}
