"""Exercise actual model inputs over local Q37 CLI captures and scripted SDK decisions."""

import json
from collections import Counter
from pathlib import Path

from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import actions, handoff, update
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.case.finish import readiness
from anthill.evidence.tools import ReadObservationInput
from anthill.host.coverage import complete_coverage
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

ROOT = Path(__file__).resolve().parents[2] / "CTBench_question/37"
GW = "BJHQ_CSR1000V_GW_01"
CORE = "CORE_SW_01"
AGG = "AGG_SW_01"
CONFIG = "display current-configuration"
ROUTE = "display ip routing-table"
STP = "display stp brief"
LLDP = "display lldp neighbor brief"


def check_locators(value):
    if isinstance(value, list):
        for item in value:
            check_locators(item)
    elif isinstance(value, dict):
        assert not {"refs", "target_refs", "mention_refs"} & value.keys()
        for key, item in value.items():
            if key.endswith("observation_refs"):
                for locator in item:
                    ReadObservationInput.model_validate_json(json.dumps(locator))
            else:
                check_locators(item)


async def test_active_q37(tmp_path, monkeypatch):
    commands = {
        "Core_SW_01": [LLDP, CONFIG, STP, ROUTE, "display vrrp verbose"],
        AGG: [STP, CONFIG],
        GW: ["show lldp neighbors", "show running-config", "show ip route"],
        "FW_02": [ROUTE, CONFIG],
        "EMPLOYEE_WIFI_CLIENT02": ["ip addr", "ip route"],
        "ChinaUnicom_SW": [ROUTE, CONFIG],
        "GoogleWebServer01": ["ip addr", "ip route"],
        "FW_01": [ROUTE, CONFIG],
    }
    captures = {
        name.upper(): {
            cmd: (ROOT / name / (cmd.replace(" ", "_") + ".txt")).read_text() for cmd in cmds
        }
        for name, cmds in commands.items()
    }
    domain = sorted(captures.keys() - {"FW_01"})
    record = record_nodes(
        ["task:question"],
        *(dict(id=d, type="device") for d in captures),
        basis="unresolved",
        note="Check LLDP candidates.",
    )
    links = [
        (CORE, AGG, "GE1/0/3", "HGE1/0/1"),
        (CORE, "FW_02", "GE1/0/9", "GE1/0/1"),
        (GW, "FW_02", "Gi3", "GE1/0/3"),
        (GW, "CHINAUNICOM_SW", "Gi1", "GE1/0/1"),
    ]
    turns = Counter()
    submitted = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            if ctx["inbound"]:
                if n == len(captures) + 4:
                    rows = ctx["projection"]["observation_summary"]
                    oid = next(
                        r["observation_id"]
                        for r in rows[GW]
                        if "lldp" in r["command"]
                    )
                    return [("record_evidence", dict(observation_id=oid, line_ranges=[[9, 9]]))]
                if n == len(captures) + 5:
                    return [
                        record_nodes(
                            ["E3"],
                            relations=[
                                dict(
                                    source=GW,
                                    relation="physical_link",
                                    target="FW_01",
                                    properties=dict(source_port="Gi2", target_port="GE1/0/3"),
                                )
                            ],
                        )
                    ]
                return [
                    (
                        "report",
                        dict(request_id=ctx["inbound"][0], reason="LLDP shows FW_01 on Gi2."),
                    ),
                    WAIT,
                ]
            if n <= len(captures):
                device = list(captures)[n - 1]
                return [read(next(iter(captures[device])), device)]
            if n == len(captures) + 1:
                rows = ctx["projection"]["observation_summary"]
                ids = {
                    device: r["observation_id"]
                    for device, group in rows.items() for r in group if "lldp" in r["command"]
                }
                return [
                    record,
                    *[
                        (
                            "record_evidence",
                            dict(observation_id=ids[device], line_ranges=[[a, a], [b, b]]),
                        )
                        for device, a, b in [(CORE, 5, 10), (GW, 6, 10)]
                    ],
                ]
            if n == len(captures) + 2:
                return [
                    record_nodes(
                        [eid],
                        relations=[
                            dict(
                                source=a,
                                relation="physical_link",
                                target=b,
                                properties=dict(source_port=local, target_port=remote),
                            )
                            for a, b, local, remote in pair
                        ],
                    )
                    for eid, pair in [("E1", links[:2]), ("E2", links[2:])]
                ]
            return [handoff(*domain)]
        if role == GDA:
            if n == 1:
                return [
                    (
                        "update_hypothesis",
                        {
                            "hypotheses": [
                                dict(
                                    mechanism="NAT interface role affects Internet access.",
                                    rationale="Check the gateway binding.",
                                    fault_targets=[GW],
                                )
                            ]
                        },
                    )
                ]
            if n == 2:
                return [
                    (
                        "request",
                        dict(receiver=HVA, hypothesis="H1", instruction="Check NAT and routes."),
                    ),
                    WAIT,
                ]
        if role == HVA and n == 1:
            return [
                query(layer="functional", device=GW),
                query(layer="functional", device=CORE, relation="vrrp_state"),
            ]
        if role == HVA and n == 2:
            return [
                query(layer="l3", dst_ip="114.114.114.114"),
                query(layer="l3", dst_ip="114.114.114.114", device="CHINAUNICOM_SW"),
                (
                    "query_topology",
                    dict(
                        layer="l3",
                        src_ip="100.100.100.253",
                        dst_ip="114.114.114.114",
                        purpose="Check the delegated gateway's egress.",
                    ),
                ),
            ]
        if role == HVA and n == 3:
            return [query(device="FW_01")]
        if role == HVA and n == 4:
            return [
                (
                    "request",
                    dict(
                        receiver=SCOPING,
                        instruction="Check the physical link between FW_01 and the gateway.",
                    ),
                ),
                WAIT,
            ]
        return [WAIT]

    await run_captures(
        SQLiteDomainStore(tmp_path / "case.db"),
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        question="Access from EMPLOYEE_WIFI_CLIENT02 to GoogleWebServer01(114.114.114.114) fails.",
        submitted=submitted,
    )
    routes = {}
    legends = {}
    for role in [GDA, HVA]:
        bodies = [
            w for w in submitted if json.loads(w["messages"][-1]["content"])["capability"] == role
        ]
        assert len(bodies) >= 2, turns
        system = bodies[0]["messages"][0]
        assert system["role"] == "system"
        legends[role] = system["content"].split("**逻辑拓扑图例**")[1].split("\n\n")[0]
        for term in (
            "O3 L73-75",
            "observation_id",
            "observation_refs",
            "read_observation",
            "未采集",
        ):
            assert term in legends[role]
        if role == HVA:
            assert legends[HVA] == legends[GDA]
        menu = {t["function"]["name"]: t["function"] for t in bodies[0]["tools"]}
        assert "trace_path" not in menu
        fields = menu["query_topology"]["parameters"]["properties"]
        assert (fields["vlan"]["minimum"], fields["vlan"]["maximum"]) == (1, 4094)
        assert fields["vrf"]["type"] == "string"
        assert "vrf" not in menu["query_topology"]["parameters"]["required"]
        assert set(fields) == {
            "vrf",
            "purpose",
            "layer",
            "device",
            "ip",
            "src_ip",
            "dst_ip",
            "vlan",
            "relation",
            "limit",
        }
        views = [json.loads(w["messages"][-1]["content"])["projection"] for w in bodies]
        first = {k: views[0][k] for k in ("topology", "logical_topology")}
        (tmp_path / f"{role}.json").write_text(json.dumps(first, indent=2, ensure_ascii=False))
        assert "physical_link" in json.dumps(first["topology"])
        logical = first["logical_topology"]
        forwarding = logical["l3"]["other_forwarding"]
        check_locators(logical)
        summary = views[0]["observation_summary"]
        sources = {
            row["observation_id"]: (dev, row["command"])
            for dev, observations in summary.items()
            for row in observations
        }
        for entry in logical["observation_index"]:
            assert sources[entry["id"]] == (entry["device"], entry["command"])
        assert "O3 L73-75" not in str(logical["guidance"])
        assert views[1]["logical_topology"] == logical
        assert "FW_01" not in json.dumps(logical)
        assert "nat_source" in json.dumps(logical["functional"])
        if role == GDA:
            [branch] = logical["l3"]["forward_paths"]
            routes[role] = next(
                line for line in branch["forwarding"].splitlines() if line.startswith(f"|{GW}|")
            )
            assert all(r["device"] != GW for r in forwarding)
            ledger = views[0]["diagnostic_ledger"]
            assert views[1]["diagnostic_ledger"] == ledger
            items = [f for row in ledger for f in row.get("features", []) if "question" in f]
            assert len({i["item_id"] for i in items}) == len(items)
            assert all(i["status"] == "PENDING" and "refs" not in i for i in items)
            assert any("to_internet" in i["context"] for i in items)
            assert any("GE1 inside" in i["context"] for i in items)
            assert any("no_match" in i["context"] for i in items)
            assert any(i["feature"] == "ARP" for i in items)
            check_locators(items)
            (tmp_path / "query_topology.json").write_text(
                json.dumps(menu["query_topology"], indent=2, ensure_ascii=False)
            )
            assert first["topology"]["scope"] == "handoff_domain"
            assert {
                node["id"] for c in first["topology"]["components"] for node in c["members"]
            } == set(domain)
            assert logical["devices"] == len(domain)
            [adjacency] = logical["l2"]["adjacencies"]
            assert adjacency["stp"] == "forwarding" and adjacency["tagged"]
            assert {v["vlan"] for v in adjacency["vlans"]} == {10, 100, 110}
            assert {114, 202} <= set(logical["l2"]["mentioned_only"])
            assert not {114, 202} & set(logical["l2"]["omitted_vlans"])
            refs = next(v for v in adjacency["vlans"] if v["vlan"] == 110)["observation_refs"]
            assert len(refs) == 5
            assert {"observation_id": "O6", "line_range": [15, 15]} in refs
            assert {
                "observation_id": "O2",
                "line_range": [[35, 35], [144, 144], [148, 148]],
            } in refs
            assert branch["status"] == "target"
            assert "no_match" in logical["l3"]["status_notes"]
            assert "unverified" in logical["l3"]["status_notes"]
            evidence = branch["hop_evidence"][0]["next_hop"]
            assert evidence["neighbor"] == "not_collected"
            assert evidence["vrrp"]["owner_mac_check"] == "unverified"
            [state] = evidence["vrrp"]["observed_states"]
            assert state == dict(
                vrid=5,
                state="Master",
                observation_refs=[dict(observation_id="O8", line_range=[73, 75])],
            )
            reverse = logical["l3"]["reverse_paths"][0]
            assert reverse["status"] == "no_match" and reverse["nat_simulated"] is False
            assert (
                reverse["lookup_destination"]
                == logical["candidate_flow"]["source"]
                == "10.1.110.245"
            )
            assert "不能据此判定" in reverse["limitation"]
            assert logical["candidate_flow"]["destination_device"] == "GOOGLEWEBSERVER01"
            assert logical["candidate_flow"]["source_device"] == "EMPLOYEE_WIFI_CLIENT02"
            assert (
                list(logical).index("candidate_flow")
                < list(logical).index("l3")
                < list(logical).index("l2")
            )
            fw = next(d for d in logical["functional"]["devices"] if d["device"] == "FW_02")
            assert [
                (z["interface"], z["zones"][0]["name"], z["path_use"]) for z in fw["path_zones"]
            ] == [("Eth-Trunk3", "trust", ["去程1入"]), ("Eth-Trunk5", "untrust", ["去程1出"])]
            assert "OSPF" not in logical["interface_comparison"].splitlines()[0]
            assert "无可展示数据：OSPF" in logical["interface_comparison"]
            assert not any(
                "relations" in d or "interface_declarations" in d
                for d in logical["functional"]["devices"]
            )
        else:
            routes[role] = next(r for r in forwarding if r["device"] == GW)
            assert "无需 GDA 追加委托" in bodies[0]["messages"][0]["content"]
            assert "委托 diagnosis.scoping" in bodies[0]["messages"][0]["content"]
            assert len(bodies) >= 5, turns
            report = json.loads(bodies[4]["messages"][-1]["content"])["events"]
            assert report[0]["message"]["primitive"] == "REPORT"
            assert report[0]["message"]["reason"] == "LLDP shows FW_01 on Gi2."
            before = [
                json.loads(m["content"]) for m in bodies[3]["messages"] if m["role"] == "tool"
            ][-1]
            assert before["components"][0]["root"] == "FW_01"
            assert not before["truncated"]
            assert before["components"][0]["members"][0]["neighbors"] == {}
            assert "FW_01" not in json.dumps(first["topology"])
            after = views[4]["topology"]
            gateway = after["components"][0]["members"][0]
            assert gateway["id"] == GW
            assert any(
                link["peer"] == "FW_01" and link["local_port"] == "Gi2"
                for link in gateway["neighbors"]["physical_link"]
            )
            (tmp_path / "hva-scoping.json").write_text(
                json.dumps(
                    dict(query=before, events=report, refreshed_topology=after),
                    indent=2,
                    ensure_ascii=False,
                )
            )

            assert logical["devices"] == 1 and CORE not in json.dumps(logical)
            replies = [
                json.loads(m["content"]) for m in bodies[1]["messages"] if m["role"] == "tool"
            ]
            check_locators(replies[0]["derived"])
            assert replies[0]["derived"]["devices"] == len(captures)
            assert all(r["source"][0] == GW for r in replies[0]["derived"]["rows"])
            assert any(
                r["source"][0] == CORE and r["relation"] == "vrrp_state"
                for r in replies[1]["derived"]["rows"]
            )
            assert views[2]["logical_topology"]["devices"] == 1
            assert [row["device"] for row in forwarding] == [GW]
            [hop] = routes[HVA]["next_hops"]
            # The same edge appears in the GDA path and HVA's scoped route lookup.
            assert routes[HVA]["observation"] == "O10"
            assert hop["relation"] == "candidate_next_hop"
            assert routes[GDA].split("|")[1:9] == [
                GW,
                "Port-channel2",
                hop["interface"],
                hop["via"],
                hop["peer"],
                hop["peer_interface"],
                hop["protocol"],
                hop["prefix"],
            ]
            assert routes[GDA].split("|")[9] == "O10 L15, O10 L53, O16 L40, O16 L41"
            assert hop["observation_refs"] == [
                dict(observation_id="O10", line_range=[[15, 15], [53, 53]]),
                dict(observation_id="O16", line_range=[40, 41]),
            ]
            assert (hop["peer"], hop["peer_interface"]) == ("CHINAUNICOM_SW", "Vlanif100")
            assert (hop["interface"], hop["via"]) == ("GE1", "100.100.100.254")
            results = [
                json.loads(m["content"]) for m in bodies[2]["messages"] if m["role"] == "tool"
            ]
            page = results[-3]["derived"]
            assert page["devices"] == len(captures)
            assert page["captures"] == sum(map(len, captures.values()))
            assert any(
                r["source"] == "CHINAUNICOM_SW" and r.get("target") == "GOOGLEWEBSERVER01"
                for r in results[-2]["derived"]["rows"]
            )
            [branch] = results[-1]["derived"]["rows"]
            assert branch["devices"] == [GW, "CHINAUNICOM_SW", "GOOGLEWEBSERVER01"]
            assert branch["status"] == "target"
            gateway_hop = branch["hops"][0]
            assert "source_neighbor" in gateway_hop
            assert all(gateway_hop[k] == v for k, v in hop.items())
            [row] = [r for r in page["rows"] if r["source"] == GW]
            assert row == dict(
                source=GW, target=hop["peer"], **{k: v for k, v in hop.items() if k != "peer"}
            )
            (tmp_path / "hva-query.json").write_text(
                json.dumps(results[-3:], indent=2, ensure_ascii=False)
            )


