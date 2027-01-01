from anthill.host.physical import physical_facts
from anthill.topology.derived import LogicalTopology
from anthill.topology.expansion import CliOutput

LLDP = "display lldp neighbor brief"


def test_conflicting_endpoint_blocks_both_directions_and_unknown_neighbor_is_hidden():
    snapshot = LogicalTopology(
        [
            CliOutput("A", LLDP, "GE1 B GE2 120\nGE1 Hidden GE9 120", "O1"),
            CliOutput("B", LLDP, "GE2 a GE1 120", "O2"),
            CliOutput("C", "ip addr", "3: eth0: <UP>\n inet 192.0.2.1/24", "O3"),
            CliOutput("D", "display current-configuration", "sysname d", "O4"),
            CliOutput("E", "show running-config", "hostname F", "O5"),
        ],
        0,
    )
    local, pairs, leads = physical_facts(snapshot)
    assert local == {
        ("A", "GE1"): ("O1", 1),
        ("B", "GE2"): ("O2", 1),
        ("C", "eth0"): ("O3", 1),
        ("D", ""): ("O4", 1),
    }
    assert not pairs
    assert leads == [["A:GE1", "B:GE2"], ["B:GE2", "A:GE1"]]


def test_no_combining_conflicting_versions_or_old_and_new_snapshots():
    a = CliOutput("A", LLDP, "GE1 B GE2 120", "O1")
    b = CliOutput("B", LLDP, "GE2 A GE1 100", "O2")
    changed = CliOutput("B", LLDP, "GE3 A GE1 100", "O3")
    assert physical_facts(LogicalTopology([a, b], 0))[1] == [(("A", "GE1"), ("B", "GE2"))]
    for outputs in ([a, changed], [a, b, changed], [a]):
        assert not physical_facts(LogicalTopology(outputs, 0))[1]
