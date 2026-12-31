from anthill.context.logical_topology_projection import project_logical
from anthill.topology.derived import LogicalTopology
from anthill.topology.expansion import CliOutput
from anthill.topology.investigation import questions


def test_vlan_hints_ranges_parallel_links_and_unresolved():
    config = "display current-configuration"
    outputs = [
        CliOutput(
            "A",
            config,
            "vlan batch 1 to 4094\ninterface GE1\n port default vlan 110\n"
            "interface GE2\n port default vlan 110\ninterface GE3\n port default vlan 110",
            "O1",
        ),
        CliOutput(
            "B",
            config,
            "interface GE1\n port default vlan 110\ninterface GE2\n"
            " port default vlan 110\ninterface GE3\n port trunk allow-pass vlan 110",
            "O2",
        ),
        CliOutput("A", "display stp brief", "0 GE1 ALTE discarding", "O3"),
        CliOutput(
            "A", "display lldp neighbor brief", "GE1 90 GE1 B\nGE2 90 GE2 B\nGE3 90 GE3 B", "O4"
        ),
    ]
    result = project_logical(LogicalTopology(outputs, 0), {"A", "B"}, "VLAN 110")
    l2 = result["l2"]
    selection = LogicalTopology(outputs, 0).for_devices({"A", "B"})
    pending = questions(selection, "VLAN 110")
    assert len(pending) == 3
    assert {key[1] for key in pending} == {"STP", "VLAN"}
    assert all(row["observation_refs"] for row in pending.values())
    assert pending == questions(selection, "", vlans=[110])
    assert not questions(selection.snapshot.for_devices({"A"}), "VLAN 110")
    assert list(l2["mentions"]) == ["110"]
    assert l2["ranges"] == [
        dict(first=1, last=4094, observation_refs=[dict(observation_id="O1", line_range=[1, 1])])
    ]
    assert [e["stp"] for e in l2["adjacencies"]] == ["blocked", "unknown"]
    assert l2["unresolved"][0]["reason"] == "tag_mismatch"
    assert result["l3"]["path_gap"] == "source_and_destination_not_bound"


def test_ambiguous_flow_unresolved_ecmp_and_truncation():
    outputs = [
        CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24\n inet 10.0.0.2/24", "O1"),
        CliOutput(
            "A",
            "ip route",
            "\n".join(f"default via 10.0.1.{i} dev eth0" for i in range(1, 11)),
            "O2",
        ),
    ]
    view = LogicalTopology(outputs, 0)
    initial = project_logical(view, {"A", "B"}, "from A to 192.0.2.1")
    assert initial["missing_devices"] == ["B"]
    assert "forward_paths" not in initial["l3"]
    assert len(initial["l3"]["other_forwarding"][0]["terminals"]) == 10
    l3 = project_logical(view, {"A"}, "", flow=("10.0.0.1", "192.0.2.1"))["l3"]
    selection = view.for_devices({"A"})
    [gap] = questions(selection, "from A to 192.0.2.1").values()
    assert gap["scope"] == {"source": "A", "destination": "192.0.2.1"}
    pending = questions(selection, "", ("10.0.0.1", "192.0.2.1"))
    paths = [row["context"] for key, row in pending.items() if key[1] == "L3"]
    assert sum("unknown_owner" in context for context in paths) == 8
    assert any("超出" in context for context in paths)
    assert any("unknown_source" in context for context in paths)
    lookups = questions(selection, "", addresses=["192.0.2.1"])
    assert len(lookups) == 10
    assert all("unknown_owner" in r["context"] for r in lookups.values())
    assert l3["forward_paths_truncated"] and len(l3["forward_paths"]) == 8
    assert len(l3["other_forwarding"][0]["terminals"]) == 2
    assert {p["status"] for p in l3["forward_paths"]} == {"unknown_owner"}
    assert l3["reverse_paths"][0]["status"] == "unknown_source"


def test_invalid_routes_do_not_suppress_other_layers():
    view = LogicalTopology(
        [
            CliOutput("A", "ip route", "unparseable", "O1"),
            CliOutput("A", "display current-configuration", "hrp enable\nvlan 20", "O2"),
        ],
        0,
    )
    result = project_logical(view, {"A"}, "192.0.2.1 unreachable")
    assert result["l3"]["status"] == "conflicting_or_unparseable_inputs"
    assert (
        result["functional"]["devices"][0]["dependencies"]["hrp"]["setting"][0]["value"] == "enable"
    )
    assert result["l2"]["mentioned_only"] == [20]


