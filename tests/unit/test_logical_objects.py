"""Model-facing topology replay over original dual-core and Q37 CLI captures."""

from pathlib import Path

from anthill.context.logical_topology_projection import compact_logical, project_logical
from anthill.topology.collection import COMMANDS
from anthill.topology.derived import LogicalTopology
from anthill.topology.expansion import CliOutput

ROOT = Path(__file__).resolve().parents[2] / "CTBench_question"
CONFIG = "display current-configuration"
CORES = ["Core_SW_01", "Core_SW_02"]


def replay(case, devices, question, commands=COMMANDS):
    outputs = []
    for device in devices:
        for cmd in commands:
            path = ROOT / str(case) / device / (cmd.replace(" ", "_") + ".txt")
            if path.exists():
                text = path.read_text()
                if text.strip() and not any(
                    line.startswith("Error:") for line in text.splitlines()
                ):
                    outputs.append(CliOutput(device, cmd, text, f"O{len(outputs) + 1}"))
    view = LogicalTopology(outputs, 0)
    logical = project_logical(view, set(devices), question)
    assert isinstance(logical, dict)
    return logical, view


def test_dual_core_comparison_distinguishes_interface_and_virtual_addresses():
    logical, _ = replay(
        1,
        CORES,
        "VLAN 120",
        [CONFIG, "display ip interface brief", "display vrrp verbose", "display ospf peer"],
    )
    table = logical["interface_comparison"].splitlines()
    rows = [line for line in table if line.startswith("|Vlanif120|")]
    assert len(rows) == 2
    for device, line in zip(CORES, rows, strict=True):
        _, interface, owner, vrf, ip, config, state, ospf, _ = line.split("|")
        assert (interface, owner, vrf) == ("Vlanif120", device, "default")
        assert ip.count("10.1.120.253") == 1 and "10.1.120.254" not in ip
        assert "VRID 6 10.1.120.254" in config
        assert "VRID 6 10.1.120.254 Master" in state
        assert ospf == "—"
    assert "O1 L99" in rows[0] and "O2 L21" in rows[0]
    assert any("FULL" in line for line in table if line.startswith("|Vlanif110|"))


def test_q37_projection_recovers_policy_conditions_and_route_order():
    gateway = "BJHQ_CSR1000V_GW_01"
    client, server = "EMPLOYEE_WIFI_CLIENT02", "GoogleWebServer01"
    devices = [
        *CORES,
        "AGG_SW_03",
        "HQ_HR_AP01",
        "FW_01",
        "FW_02",
        gateway,
        client,
        "ChinaUnicom_SW",
        server,
    ]
    question = "VLAN 110 from 10.1.110.245 to 114.114.114.114"
    logical, view = replay(37, devices, question)
    functions = {item["device"]: item["dependencies"] for item in logical["functional"]["devices"]}
    captures = {o.observation_id: o for o in view.outputs}
    for device in ("FW_01", "FW_02"):
        table = functions[device]["security_policies"].splitlines()
        policies = [row.split("|")[1:-1] for row in table[2:]]
        assert len(policies) == 10
        assert [r[0] for r in policies] == [
            target[2]
            for src, target, edge in view.functions.edges(data=True)
            if src[0] == device and edge["relation"] == "has_rule"
        ]
        expected = {
            (e["refs"][-1], e["relation"], t[2])
            for s, t, e in view.functions.edges(data=True)
            if s[0] == device and s[1] == "rule"
        }
        shown = set()
        assert functions[device]["hrp"]["peer_candidate"]
        fields = (
            "source-zone",
            "destination-zone",
            "source-address",
            "destination-address",
            "service",
            "action",
        )
        for policy in policies:
            for field, cell in zip(fields, policy[1:-1], strict=True):
                if cell == "—":
                    continue
                for entry in cell.split("; "):
                    value, refs = entry.rsplit(" (", 1)
                    for ref in refs.removesuffix(")").split(", "):
                        oid, line = ref.split(" L")
                        shown.add(((oid, int(line)), field, value))
                        assert captures[oid].device == device
                        assert (
                            captures[oid].text.splitlines()[int(line) - 1].strip()
                            == field + " " + value
                        )
        assert shown == expected
    assert len(view.outputs) == 68
    policy = next(row for row in policies if row[0] == "to_internet")
    assert {a.split(" (")[0] for a in policy[3].split("; ")} == {
        f"10.1.{x}.0 mask 255.255.255.0" for x in (10, 120, 30, 40)
    }
    assert policy[6].startswith("permit (")
    nat = functions[gateway]["nat"]
    assert "|2000|NAT_POOL|100.100.100.1–100.100.100.200 (" in nat["nat_source"]
    assert " L390)|Yes|" in nat["nat_source"] and " L392|" in nat["nat_source"]
    assert "|GE1|inside|去程1出|" in nat["interfaces"]
    assert "|Port-channel2|inside|去程1入|" in nat["interfaces"]
    assert "|Port-channel1|outside|—|" in nat["interfaces"]
    l3 = logical["l3"]
    assert l3["forward_paths"][0]["devices"] == [
        client,
        CORES[0],
        "FW_02",
        gateway,
        "ChinaUnicom_SW",
        server,
    ]
    assert l3["reverse_paths"][0]["status"] == "no_match"
    assert "未模拟 NAT" in logical["candidate_flow"]["limitations"]
    assert any(
        "Backup" in r
        for r in logical["interface_comparison"].splitlines()
        if r.startswith("|Vlanif120|")
    )
    compact = compact_logical(dict(logical_topology=logical, source_revision=dict(presentation={})))
    assert compact["logical_topology"]["interface_comparison"] == "OMITTED"
    assert all(
        r["details"] == "OMITTED" for r in compact["logical_topology"]["functional"]["devices"]
    )
    assert logical == project_logical(view, set(devices), question)


