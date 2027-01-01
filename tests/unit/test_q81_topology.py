"""Q81 VRP captures. Route files preserve line numbers, with trailing whitespace removed."""

from pathlib import Path

import pytest

from anthill.host.topology_files import _l3
from anthill.topology.derived import LogicalTopology
from anthill.topology.expansion import CliOutput, ForwardingEvidence, PathExplorer, functional_graph
from anthill.topology.expansion.layer3 import address_rows
from anthill.topology.expansion.routes import RouteCountMismatch, parse_routes

ROOT = Path(__file__).resolve().parents[1] / "fixtures/q81"
BOARD = "Site2-BoardLeaf-01-B"
VIP = "40.1.6.1"
# O292 lines 182-185 and 232-234, O299 lines 1-3 and 73-75.
CONFIG = CliOutput(
    BOARD,
    "display current-configuration",
    """interface Vbdif8023
 ip binding vpn-instance vpn1
 ip address 40.1.6.3 255.255.255.240
 vrrp vrid 1 virtual-ip 40.1.6.1
interface Vlanif1014
 ip address 40.3.1.21 255.255.255.0
 vrrp vrid 1 virtual-ip 40.3.1.1""",
    "cfg",
)
STATE = CliOutput(
    BOARD,
    "display vrrp verbose",
    """Vbdif8023 | Virtual Router 1
State          : Master
Virtual IP     : 40.1.6.1
Vlanif1014 | Virtual Router 1
State          : Master
Virtual IP     : 40.3.1.1""",
    "state",
)


def test_vrrp_mixed_vrfs_agree_across_views():
    outputs = [STATE, CONFIG]
    view = LogicalTopology(outputs, 0)
    scopes = {
        (u[2], edge["relation"]): edge["vrf"]
        for u, _, edge in view.functions.edges(data=True)
        if edge["relation"].startswith("vrrp")
    }
    for relation in ("vrrp", "vrrp_state"):
        assert scopes["Vbdif8023", relation] == "vpn1"
        assert scopes["Vlanif1014", relation] == "default"
    assert set(_l3(view)["vrrp_lookups"]) == {"40.3.1.1"}
    assert not view.paths.owner_devices(VIP)
    assert view.paths.owner_devices("40.3.1.1") == {BOARD}
    assert PathExplorer(outputs, "vpn1").owner_devices(VIP) == {BOARD}
    assert VIP not in {row["address"] for row in address_rows(outputs)}
    [owner] = [row for row in address_rows(outputs, "vpn1") if row["address"] == VIP]
    assert {("cfg", 2), ("state", 3)} <= set(owner["refs"])
    evidence = ForwardingEvidence(outputs)
    hop = dict(via=VIP, interface="Eth-Trunk2.1", peer_interface="Vbdif8023")
    assert evidence.check("FW", BOARD, hop, "default")["vrrp"] is None
    assert evidence.check("FW", BOARD, hop, "vpn1")["vrrp"] == "unverified"


def test_ospf_subinterfaces_in_distinct_vpns():
    # Core-MCE-01 configuration lines 55-64 and OSPF peer lines 4-7, 25-28.
    config = CliOutput(
        "Core-MCE-01",
        "display current-configuration",
        """interface GE1/0/0.1
 ip binding vpn-instance LAN-VPN
 ip address 98.79.65.1 255.255.255.0
 dot1q termination vid 10
#
interface GE1/0/0.2
 ip binding vpn-instance GFA-VPN
 ip address 99.60.54.1 255.255.255.0
 dot1q termination vid 20
#""",
        "cfg",
    )
    peers = CliOutput(
        config.device,
        "display ospf peer",
        """OSPF Process 1 with Router ID 98.79.65.1
 Area 0.0.0.0 interface 98.79.65.1 (GE1/0/0.1)'s neighbors
  Router ID: 98.79.65.2             Address : 98.79.65.2
  State    : Full                    Mode    : Nbr is Master        Priority: 1
OSPF Process 2 with Router ID 99.60.54.1
 Area 0.0.0.2 interface 99.60.54.1 (GE1/0/0.2)'s neighbors
  Router ID: 99.60.54.2             Address : 99.60.54.2
  State    : Full                    Mode    : Nbr is Master        Priority: 1""",
        "peer",
    )
    graph = functional_graph(iter([peers, config]))
    rows = {u[2]: e for u, _, e in graph.edges(data=True) if e["relation"] == "ospf_neighbor"}
    assert {k: r["vrf"] for k, r in rows.items()} == {
        "GE1/0/0.1": "LAN-VPN",
        "GE1/0/0.2": "GFA-VPN",
    }
    assert {("cfg", 7), ("peer", 8)} <= set(rows["GE1/0/0.2"]["refs"])