async def test_assignment_and_pressure(tmp_path, monkeypatch):
    captures = {
        d: {
            LLDP: f"GE1 120 GE2 {peer}\n",
            CONFIG: (
                f"interface {port}\n port default vlan 110\n"
                f" ip address 192.0.2.{i} 255.255.255.0\n#\n"
            ),
        }
        for i, (d, peer, port) in enumerate(
            [("LEFT", "RIGHT", "GE1"), ("RIGHT", "LEFT", "GE2"), ("OTHER", "LEFT", "GE1")], 1
        )
    }
    graph = record_nodes(
        ["task:question"],
        *(dict(id=d, type="device") for d in captures),
        basis="unresolved",
        note="Inspect devices",
    )
    steps = iter(
        [
            [read(LLDP, d) for d in captures],
            [graph],
            [handoff(*captures)],
            [
                (
                    "update_hypothesis",
                    {
                        "hypotheses": [
                            dict(
                                mechanism="VLAN mismatch prevents delivery.",
                                rationale="Check both ports.",
                                fault_targets=["LEFT"],
                            )
                        ]
                    },
                )
            ],
            [("request", dict(receiver=HVA, hypothesis="H1", targets=["RIGHT"])), WAIT],
        ]
    )
    readable = set(captures)
    captures["DENIED"] = {CONFIG: "interface GE9\n ip address 192.0.2.4 255.255.255.0\n#\n"}
    actions = iter(
        [
            [
                query(layer="l2", vlan=110),
                query(layer="functional", device="OTHER"),
                query(layer="functional", device="DENIED"),
            ],
            [
                (
                    "query_topology",
                    dict(
                        layer="l3", src_ip="192.0.2.3", dst_ip="192.0.2.1", purpose="Check source"
                    ),
                ),
                (
                    "query_topology",
                    dict(
                        layer="l3",
                        src_ip="192.0.2.4",
                        dst_ip="192.0.2.1",
                        purpose="Check visibility",
                    ),
                ),
            ],
        ]
    )

    def count(messages, tools):
        # Force the measured reduction path, including wire revalidation.
        return (
            8192
            if "|IPv4|" in messages[-1]["content"]
            and "logical_topology" in messages[-1]["content"]
            else 100
        )

    def respond(ctx):
        if ctx["capability"] == HVA:
            return next(actions, [WAIT])
        return next(steps, [WAIT])

    submitted = []
    _, wires, reads = await run_captures(
        SQLiteDomainStore(tmp_path / "scope.db"),
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        question="Access from LEFT to RIGHT fails.",
        readable=readable,
        submitted=submitted,
        provider_options={"provider_input_token_count": count},
    )
    hva = [w["projection"] for w in wires if w["capability"] == HVA]
    local = hva[0]["logical_topology"]
    assert local["details_omitted"]
    assert local["devices"] == 2 and "OTHER" not in json.dumps(local)
    [link] = local["l2"]["adjacencies"]
    assert [v["vlan"] for v in link["vlans"]] == [110]
    assert link["ports"] == [["LEFT", "GE1"], ["RIGHT", "GE2"]]
    assert local["interface_comparison"] == "OMITTED"
    assert not any(p.startswith("O") for p in hva[0]["material_refs"])
    replies = [
        json.loads(m["content"])
        for w in submitted
        if json.loads(w["messages"][-1]["content"])["capability"] == HVA
        for m in w["messages"]
        if m["role"] == "tool"
    ]
    assert replies[0]["derived"]["rows"][0]["relation"] == "vlan_overlap"
    assert replies[1]["derived"]["rows"][0]["source"][0] == "OTHER"
    assert replies[2]["derived"]["rows"] == []
    assert all(device != "DENIED" for device, _ in reads)
    traces = [row for r in replies for row in r["derived"]["rows"] if "devices" in row]
    assert traces[-2]["devices"] == ["OTHER"]
    assert traces[-1]["status"] == "unknown_source"