def test_repeated_policy_blocks_and_duplicate_conditions_keep_their_sources():
    block = "security-policy\n rule name same\n source-zone trust\n source-zone trust\n action "
    output = CliOutput("A", CONFIG, block + "permit\n#\n" + block + "deny", "O1")
    result = project_logical(LogicalTopology([output], 0), {"A"}, "")
    assert isinstance(result, dict)
    table = result["functional"]["devices"][0]["dependencies"]["security_policies"]
    first, second = table.splitlines()[2:]
    assert "|same|trust (O1 L3, O1 L4)|" in first
    assert "|permit (O1 L5)|" in first
    assert "|deny (O1 L11)|" in second


def test_local_parse_failure_keeps_other_captures_and_respects_scope():
    outputs = [
        CliOutput("A", "show running-config", "interface GE1\n ip address 999.1.1.1/24", "O1"),
        CliOutput("A", CONFIG, "hrp enable", "O2"),
        CliOutput("B", CONFIG, "hrp standby-device", "O3"),
        CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O4"),
    ]
    result = project_logical(LogicalTopology(outputs, 0), {"A"}, "192.0.2.1")
    assert isinstance(result, dict)
    assert (
        result["functional"]["devices"][0]["dependencies"]["hrp"]["setting"][0]["value"] == "enable"
    )
    assert result["gaps"][0]["observation_refs"] == [{"observation_id": "O1", "line_range": [1, 2]}]
    assert "10.0.0.1" in result["interface_comparison"]
    assert "O3" not in str(result)


def test_unresolved_nat_reference_and_shared_l2_gap_retain_sources():
    outputs = [
        CliOutput("A", "show running-config", "ip nat inside source list 5 pool P overload", "O1"),
        CliOutput("A", "display lldp neighbor brief", "GE1 90 GE2 B", "O2"),
        CliOutput("B", CONFIG, "vlan batch 10 20", "O3"),
    ]
    result = project_logical(LogicalTopology(outputs, 0), {"A", "B"}, "")
    assert isinstance(result, dict)
    rule = result["functional"]["devices"][0]["dependencies"]["nat"]["nat_source"]
    assert "|5 (UNRESOLVED)|P|UNRESOLVED|Yes|O1 L1|" in rule
    [gap] = result["l2"]["unresolved"]
    assert gap["vlans"] == [10, 20]
    assert gap["observation_refs"] == [dict(observation_id="O2", line_range=[1, 1])]


def test_l2_same_ports_with_different_tagging_stay_separate():
    config = "interface GE1\n port trunk allow-pass vlan 10 20\n port trunk pvid vlan 10"
    outputs = [
        CliOutput("A", CONFIG, config, "O1"),
        CliOutput("B", CONFIG, config, "O2"),
        CliOutput("A", "display lldp neighbor brief", "GE1 90 GE1 B", "O3"),
    ]
    result = project_logical(LogicalTopology(outputs, 0), {"A", "B"}, "")
    assert isinstance(result, dict)
    assert {row["vlans"][0]["vlan"]: row["tagged"] for row in result["l2"]["adjacencies"]} == {
        10: False,
        20: True,
    }
    assert "candidate_flow" not in result


