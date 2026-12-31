"""Forwarding facts and branch evidence. Fixtures are real Q0037 CLI outputs."""

from collections import Counter
from itertools import permutations
from pathlib import Path

import pytest

from anthill.topology.expansion import (
    CliOutput,
    ForwardingEvidence,
    PathExplorer,
    functional_graph,
    lldp_links,
    route_graph,
)

ROOT = Path(__file__).resolve().parents[2] / "CTBench_question/37"
CSR = "BJHQ_CSR1000V_GW_01"
CLIENT = "10.1.110.245"
PUBLIC = "114.114.114.114"


@pytest.fixture(scope="module")
def outputs():
    commands = {
        "display current-configuration",
        "show running-config",
        "display ip routing-table",
        "show ip route",
        "display vrrp verbose",
        "display ospf peer",
        "show ip ospf neighbor",
        "display lldp neighbor brief",
        "show lldp neighbors",
        "ip addr",
        "ip route",
        "display ip interface brief",
        "show ip interface brief",
        "display arp",
        "display arp all",
        "show ip arp",
        "ip neigh show dev eth0",
        "display mac-address",
        "show mac address-table",
    }
    return [
        CliOutput(p.parent.name, command, p.read_text(), str(p.relative_to(ROOT)))
        for p in sorted(ROOT.glob("*/*.txt"))
        if (command := p.stem.replace("_", " ")) in commands
    ]


@pytest.fixture(scope="module")
def explorer(outputs):
    return PathExplorer(outputs)


def test_lldp_and_ospf_formats(outputs):
    links = lldp_links(outputs)
    assert len(links) == 45 and all(r.left[0] != r.right[0] for r in links)
    assert any(r.left == (CSR, "GE4") and r.right == ("PE1", "Ethernet2/0/0") for r in links)
    assert any(r.left == ("PE1", "Ethernet2/0/0") and r.right == (CSR, "GE4") for r in links)
    graph = functional_graph(outputs)
    rows = [e for _, _, e in graph.edges(data=True) if e["relation"] == "ospf_neighbor"]
    assert Counter(r["state"] for r in rows) == {"FULL": 26, "INIT": 1}
    assert ("FW_02/display_ospf_peer.txt", 6) in graph.edges[
        ("FW_02", "interface", "Eth-Trunk3"), ("FW_02", "ipv4", "10.1.200.6"), 0
    ]["refs"]


def test_recursive_age_and_vpn_boundary(outputs):
    g = route_graph(outputs, "10.2.20.1")
    (stop,) = g.nodes[CSR]["terminals"]
    assert stop["status"] == "unknown_owner" and stop["interface"] == "GE4"
    assert [n for _, n in stop["refs"]] == [43, 48]
    assert not g.has_edge(CSR, "PE1")


def test_actual_ingress_vrrp_and_original_address_return(explorer):
    (branch,) = explorer.trace(CLIENT, PUBLIC)
    first, *_, last = branch["hops"]
    assert branch["status"] == "target"
    assert first["evidence"]["vrrp"] == "match"
    assert first["evidence"]["states"] == ["stale"]
    assert first["source_neighbor"]["learned_ports"] == ["GE1/0/5"]
    assert ("Core_SW_01/display_mac-address.txt", 17) in first["source_neighbor"]["refs"]
    assert last["evidence"]["learned_ports"] == ["GE1/0/4"]
    assert last["reverse"]["statuses"] == ["no_match"]
    (back,) = explorer.trace(PUBLIC, CLIENT)
    assert back["status"] == "no_match" and back["devices"][-1] == "ChinaUnicom_SW"
    (guest,) = explorer.trace("10.1.120.228", PUBLIC)
    assert guest["hops"][0]["peer"] == "Core_SW_01"


def test_ecmp_does_not_drop_a_missing_neighbor(explorer):
    branches = {b["devices"][1]: b for b in explorer.trace("10.1.200.21", CLIENT)}
    assert set(branches) == {"Core_SW_01", "Core_SW_02"}
    assert all(b["status"] == "target" for b in branches.values())
    assert branches["Core_SW_01"]["hops"][-1]["evidence"]["neighbor"] == "observed"
    gap = branches["Core_SW_02"]["hops"][-1]["evidence"]
    assert gap["neighbor"] == "not_seen" and gap["observations"] == ["Core_SW_02/display_arp.txt"]


