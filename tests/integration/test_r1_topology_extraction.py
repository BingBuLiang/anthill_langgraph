"""Archived CLI extraction through the production commit and projection paths."""

import json
import os
from argparse import Namespace
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import connect

import pytest

from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.evidence.topology_sources import topology_source_lookup
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.observations import ObservationRecord, RawOutputRef
from anthill.contracts.relations import RouteObservation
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
    from anthill.contracts.relations import RelationInput, RouteNextHopRef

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
    from anthill.contracts.relations import RelationInput, RouteNextHopRef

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


@pytest.mark.asyncio
async def test_q37_archived_outputs_write_minimal_topology_and_filter_revoked_sources(typed_archive_handoff, tmp_path, monkeypatch):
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
    by_device = {(node.object.identity["device"], node.object.identity.get("name")): node
                 for node in pool.nodes.values()}
    client_node = by_device["EMPLOYEE_WIFI_CLIENT02", "eth0"]
    client = client_node.attributes
    assert client["ip_addresses"][0]["address"] == "10.1.110.245/24"
    assert any(row.value.next_hop == "10.1.110.254" for row in pool.route_observations(client_node.id))
    assert {row["ip"] for row in client["reported_neighbors"]} == {"10.1.110.253", "10.1.110.254"}
    assert any(row.value.prefix == "0.0.0.0/0" for row in pool.route_observations(
        by_device["CORE_SW_01", "Vlanif202"].id,
    ))
    [default] = pool.route_observations(by_device["BJHQ_CSR1000V_GW_01", None].id)
    assert default.value.next_hop == "100.100.100.254" and default.value.out_interface is None

    captures = store.raw_outputs(case_id)
    for entity in (*pool.edges.values(), *pool.nodes.values()):
        sources = (*entity.sources, *(entry for rows in entity.attribute_sources.values() for entry in rows))
        for source in sources:
            for locator in source.refs:
                if not (parsed := source_locator(locator)):
                    continue
                origin, digest, start, end = parsed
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

    # One historical row losing its exact support must not revoke three sibling
    # values or the independently reported interface.
    core_interface = by_device["CORE_SW_01", "Vlanif202"]
    core_routes = pool.route_observations(core_interface.id)
    assert len(core_routes) == 4
    [core_default] = [row for row in core_routes if row.value.prefix == "0.0.0.0/0"]
    [row_locator] = [ref for source in core_default.sources for ref in source.refs
                     if source_locator(ref)[2:] == (425, 527)]
    resolver = topology_source_lookup(
        store, case, DiagnosisTrace(case_id, None), epoch, allow_text=True, scan_limit=1_048_576,
    )
    scoped = select_topology(
        topology=pool, observations=tuple(observations.values()), ledger=ledger, epochs=epoch,
        capabilities=CapabilityRegistry(()),
        raw_material=lambda ref: None if ref == row_locator else resolver(ref),
    )
    assert core_interface.id in {node.id for node in scoped.nodes}
    assert {
        row.summary.target_object.prefix for row in scoped.edges
        if row.summary.relation_type == "ROUTE_NEXT_HOP"
        and row.summary.source_object == core_interface.object
    } == {row.value.prefix for row in core_routes if row != core_default}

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