@pytest.mark.parametrize(
    "device,destinations,branches",
    [
        ("BoardLeaf-02", 31, 43),
        ("ServerLeaf-01", 29, 39),
        ("Site1-ServerLeaf-01", 39, 59),
        ("Site2-BoardLeaf-02-B", 28, 37),
        ("Site2-ServerLeaf-01", 34, 49),
        ("Site2-ServerLeaf-02", 34, 49),
    ],
)
def test_recursive_routes_preserve_all_branches(device, destinations, branches):
    text = (ROOT / f"{device}.stdout").read_text()
    capture = CliOutput(device, "display ip routing-table", text, "rib")
    routes = parse_routes(capture, "default")
    assert len(routes) == branches
    assert len({r.prefix for r in routes}) == destinations
    assert len(_l3(LogicalTopology([capture], 0))["routes"]) == branches
    if device == "Site2-BoardLeaf-02-B":
        assert [(r.interface, r.refs) for r in routes if str(r.prefix) == "40.1.1.0/24"] == [
            ("GE1/0/1", (("rib", 18),)),
            ("GE1/0/0", (("rib", 18), ("rib", 19))),
        ]
    with pytest.raises(RouteCountMismatch):
        parse_routes(CliOutput(device, capture.command, text.rsplit("\n", 2)[0], "cut"), "default")


@pytest.mark.parametrize("change", ["wrong_destinations", "lost_ecmp", "changed_cost", "duplicate"])
def test_incomplete_or_inconsistent_recursive_table(change):
    lines = (ROOT / "Site2-BoardLeaf-02-B.stdout").read_text().splitlines()
    if change == "wrong_destinations":
        lines[4] = lines[4].replace("28", "27")
    elif change == "lost_ecmp":
        del lines[11]
    elif change == "changed_cost":
        lines[18] = lines[18].replace("60   0", "60   1")
    else:
        lines[18] = lines[18].replace("GE1/0/0", "GE1/0/1")
    output = CliOutput(BOARD, "display ip routing-table", "\n".join(lines), "bad")
    with pytest.raises(RouteCountMismatch):
        parse_routes(output, "default")


def test_explicit_scope_conflict_and_same_interface_on_another_device():
    conflict = CliOutput(BOARD, STATE.command, STATE.text, "conflict", "vpn2")
    other = CliOutput("other", STATE.command, STATE.text, "other")
    outputs = [CONFIG, conflict, other]
    states = {
        u[0]: edge["vrf"]
        for u, _, edge in functional_graph(outputs).edges(data=True)
        if edge["relation"] == "vrrp_state" and u[2] == "Vbdif8023"
    }
    assert states == {BOARD: "unknown", "other": "default"}
    assert PathExplorer(outputs).owner_devices(VIP) == {"other"}
    for vrf in ("vpn1", "vpn2"):
        assert not PathExplorer(outputs, vrf).owner_devices(VIP)


def test_malformed_recursive_continuation_is_not_silently_dropped():
    lines = (ROOT / "Site2-BoardLeaf-02-B.stdout").read_text().splitlines()
    lines[18] = lines[18].replace("GE1/0/0", "")
    with pytest.raises(ValueError, match="Unsupported route"):
        parse_routes(
            CliOutput(BOARD, "display ip routing-table", "\n".join(lines), "bad"), "default"
        )


def test_protocol_scope_survives_unrelated_projection_parse_failure():
    from anthill.context.logical_topology_projection import _function_edges

    invalid = CliOutput(
        "other", CONFIG.command, "interface GE0\n ip address 999.1.1.1 255.255.255.0", "bad"
    )
    gaps = []
    edges = list(_function_edges(LogicalTopology([CONFIG, STATE, invalid], 0), gaps))
    assert gaps
    assert [
        e["vrf"] for u, _, e, _ in edges if u[2] == "Vbdif8023" and e["relation"] == "vrrp_state"
    ] == ["vpn1"]


def vpn_inputs():
    # dsh.jsonl line 2834, O487 lines 56-58 and O504 lines 166-172, full tables.
    import json

    data = json.loads((ROOT / "vpn.json").read_text())
    return data["query"], {o["observation_id"]: CliOutput(**o) for o in data["outputs"]}


