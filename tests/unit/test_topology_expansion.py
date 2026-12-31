"""Offline projections, including line-level checks against the Q37 CLI fixtures."""

from pathlib import Path

import networkx as nx
import pytest

from anthill.topology.expansion import CliOutput, Link, functional_graph, route_graph, vlan_graph

CONFIG = "display current-configuration"
LINK = Link(("a", "GE1"), ("b", "GE2"), ("physical", 1))
ROOT = Path(__file__).resolve().parents[2] / "CTBench_question/37"
CSR = "BJHQ_CSR1000V_GW_01"


def q37(device, command=CONFIG):
    file = ROOT / device / (command.replace(" ", "_") + ".txt")
    return CliOutput(device, command, file.read_text(), f"{device}/{command}")


def config(device, text):
    return CliOutput(device, CONFIG, text, device)


def test_vlan_mst_and_bidirectional_discovery():
    commands = [CONFIG, "display stp brief"]
    outputs = [q37(d, c) for d in ["Core_SW_01", "AGG_SW_01"] for c in commands]
    outputs += [q37("Core_SW_01", "display lldp neighbor brief")]
    reverse = Link(("AGG_SW_01", "HGE1/0/1"), ("Core_SW_01", "GE1/0/3"), ("physical", 3))
    g = vlan_graph(outputs, 110, [reverse])
    assert g.number_of_edges() == 1
    edge = g.edges["AGG_SW_01", "Core_SW_01", 0]
    assert edge["stp"] == "forwarding" and edge["tagged"]
    assert ("physical", 3) in edge["refs"]
    assert ("Core_SW_01/display stp brief", 15) in edge["refs"]
    assert not vlan_graph(outputs, 20).has_edge("AGG_SW_01", "Core_SW_01")


def test_vlan_tag_mismatch_and_blocked_are_not_forwarding():
    a = config("a", "interface GigabitEthernet1\n port default vlan 110")
    b = config("b", "interface GE2\n port trunk allow-pass vlan 100 to 120")
    mismatch = vlan_graph([a, b], 110, [LINK])
    assert not mismatch.edges
    assert mismatch.graph["unresolved"][0][1] == "tag_mismatch"
    b = config("b", b.text + "\n port trunk pvid vlan 110")
    assert vlan_graph([a, b], 110, [LINK]).edges["a", "b", 0]["stp"] == "unknown"
    blocked = CliOutput("a", "display stp brief", "0 GE1 ALTE discarding", "s")
    assert vlan_graph([a, b, blocked], 110, [LINK]).edges["a", "b", 0]["stp"] == "blocked"


def test_q37_candidate_path_and_recursive_egress():
    outputs = []
    for d in ["Core_SW_01", "FW_02", CSR, "ChinaUnicom_SW", "SZ_Core"]:
        if d in {CSR, "SZ_Core"}:
            outputs.extend([q37(d, "show running-config"), q37(d, "show ip route")])
        else:
            outputs.extend([q37(d), q37(d, "display ip routing-table")])
    g = route_graph(outputs, "114.114.114.114")
    assert nx.shortest_path(g, "Core_SW_01", "ChinaUnicom_SW") == [
        "Core_SW_01",
        "FW_02",
        CSR,
        "ChinaUnicom_SW",
    ]
    edge = g.edges[CSR, "ChinaUnicom_SW", 0]
    assert edge["interface"] == "GE1"
    assert edge["refs"][0] == (f"{CSR}/show ip route", 15)
    assert g.nodes["ChinaUnicom_SW"]["terminals"][0]["status"] == "connected"
    assert g.nodes["SZ_Core"]["terminals"][0]["interface"] == "Vlan100"


def test_longest_match_ecmp_vrf_and_duplicate_owners():
    routes = CliOutput(
        "a",
        "display ip routing-table",
        """0.0.0.0/0 Static 60 0 D 10.0.0.4 GE3
192.0.2.0/24 OSPF 10 1 D 10.0.0.2 GE1
             OSPF 10 1 D 10.0.0.3 GE2""",
        "r",
    )
    outputs = [
        routes,
        config("b", "interface GE1\n ip address 10.0.0.2/24"),
        config("c", "interface GE1\n ip address 10.0.0.3/24"),
        config("d", "interface GE1\n ip address 10.0.0.2/24\n ip binding vpn-instance red"),
    ]
    g = route_graph(outputs, "192.0.2.9")
    assert set(g["a"]) == {"b", "c"}
    assert g.edges["a", "c", 0]["refs"][:2] == (("r", 2), ("r", 3))
    outputs.append(config("e", "interface GE1\n ip address 10.0.0.2/24"))
    g = route_graph(outputs, "192.0.2.9")
    assert set(g["a"]) == {"c"}
    assert g.nodes["a"]["terminals"][0]["status"] == "ambiguous_owner"