def test_q37_matrix(explorer, outputs):
    addresses = [
        line.split()[1].split("/")[0]
        for o in outputs
        if o.command == "ip addr"
        for line, _ in o.lines()
        if line.startswith("inet ") and not line.startswith("inet 127.")
    ]
    addresses += ["10.1.50.1", "10.1.60.2", "200.200.200.100"]
    assert len(set(addresses)) == 26
    ends = Counter()
    gaps = Counter()
    for src, dst in permutations(addresses, 2):
        for b in explorer.trace(src, dst):
            ends[b["status"]] += 1
            if b["status"] == "target":
                missing = [h for h in b["hops"] if h["evidence"]["neighbor"] != "observed"]
                if missing:
                    gaps["last" if missing[-1] == b["hops"][-1] else "earlier"] += 1
    assert ends == {"target": 520, "unknown_owner": 168, "no_match": 154}
    assert gaps == {"last": 168, "earlier": 4}


def test_scope_and_conflicting_neighbors():
    def lookup(*rows):
        return ForwardingEvidence(rows).lookup("a", "default", "10.0.0.1", "eth0")

    def neigh(body, vrf="default"):
        return CliOutput("a", "ip neigh show dev eth0", body, "obs", vrf)

    line = "10.0.0.1 lladdr 00:11:22:33:44:55 STALE"
    assert lookup(neigh(line, "red"))["neighbor"] == "not_collected"
    assert lookup(neigh(""))["neighbor"] == "not_seen"
    assert lookup(neigh("10.0.0.1 FAILED"))["neighbor"] == "unresolved"
    assert lookup(neigh(line + "\n" + line.replace("55", "56")))["neighbor"] == "conflict"
    assert (
        lookup(neigh(line.replace(" lladdr", " dev eth1 lladdr")))["neighbor"] == "other_interface"
    )
    with pytest.raises(ValueError, match="Incomplete"):
        lookup(CliOutput("a", "display arp", "Total:1 Dynamic:1", "truncated"))


def test_wrong_virtual_mac_is_retained_as_a_conflict(outputs):
    changed = [
        CliOutput(
            o.device,
            o.command,
            o.text.replace("00:00:5e:00:01:05", "00:00:5e:00:01:07"),
            o.observation_id,
        )
        if o.command.startswith("ip neigh")
        else o
        for o in outputs
    ]
    (branch,) = PathExplorer(changed).trace(CLIENT, PUBLIC)
    assert branch["hops"][0]["evidence"]["vrrp"] == "conflict"


def test_forwarding_loop_and_incomplete_sibling():
    rows = [
        CliOutput(h, "ip addr", f"1: eth0: UP\ninet 10.0.0.{n}/24", "i" + h)
        for h, n in (("a", 1), ("b", 2))
    ]
    routes = [
        CliOutput(
            "a", "ip route", "default via 10.0.0.2 dev eth0\ndefault via 10.0.0.3 dev eth0", "r1"
        ),
        CliOutput("b", "ip route", "default via 10.0.0.1 dev eth0", "r2"),
    ]
    assert {b["status"] for b in PathExplorer(rows + routes).trace("10.0.0.1", PUBLIC)} == {
        "unknown_owner",
        "loop",
    }
    assert {b["status"] for b in PathExplorer(rows + routes[:1]).trace("10.0.0.1", PUBLIC)} == {
        "unknown_owner",
        "missing_table",
    }


def test_learning_scope_conflicts_and_counts():
    arp = CliOutput("a", "display arp", "10.0.0.1 0011-2233-4455 12 D/10 GE1", "arp")

    def lookup(text):
        fdb = CliOutput("a", "display mac-address", text, "mac")
        return ForwardingEvidence([arp, fdb]).lookup("a", "default", "10.0.0.1", "Vlanif10")

    assert lookup("0011-2233-4455 20/-/- GE1 dynamic -")["fdb"] == "not_seen"
    entry = "0011-2233-4455 10/-/- GE1 dynamic -"
    assert lookup(entry + "\n" + entry)["learned_ports"] == ["GE1"]
    assert lookup(entry + "\n" + entry.replace("GE1", "GE2"))["fdb"] == "ambiguous"
    with pytest.raises(ValueError, match="Incomplete MAC"):
        lookup(entry + "\nTotal items: 2")


def test_q37_first_hop_gap_and_reverse_gap(explorer):
    (first,) = explorer.trace("10.2.30.1", "10.2.20.1")
    assert first["neighbor_gaps"] == ["SH_STO_PC01"]
    (public,) = explorer.trace(CLIENT, PUBLIC)
    assert public["return_gaps"] == ["ChinaUnicom_SW"]
    assert public["neighbor_gaps"] == []