async def test_passive_refresh_and_query_hints(tmp_path, monkeypatch):
    captures = {
        "EXAMPLE": {LLDP: "GE1 120 GE2 Other\n", CONFIG: "interface GE1\n ip nat inside\n#\n"}
    }
    steps = iter(
        [
            [
                read(LLDP),
                record_nodes(
                    ["task:question"],
                    dict(id="EXAMPLE", type="device"),
                    basis="unresolved",
                    note="Inspect gateway",
                ),
            ],
            [handoff("EXAMPLE")],
            [read(CONFIG)],
            [query(layer="l2", vlan=212)],
            [
                (
                    "query_topology",
                    dict(layer="l3", src_ip="192.0.2.1", dst_ip="192.0.2.2", purpose="Check route"),
                )
            ],
        ]
    )
    before = []

    def respond(ctx):
        if step := next(steps, None):
            return step
        if not before:
            [group] = ctx["projection"]["diagnostic_ledger"]
            before.extend(r for r in group["features"] if "question" in r)
            assert len(before) == 2
            assert all("unknown_source" in r["context"] for r in before)
            return [
                update(
                    dict(
                        item_id=before[0]["item_id"],
                        status="UNRESOLVED",
                        note="No address inventory available.",
                    )
                )
            ]
        return [WAIT]

    _, wires, reads = await run_captures(
        SQLiteDomainStore(tmp_path / "refresh.db"),
        monkeypatch,
        respond,
        captures,
        root=SCOPING,
        topology_mode="passive",
    )
    gda = [w["projection"]["logical_topology"] for w in wires if w["capability"] == GDA]
    assert gda[0]["missing_configs"] == ["EXAMPLE"]
    assert "|GE1|inside|" in gda[1]["functional"]["devices"][0]["dependencies"]["nat"]["interfaces"]
    assert 212 in gda[2]["l2"]["unresolved"][0]["vlans"]
    assert gda[3]["candidate_flow"]["basis"] == "query_topology"
    assert reads == [("EXAMPLE", LLDP), ("EXAMPLE", CONFIG)]
    [group] = wires[-1]["projection"]["diagnostic_ledger"]
    after = [r for r in group["features"] if "question" in r]
    assert after == [
        dict(before[0], status="UNRESOLVED", note="No address inventory available."),
        before[1],
    ]