@pytest.mark.parametrize(
    "line,status",
    [
        ("S* 0.0.0.0/0 [1/0] via 10.0.0.1", "recursive_loop"),
        ("S 192.0.2.0/24 [1/0] via 10.0.0.1", "unresolved_gateway"),
        ("S 192.0.2.0/24 is directly connected, Null0", "discard"),
    ],
)
def test_unsupported_forwarding_never_creates_edges(line, status):
    g = route_graph([CliOutput("a", "show ip route", line, "r")], "192.0.2.1")
    assert not g.edges
    assert g.nodes["a"]["terminals"][0]["status"] == status


def test_incomplete_table_cannot_fall_back_to_default():
    with pytest.raises(ValueError, match="Incomplete"):
        route_graph(
            [
                CliOutput(
                    "a",
                    "display ip routing-table",
                    "Routes : 2\n0.0.0.0/0 Static 60 0 D 10.0.0.2 GE1",
                    "r",
                )
            ],
            "192.0.2.1",
        )


def test_policy_zone_nat_and_ha_are_distinct():
    g = functional_graph([q37("FW_01"), q37("FW_02"), q37(CSR, "show running-config")])
    assert g.has_edge(("FW_02", "interface", "Eth-Trunk3"), ("FW_02", "zone", "trust"))
    rule = ("FW_02", "rule", "to_internet")
    assert {
        v[2] for _, v, d in g.out_edges(rule, data=True) if d["relation"] == "source-address"
    } == {f"10.1.{x}.0 mask 255.255.255.0" for x in (10, 120, 30, 40)}
    assert ("FW_01", "hrp", "enable") in g
    assert ("FW_02", "hrp", "standby-device") in g
    assert ("FW_02", "hrp", "enable") not in g
    assert g.has_edge((CSR, "acl", "2000"), (CSR, "nat_pool", "NAT_POOL"))
    assert g.edges[(CSR, "interface", "GE1"), (CSR, "nat_role", "inside"), 0]["refs"][-1] == (
        f"{CSR}/show running-config",
        208,
    )


def test_protocol_states_are_observations():
    core = "Core_SW_01"
    g = functional_graph(
        [
            q37(core),
            q37(core, "display vrrp verbose"),
            q37(core, "display ospf peer"),
            q37(CSR, "show ip ospf neighbor"),
        ]
    )
    vip = [
        d
        for u, v, d in g.edges(data=True)
        if u == (core, "interface", "Vlanif110") and v == (core, "virtual_ip", "10.1.110.254")
    ]
    assert {x["relation"] for x in vip} == {"vrrp", "vrrp_state"}
    assert [d["state"] for d in vip if d["relation"] == "vrrp_state"] == ["Master"]
    assert (
        g.edges[(core, "interface", "Vlanif201"), (core, "ipv4", "10.1.200.1"), 0]["state"]
        == "FULL"
    )
    assert (
        g.edges[(CSR, "interface", "Port-channel1"), (CSR, "ipv4", "10.1.200.17"), 0]["state"]
        == "INIT"
    )


def test_q37_endpoint_path_uses_runtime_vip_owner_only():
    client = "EMPLOYEE_WIFI_CLIENT02"
    server = "GoogleWebServer01"
    outputs = [
        q37(client, "ip route"),
        q37(server, "ip addr"),
        q37(CSR, "show ip route"),
        q37(CSR, "show running-config"),
    ]
    for device in ["Core_SW_01", "FW_02", "ChinaUnicom_SW"]:
        outputs.extend([q37(device), q37(device, "display ip routing-table")])
    target = "114.114.114.114"
    assert not route_graph(outputs, target)[client]
    outputs.extend(q37(d, "display vrrp verbose") for d in ("Core_SW_01", "Core_SW_02"))
    graph = route_graph(outputs, target)
    assert nx.shortest_path(graph, client, server) == [
        client,
        "Core_SW_01",
        "FW_02",
        CSR,
        "ChinaUnicom_SW",
        server,
    ]
    assert nx.utils.graphs_equal(graph, route_graph(reversed(outputs), target))


def test_reciprocal_hrp_requires_unique_pair_and_both_sources():
    a, b = q37("FW_01"), q37("FW_02")
    left = ("FW_01", "interface", "Eth-Trunk1")
    right = ("FW_02", "interface", "Eth-Trunk1")
    g = functional_graph([a, b, a])
    edge = g.edges[left, right, 0]
    assert edge["relation"] == "hrp_peer_candidate"
    assert {r[0] for r in edge["refs"]} == {a.observation_id, b.observation_id}
    assert nx.utils.graphs_equal(g, functional_graph([b, a]))
    assert not functional_graph([a, b, config("third", b.text)]).has_edge(left, right)


def test_conflicting_snapshots_are_not_merged_by_arrival_order():
    a = config("a", "interface GE1\n ip nat inside")
    b = config("a", "interface GE1\n ip nat outside")
    with pytest.raises(ValueError, match="Select one observation"):
        functional_graph([a, b])