def test_typed_route_binding_needs_exact_observer_egress_and_rechecks_remote_evidence(make_capture):
    from anthill.contracts.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path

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
    outside = TopologyPool(case_id=rib.case_id).ingest((), attributes=(*routes, *addresses), locate=locate)
    assert not any(edge.resolves for edge in outside.bind_corroborated_endpoints(known, locate).edges.values())
    bound = combined.bind_corroborated_endpoints(known, locate)
    assert bound.edges[original.id] == original
    [binding] = [edge for edge in bound.edges.values() if edge.resolves == original.id]
    assert {source(ref) for ref in binding.sources[0].refs} == set(observations)
    assert not any(edge.relation_type == "PHYSICAL_LINK" for edge in bound.edges.values())
    epochs = ContextEpochs(config_epoch="config:fixture", state_epoch="state:fixture")

    def projection(permitted, rows=None, graph=bound):
        return select_topology(
            topology=graph, observations=tuple(rows or observations.values()), ledger=InMemoryEvidenceLedger(),
            epochs=epochs, capabilities=CapabilityRegistry(()), raw_material=source,
            devices=known, permits=permitted,
        )

    start = ObjectRef(object_type="DEVICE", identity={"device": "CORE"})
    query = PathQuery(kind="ROUTE_CANDIDATE", start=start, destination="203.0.113.4", routing_context="blue")
    visible = projection(lambda row: True)
    one_hop = reconstruct_path(query, visible, lambda _: None)
    [candidate] = one_hop.route_candidates
    assert candidate.report == original.target and candidate.report_ref == original.id
    assert candidate.resolution == "RESOLVED" and candidate.binding_refs == (binding.id,)
    assert candidate.resolved_endpoint.identity == {"device": "PEER", "name": "Eth1"}
    assert one_hop.completeness == "PARTIAL" and one_hop.operational_status == "UNVERIFIED"
    assert not one_hop.paths
    revoked = reconstruct_path(query, projection(lambda row: row.device != "PEER"), lambda _: None)
    [remaining] = revoked.route_candidates
    assert remaining.report == original.target and remaining.resolution == "UNRESOLVED"
    assert not remaining.binding_refs
    expired = peer.model_copy(update={"payload": {**peer.payload, "state_epoch": "state:retired"}})
    old = reconstruct_path(query, projection(lambda row: True, (rib, lldp, expired)), lambda _: None)
    assert old.route_candidates[0].resolution == "UNRESOLVED"
    assert bound.edges[original.id] == original
    assert visible.find_reported_next_hops("192.0.2.2", "CORE", "blue")[0].id == original.id
    assert not visible.find_interface_address("192.0.2.2", "CORE", "blue")
    assert not visible.find_reported_next_hops("192.0.2.2", "CORE", "red")
    mismatch = reconstruct_path(query.model_copy(update={"routing_context": "red"}), visible, lambda _: None)
    assert mismatch.completeness == "UNKNOWN" and not mismatch.route_candidates
    assert any("MISSING_KNOWLEDGE" in gap.detail for gap in mismatch.gaps)
    for kind in ("DATA_DERIVED", "DATA_OBSERVED"):
        unsupported = reconstruct_path(PathQuery(kind=kind, start=start), visible, lambda _: None)
        assert not unsupported.paths and unsupported.gaps[0].reason == "CAPABILITY_GAP"


# These are archived control-plane observations, never live device reads.
_VENDOR_CAPTURE = {
    "fw-rib": ("FW_02", "display ip routing-table", "ctbench-display"),
    "fw-ospf": ("FW_02", "display ospf peer", "ctbench-display"),
    "csr-ospf": ("BJHQ_CSR1000V_GW_01", "show ip ospf neighbor", "ctbench-show"),
    "csr-ip": ("BJHQ_CSR1000V_GW_01", "show ip interface brief", "ctbench-show"),
    "csr-config": ("BJHQ_CSR1000V_GW_01", "show running-config", "ctbench-show"),
    "csr-rib": ("BJHQ_CSR1000V_GW_01", "show ip route", "ctbench-show"),
    "csr-arp": ("BJHQ_CSR1000V_GW_01", "show ip arp", "ctbench-show"),
    "csr-lldp": ("BJHQ_CSR1000V_GW_01", "show lldp neighbors", "ctbench-show"),
    "isp-arp": ("ChinaUnicom_SW", "display arp", "ctbench-display"),
    "isp-ip": ("ChinaUnicom_SW", "display ip interface brief", "ctbench-display"),
}


def _cross_vendor(make_capture, keys, replacements=None, omitted=()):
    observations, writes = {}, []
    replacements = replacements or {}
    for key in keys:
        if key in omitted:
            continue
        device, command, platform = _VENDOR_CAPTURE[key]
        filename = command.replace(" ", "_") + ".txt"
        raw = (ROOT / "CTBench_question" / "37" / device / filename).read_bytes()
        if key in replacements:
            old, new = replacements[key]
            assert old in raw
            raw = raw.replace(old, new)
        record, derived = make_capture(command, raw, device=device.upper(), label="-" + key,
                                       platform=platform, source="CTBENCH_STATIC_REPLAY")
        observations[record.observation_id] = record
        writes.extend(derived)

    def resolve(ref):
        ident, digest, start, end = source_locator(ref)
        raw, = observations[ident].raw_output_refs
        assert digest == raw.digest and 0 <= start < end <= raw.captured_bytes
        return ident

    def locate(ref):
        return material_anchor(observations[resolve(ref)])

    graph = TopologyPool(case_id="case:topology").ingest((), attributes=writes, locate=locate)
    devices = frozenset(o.device for o in observations.values())
    bound = graph.bind_corroborated_endpoints(devices, locate)

    def selection(permits=lambda o: True, stale=None):
        rows = [o if not o.observation_id.endswith("-" + str(stale)) else o.model_copy(
            update={"payload": {**o.payload, "config_epoch": "old"}}) for o in observations.values()]
        return select_topology(topology=bound, observations=tuple(rows), ledger=InMemoryEvidenceLedger(),
            epochs=ContextEpochs(config_epoch="config:fixture", state_epoch="state:fixture"),
            capabilities=CapabilityRegistry(()), raw_material=resolve, devices=devices, permits=permits)

    [original] = [e for e in graph.edges.values() if getattr(e.target, "prefix", "") == "0.0.0.0/0"]
    assert original == bound.edges[original.id]
    bindings = [e for e in bound.edges.values() if e.resolves == original.id]
    return original, bindings, bound, selection, resolve