def test_q81_vpn_tables_and_scope_isolation():
    from anthill.topology.collection import missing_commands

    _, rows = vpn_inputs()
    vpn = rows["O568"]
    assert missing_commands([vpn.command, vpn.command + " verbose"], set()) == [vpn.command]
    assert not parse_routes(vpn, "default")
    assert len(parse_routes(vpn, "vpn4")) == 8
    for oid, name, count in [("O591", "GFA-VPN", 71), ("O610", "LAN-VPN", 90)]:
        routes = parse_routes(rows[oid], name)
        assert len(routes) == count
        assert ":" in str(routes[0].via)
    view = LogicalTopology(rows.values(), 0)
    layer = _l3(view)
    assert len(layer["routes"]) == 25
    assert len(layer["vrfs"]["vpn4"]["routes"]) == 8
    assert len(layer["vrfs"]["vpn5"]["routes"]) == 1
    assert not view.paths.owner_devices("30.1.4.1")
    assert view.paths_for("vpn4").owner_devices("30.1.4.1") == {vpn.device}


def test_q81_vpn_wrong_header_and_conflict_do_not_poison_default():
    from dataclasses import replace

    _, rows = vpn_inputs()
    vpn = rows["O568"]
    bad = replace(vpn, text=vpn.text.replace("Table : vpn4", "Table : vpn5"))
    with pytest.raises(ValueError):
        parse_routes(bad, "vpn4")
    assert not parse_routes(bad, "vpn5")
    view = LogicalTopology([*rows.values(), replace(bad, observation_id="duplicate")], 0)
    assert vpn.device in view.paths_for("vpn4").invalid
    assert not view.paths.invalid and not view.paths_for("vpn5").invalid


def test_q81_gateway_requires_matching_access_evidence():
    from dataclasses import replace

    query, rows = vpn_inputs()

    def trace(inputs):
        selection = LogicalTopology(inputs, 0).for_devices(None)
        return next(selection.trace(query["src_ip"], query["dst_ip"]))["terminal"]

    terminal = trace(rows.values())
    assert terminal["status"] == "unknown_owner"  # default lookup remains independent
    [gateway] = terminal["gateway_candidates"]
    assert (gateway["device"], gateway["vrf"], gateway["interface"]) == (
        "SITE3-SERVERLEAF-01",
        "vpn4",
        "Vbdif40",
    )
    assert {oid for oid, _ in gateway["refs"]} >= {"O486", "O490", "O504"}
    [route] = gateway["routes"]
    assert (route["via"], route["status"]) == ("3.1.5.1", "unresolved_overlay")
    assert ("O568", 9) in route["refs"]
    for missing in ("O486", "O490", "O504"):
        assert not trace(v for k, v in rows.items() if k != missing).get("gateway_candidates")
    arp = rows["O486"]
    rows["O486"] = replace(arp, text=arp.text.replace("00c0-0004", "00c0-0001"))
    assert not trace(rows.values()).get("gateway_candidates")


def test_q81_path_query_keeps_overlapping_addresses_in_the_requested_vrf():
    from dataclasses import replace

    from anthill.topology.trace import TraceInput

    query, rows = vpn_inputs()
    config = rows["O504"]
    overlap = replace(
        config, device="other", observation_id="other", text=config.text.replace("vpn4", "vpn5")
    )
    view = LogicalTopology([*rows.values(), overlap], 0)
    request = TraceInput(
        source="30.1.4.1", destination=query["dst_ip"], purpose=query["purpose"], vrf="vpn4"
    )
    [branch] = view.page(request)["rows"]
    assert branch["devices"] == [config.device]
    assert branch["status"] == "unresolved_overlay"
    assert branch["terminal"]["observation_refs"] == [
        {"observation_id": "O568", "line_range": [9, 9]}
    ]
    [other] = view.page(request.model_copy(update={"vrf": "vpn5"}))["rows"]
    assert other["devices"] == ["other"] and other["status"] == "missing_table"
    [public] = view.page(request.model_copy(update={"vrf": "default"}))["rows"]
    assert public["status"] == "unknown_source"


def test_q81_absent_instances_and_truncated_tables():
    from dataclasses import replace

    _, rows = vpn_inputs()
    vpn = rows["O568"]
    for text in ("Info: Nonexistent VPN instance.", "Info: The VPN instance does not exist."):
        assert not parse_routes(replace(vpn, text=text), "vpn4")
    with pytest.raises(RouteCountMismatch):
        parse_routes(replace(vpn, text=vpn.text.rsplit("\n", 1)[0]), "vpn4")