async def test_independent_ledger_questions(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "questions.db")
    steps = iter(
        [
            [
                read(CONFIG),
                record_nodes(
                    ["task:question"],
                    dict(id="EXAMPLE", type="device"),
                    basis="unresolved",
                    note="Check the gateway",
                ),
            ],
            [query()],
            [handoff("EXAMPLE")],
        ]
    )
    definition = dict(
        device="EXAMPLE",
        feature="OSPF",
        scope={"area": 0},
        context="OSPF configured",
        status="PENDING",
    )
    snapshots = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return next(steps)
        [group] = ctx["projection"]["diagnostic_ledger"]
        rows = {r.get("question"): r for r in group["features"] if r["feature"] == "OSPF"}
        snapshots.append(rows)
        if len(snapshots) == 1:
            assert set(rows) == {None}
            return [
                update(
                    *(dict(definition, question=q) for q in ("Peer state?", "Route advertised?"))
                )
            ]
        left, right = (rows[q]["item_id"] for q in ("Peer state?", "Route advertised?"))
        if len(snapshots) == 2:
            return [update(dict(item_id=left, status="INVESTIGATING", note="Check neighbors"))]
        if len(snapshots) == 3:
            edit = dict(item_id=right, status="INVESTIGATING")
            return [
                update(
                    edit, dict(edit, item_id=left, context="overwrite"), dict(edit, item_id="L000")
                ),
                update(edit, edit),
                update(dict(edit, status="INVESTIGATED", note="No evidence")),
                update(dict(definition, question="Peer state?")),
            ]
        return [WAIT]

    await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {CONFIG: "ospf 1\n"}},
        root=SCOPING,
        topology_mode="passive",
    )
    created, changed, *failures = [event["feedback"] for event in actions(store)]
    final = snapshots[-1]
    assert len({r["item_id"] for r in final.values()}) == 3
    assert [r["item_id"] for r in created["created"]] == [
        final[q]["item_id"] for q in ("Peer state?", "Route advertised?")
    ]
    assert changed["status"] == "UPDATED"
    assert [r["status"] for r in failures] == ["FAILED"] * 4
    assert {e["path"] for e in failures[0]["errors"]} == {
        "updates[1].context",
        "updates[2].item_id",
    }
    assert final == snapshots[2]
    assert final["Peer state?"]["context"] == definition["context"]
    assert final["Peer state?"]["status"] == "INVESTIGATING"
    assert final["Route advertised?"]["status"] == final[None]["status"] == "PENDING"
    with store.transaction() as tx:
        actor, _ = tx.execution(CASE)
        rejection = readiness(
            tx,
            CASE,
            actor,
            tx.instances(CASE),
            tx.diagnosis_events(CASE),
            True,
            complete_coverage=complete_coverage,
        )
        assert rejection["reason_code"] == "COVERAGE_INCOMPLETE"
        assert {r["item_id"] for r in rejection["pending"] if r["feature"] == "OSPF"} == {
            row["item_id"] for row in final.values()
        }