def test_path_tool_groups_lines_without_mutating_route_cache():
    from anthill.topology.trace import TraceInput

    view = LogicalTopology(
        [
            CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O1"),
            CliOutput("B", "ip addr", "1: eth0: UP\n inet 10.0.0.2/24", "O2"),
            CliOutput("A", "ip route", "10.0.0.0/24 dev eth0", "O3"),
        ],
        0,
    )
    request = TraceInput(source="10.0.0.1", destination="10.0.0.2", purpose="Inspect path")
    [path] = view.page(request)["rows"]
    assert path["observation_refs"] == [dict(observation_id="O1", line_range=[1, 2])]
    assert path["target_observation_refs"] == [dict(observation_id="O2", line_range=[1, 2])]
    assert path["hops"][0]["reverse"]["observation_refs"] == [
        dict(observation_id="O3", line_range=[1, 1])
    ]
    assert path["hops"][0]["evidence"]["observation_refs"] == []
    assert "refs" in next(view.paths.trace(request.source, request.destination))["hops"][0]


def test_shared_ecmp_and_ambiguous_owner_do_not_expand_peer_tables():
    from anthill.topology.query import QueryTopologyInput
    from anthill.topology.trace import TraceInput

    outputs = [
        CliOutput("A", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O1"),
        CliOutput(
            "A", "ip route", "default via 10.0.0.2 dev eth0\ndefault via 10.0.0.3 dev eth0", "O2"
        ),
        CliOutput("B", "ip addr", "1: eth0: UP\n inet 10.0.0.2/24", "O3"),
        CliOutput("C", "ip addr", "1: eth0: UP\n inet 10.0.0.3/24", "O4"),
        CliOutput("B", "ip route", "default via 10.0.0.3 dev eth0", "O5"),
        CliOutput("B", "display current-configuration", "hrp enable", "O6"),
    ]
    snapshot = LogicalTopology(outputs, 1, gaps_by_device={"B": 1})
    query = QueryTopologyInput(layer="l3", address="192.0.2.5", purpose="Check peers")
    trace = TraceInput(source="10.0.0.1", destination=query.address, purpose="Check branches")
    local = snapshot.for_devices({"A"})
    page = local.page(query)
    assert page["captures"] == 2 and page["excluded"] == 0
    assert sorted(r["target"] for r in page["rows"]) == ["B", "C"]
    assert page["rows"] == [r for r in snapshot.page(query)["rows"] if r["source"] == "A"]
    assert (
        local.page(QueryTopologyInput(layer="functional", purpose="Check bindings"))["rows"] == []
    )
    branches = local.page(trace)["rows"]
    assert {tuple(row["devices"]) for row in branches} == {("A", "B"), ("A", "C")}
    assert all(row["status"] == "outside_scope" for row in branches)
    assert "O5" not in str(branches) and "source_neighbor" not in str(branches)
    assert any(p["devices"] == ["A", "B", "C"] for p in snapshot.page(trace)["rows"])

    outputs.append(CliOutput("D", "ip addr", "1: eth0: UP\n inet 10.0.0.2/24", "O7"))
    changed = LogicalTopology(outputs, 0)
    now = changed.for_devices({"A"}).page(query)
    assert now["snapshot"] != page["snapshot"]
    assert now["rows"] == [r for r in changed.page(query)["rows"] if r["source"] == "A"]
    assert [r["target"] for r in now["rows"] if "target" in r] == ["C"]
    assert now["rows"][-1]["status"] == "ambiguous_owner"


def test_ledger_retains_unparseable_route_gap():
    outputs = [
        CliOutput("R1", "ip addr", "1: eth0: UP\n inet 10.0.0.1/24", "O1"),
        CliOutput("R1", "ip route", "unparseable", "O2"),
    ]
    view = LogicalTopology(outputs, 0).for_devices({"R1"})
    [gap] = questions(view, "from R1 to 192.0.2.1").values()
    assert "解析未完成" in gap["context"]
    assert gap["scope"]["src_ip"] == "10.0.0.1"