_OSPF_KEYS = ("fw-rib", "fw-ospf", "csr-ospf", "csr-config", "csr-ip")
_ARP_KEYS = ("csr-rib", "csr-ip", "csr-lldp", "csr-arp", "isp-arp", "isp-ip")


@pytest.mark.parametrize(("keys", "device", "name"), [
    (_OSPF_KEYS, "BJHQ_CSR1000V_GW_01", "Port-channel2"),
    (_ARP_KEYS, "CHINAUNICOM_SW", "Vlanif100"),
], ids=["reciprocal-ospf", "gateway-on-logical-interface"])
def test_q37_cross_vendor_exact_report_owner_and_each_required_source(make_capture, keys, device, name):
    original, bindings, graph, selection, resolve = _cross_vendor(make_capture, keys)
    binding, = bindings
    assert graph.nodes[binding.target].object.identity == {"device": device, "name": name}
    assert len(binding.sources) >= 1
    assert all({resolve(ref).split("-", 1)[1] for ref in material.refs} == set(keys)
               for material in binding.sources)
    if keys == _ARP_KEYS:
        assert original.target.out_interface is None
        assert original.attributes["connected_egress_candidate"] == {
            "routing_context": "default", "connected_prefix": "100.100.100.0/24",
            "interface": "GigabitEthernet1"}
    def resolved(projected):
        return [r for e in projected.edges for r in e.rows if r.source.edge_ref == original.id
                and not hasattr(r.right, "observer")]
    assert resolved(selection())
    # One denied or stale premise cannot authorize an identity binding.
    for key in keys[1:]:
        assert not resolved(selection(lambda row, denied=key: not row.observation_id.endswith("-" + denied)))
        assert not resolved(selection(stale=key))
    assert not any(e.relation_type == "PHYSICAL_LINK" for e in graph.edges.values())


@pytest.mark.parametrize(("keys", "replacements", "omitted"), [
    (_OSPF_KEYS, {}, ("csr-config",)),
    (_OSPF_KEYS, {"csr-config": (b"router-id 10.1.254.6", b"router-id 192.0.2.201")}, ()),
    (_OSPF_KEYS, {"csr-config": (b"network 10.1.200.22 0.0.0.0 area 0",
                                 b"network 10.1.200.22 0.0.0.0 area 42")}, ()),
    (_OSPF_KEYS, {"csr-config": (b"interface Port-channel2", b"interface Port-channel2\n vrf forwarding RED")}, ()),
    (_OSPF_KEYS, {"csr-ospf": (b"FULL/", b"INIT/")}, ()),
    (_ARP_KEYS, {}, ("isp-ip",)),
    (_ARP_KEYS, {}, ("csr-arp",)),  # LLDP alone is not ownership of a remote SVI.
    (_ARP_KEYS, {"isp-arp": (b"100.100.100.254 381f-0011-1200", b"100.100.100.254 7777-0011-1200")}, ()),
    (_ARP_KEYS, {"isp-ip": (b"Vlanif100                   100.100.100.254/24 up       up       --",
                            b"Vlanif100                   100.100.100.254/24 up       up       RED")}, ()),
    (_ARP_KEYS, {"csr-rib": (b"C        100.100.100.0/24", b"L        100.100.100.0/24")}, ()),
    (_ARP_KEYS, {"csr-arp": (b"Protocol  Address", b"VRF: RED\nProtocol  Address")}, ()),
    (_ARP_KEYS, {"csr-rib": (b"C        100.100.100.0/24",
                             b"S        100.100.100.254/32 [1/0] via 10.10.100.1\nC        100.100.100.0/24")}, ()),
    (_ARP_KEYS, {"csr-rib": (b"C        100.100.100.0/24",
                             b"C        100.100.100.0/24 is directly connected, GigabitEthernet9\nC        100.100.100.0/24")}, ()),
], ids=["no-local-metadata", "contradictory-rid", "mismatched-area", "same-ip-wrong-vrf",
        "neighbor-not-full", "remote-arp-alone", "physical-peer-not-router",
        "arp-mac-conflict", "overlapping-address-space", "not-connected", "scoped-arp", "conflicting-specific", "ambiguous-egress"])
def test_cross_vendor_rejects_incomplete_or_conflicting_binding(make_capture, keys, replacements, omitted):
    original, bindings, _, _, _ = _cross_vendor(make_capture, keys, replacements, omitted)
    assert original.target.next_hop and not bindings