def test_direction_and_neighbor_checks_survive_multiple_path_branches():
    outputs = [
        CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O1"),
        CliOutput(
            "A", "ip route", "default via 10.0.0.2 dev eth0\ndefault via 10.0.0.3 dev eth0", "O2"
        ),
        CliOutput("B", "ip addr", "1: eth0: UP\n inet 10.0.0.2/24", "O3"),
        CliOutput("C", "ip addr", "1: eth0: UP\n inet 10.0.0.3/24", "O4"),
        CliOutput("A", "show running-config", "interface eth0\n ip nat outside", "O5"),
    ]
    view = LogicalTopology(outputs, 0)
    result = project_logical(view, {"A", "B", "C"}, "", flow=("10.0.0.1", "192.0.2.1"))
    assert isinstance(result, dict)
    paths = result["l3"]["forward_paths"]
    assert {p["devices"][-1] for p in paths} == {"B", "C"}
    assert all(p["hop_evidence"][0]["next_hop"] == {"neighbor": "not_collected"} for p in paths)
    assert (
        "去程1出, 去程2出"
        in result["functional"]["devices"][0]["dependencies"]["nat"]["interfaces"]
    )
    assert result["l3"]["reverse_paths"][0]["nat_simulated"] is False
    assert "other_forwarding" not in result["l3"]


def test_nat_pool_conflict_keeps_both_definitions_and_unverified_reference():
    config = (
        "ip nat pool P 10.0.0.1 10.0.0.3 netmask 255.255.255.0\n"
        "ip nat pool P 10.0.0.4 10.0.0.5 netmask 255.255.255.0\n"
        "ip access-list standard 5\nip nat inside source list 5 pool P"
    )
    output = CliOutput("A", "show running-config", config, "O1")
    logical = project_logical(LogicalTopology([output], 0), {"A"}, "")
    nat = logical["functional"]["devices"][0]["dependencies"]["nat"]
    assert "|5|P|UNRESOLVED|No|O1 L4|" in nat["nat_source"]
    assert [(r["first"], r["observation_refs"][0]["line_range"]) for r in nat["defines_pool"]] == [
        ("10.0.0.1", [1, 1]),
        ("10.0.0.4", [2, 2]),
    ]


def test_no_flow_explains_gaps_and_indexes_real_commands():
    logical, view = replay(
        1,
        CORES,
        "VLAN 120",
        [CONFIG, "display ip interface brief", "display vrrp verbose", "display ospf peer"],
    )
    assert logical["observation_index"] == [
        dict(id=o.observation_id, device=o.device, command=o.command) for o in view.outputs
    ]
    assert logical["captures"] == len(logical["observation_index"]) == 8
    assert "原始回显" in logical["guidance"]["legend"]
    assert "源地址" in logical["l3"]["reason"] and "目的地址" in logical["l3"]["reason"]
    for term in ("LLDP", "mentioned_only", "omitted_vlans", "query_topology"):
        assert term in logical["l2"]["note"]
    assert logical["functional"]["status"] == "no_additional_parsed_functions"
    assert "接口对照表" in logical["functional"]["note"]
    assert "Router ID" in logical["interface_comparison_note"]
    assert list(logical).index("interface_comparison_note") < list(logical).index(
        "interface_comparison"
    )
    compact = compact_logical(dict(logical_topology=logical, source_revision=dict(presentation={})))
    reduced = compact["logical_topology"]
    assert reduced["observation_index"] == logical["observation_index"]
    assert "interface_comparison_note" not in reduced
    assert "预算" in reduced["omission_reason"]
    assert "接口对照表" not in reduced["functional"]["note"]


def test_index_is_limited_to_local_inputs_and_cited_boundary_sources():
    outputs = [
        CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O1"),
        CliOutput("A", "ip route", "default via 10.0.0.2 dev eth0", "O2"),
        CliOutput("B", "ip addr", "1: eth0: UP\n inet 10.0.0.2/24", "O3"),
        CliOutput("B", "ip route", "default via 10.0.0.1 dev eth0", "O4"),
        CliOutput("C", CONFIG, "hrp enable", "O5"),
    ]
    view = LogicalTopology(outputs, 0)
    local = project_logical(view, {"A"}, "")
    assert [r["id"] for r in local["observation_index"]] == ["O1", "O2"]
    branch = project_logical(view, {"A"}, "", flow=("10.0.0.1", "192.0.2.1"))
    assert [r["id"] for r in branch["observation_index"]] == ["O1", "O2", "O3"]
    assert branch["captures"] == 2
    assert "范围外" in branch["guidance"]["scope"]
    assert "outside_scope" in branch["l3"]["status_notes"]
    assert "O4" not in str(branch) and "O5" not in str(branch)
