"""Read-only VRP evidence derivation through the offline archive and Runtime handoff."""


from pathlib import Path


from anthill.network.vrp_topology import parse_vrp_topology

ROOT = Path(__file__).resolve().parents[2]
CAPTURES = ROOT / "CTBench_question" / "1"


def capture(device, command):
    return (CAPTURES / device / (command.replace(" ", "_") + ".txt")).read_bytes()


def test_real_vrp_ranges_and_explicit_relations():
    local = "CORE_SW_01"
    for command in (
        "display interface brief", "display ip interface brief", "display vrrp verbose",
        "display vlan",
    ):
        stdout = capture(local, command)
        facts = parse_vrp_topology(local, command, stdout)
        assert facts
        for fact in facts:
            assert all(0 <= start < end <= len(stdout) for start, end in fact.ranges)
            assert fact.object.identity["device"] == local
        if command == "display interface brief":
            ge7, = (fact for fact in facts if fact.object.identity.get("name") == "GE1/0/7")
            assert ge7.attributes["physical_state"] == ge7.attributes["protocol_state"] == "down"
            assert ge7.attributes["physical_marker"] is None
        if command == "display ip interface brief":
            vif, = (fact for fact in facts if fact.object.identity.get("name") == "Vlanif120")
            assert vif.attributes["reported_ip_prefix"] == "10.1.120.253/24"
        if command == "display vlan":
            tagged = [
                fact for fact in facts
                if fact.binding and fact.object.identity.get("vlan_id") == "120"
            ]
            assert {fact.interface for fact in tagged} == {
                "Eth-Trunk1", *(f"GE1/0/{i}" for i in range(3, 8)),
            }
            ge7, = (fact for fact in tagged if fact.interface == "GE1/0/7")
            assert ge7.attributes == {"tagging": "tagged", "reported_port_state": "down"}
            assert len(ge7.ranges) == 2
            first, second = (stdout[start:end] for start, end in ge7.ranges)
            assert b"120" in first and b"TG:" in first and b"GE1/0/7(D)" in second
            assert any(fact.attributes.get("tagging") == "untagged" for fact in facts)
        if command == "display vrrp verbose":
            assert sum(fact.binding == "vrrp_interface" for fact in facts) == 6
            assert all("master_priority" not in fact.attributes for fact in facts)
            vif = [fact for fact in facts if fact.object.identity.get("interface") == "Vlanif120"]
            assert any(fact.attributes == {"state": "Master"} for fact in vif)
            assert any(fact.attributes == {"effective_priority": 120} for fact in vif)
    full_config = capture(local, "display current-configuration")
    command = "display current-configuration interface Vlanif120"
    start = full_config.index(b"interface Vlanif120")
    section = full_config[start:full_config.index(b"#", start)]
    assert not parse_vrp_topology(local, command, full_config)
    assert not parse_vrp_topology(local, command, section)
    assert not parse_vrp_topology(local, "display ospf lsdb", capture(local, "display ospf lsdb"))
