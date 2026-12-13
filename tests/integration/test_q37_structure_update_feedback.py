"""Re-submit Q37's four historical calls in a fresh Case with new delivery IDs."""

import json
from copy import deepcopy
from hashlib import sha256

import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback
from native_tool_fixture import scoping_handoff
from test_structural_assertions_k4 import (
    QUOTAS,
    ROOT,
    ReplayOnly,
    ScriptedProvider,
    collect_windows,
    observe,
    receipt,
    synthetic_body,
)

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.ctbench.session import CTBenchEnvironment

CSR, SWITCH = "BJHQ_CSR1000V_GW_01", "CHINAUNICOM_SW"
CAPTURES = {
    41: (CSR, "show ip route", "6938e6a436582d84956d80f67144390153451b0234f0ca67219aa7aaac972542"),
    57: (
        CSR,
        "show ip interface brief",
        "c039c450776ff63d6bced0aa327a612bc10dad576b8d5ea3e5c48197fcb5aa88",
    ),
    72: (
        SWITCH,
        "display ip routing-table",
        "60578ef57232ddc454b8cb40e459c3a6b1cf51ed3d5fbc74a05215f26b6010e6",
    ),
    85: (
        SWITCH,
        "display ip interface brief",
        "7c2c048acd38470efa2f7987452e86de9a5f17cad2bd4373433c7dd243d7415b",
    ),
    99: (
        SWITCH,
        "display current-configuration",
        "1bce2d0d16a1e74b4c906b3e5b7f9c4e5e452a3fec017ae32b70db0685a46c59",
    ),
}


@pytest.mark.parametrize(
    "repair", [False, True], ids=["original-seven-items", "corrected-independent-item"]
)
async def test_q37_historical_structure_attempts_get_actionable_feedback(
    tmp_path, monkeypatch, repair
):
    archive = ROOT / ".anthill/ctbench/20261212-211739-Q37"
    if not (archive / "sdk" / "0014-response.json").is_file():
        pytest.skip("Private Q37 trace not available")
    historical = {}
    for turn in range(14, 18):
        raw = json.loads((archive / "sdk" / f"{turn:04}-response.json").read_bytes())
        body = raw["body"]
        if isinstance(body, str):
            body = json.loads(body)
        [call] = body["choices"][0]["message"]["tool_calls"]
        assert call["function"]["name"] == "structure_update"
        historical[turn] = json.loads(call["function"]["arguments"])

    envelopes = {}
    for device, command, digest in CAPTURES.values():
        [path] = (archive / "state.sqlite3.raw_outputs").glob(f"*/sha256/{digest[:2]}/{digest}")
        capture = path.read_bytes()
        assert sha256(capture).hexdigest() == digest
        envelopes[device, command] = synthetic_body(device, command, capture.decode())
    replay = ReplayOnly(question=1, devices=(CSR, SWITCH), envelopes=envelopes)
    catalogs = {host: tuple(cmd for dev, cmd in envelopes if dev == host) for host in (CSR, SWITCH)}
    env = CTBenchEnvironment(replay, 1, catalogs)
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    received = {}
    corrected = []

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            return [observe(*key) for key in list(envelopes)[:4]]
        if turn == 2:
            return [observe(*list(envelopes)[4])]
        if repair and turn == 7:
            prior = sdk_feedback(wire["messages"])["k4-scoping-6-0"]
            assert prior["status"] == "PARTIAL"
            malformed, accepted, stale = prior["results"]
            assert malformed["outcome"] == "AMBIGUOUS_SUBJECT"
            assert (
                accepted["outcome"] == "WRITTEN"
                and accepted["assurance"] == "GROUNDED_INTERPRETATION"
            )
            assert stale["outcome"] == "AMBIGUOUS_SUBJECT"
            assert "stale version" in stale["detail"]
            assert "structure_update" in {tool["function"]["name"] for tool in wire["tools"]}
            return [("structure_update", {"assertions": corrected})]
        if repair and turn == 8:
            prior = sdk_feedback(wire["messages"])["k4-scoping-7-0"]
            assert prior["results"][0]["outcome"] == "ALREADY_EXISTS"
            return [
                (
                    "handoff",
                    scoping_handoff(
                        (
                            "The remote next-hop identity remains unconfirmed.",
                            "The local RIB is not a forwarding trace.",
                        )
                    ),
                )
            ]
        if turn >= 4:
            prior = sdk_feedback(wire["messages"])[f"k4-scoping-{turn - 1}-0"]
            assert prior["status"] == "REJECTED"
            rows = prior["results"]
            if turn in (4, 5):
                # The two-word endpoint in #15 now resolves to the visible interface,
                # exposing the original item’s separately invalid Observation reference.
                assert rows[0]["field_path"] == "basis_refs[0]"
                assert rows[0]["code"] == "STRUCTURAL_SOURCE_UNAVAILABLE"
                assert "observation lookup reference" in rows[0]["detail"]
            else:
                assert rows[0]["code"] == "STRUCTURAL_RELATION_LINK_REQUIRED"
                assert "does not identify the target" in rows[0]["detail"]
                assert "not remote ownership" in rows[0]["detail"]
            if turn < 7:
                assert rows[1]["field_path"] == "target"
                assert "prefix alone" in rows[1]["detail"]
        if repair and turn == 6:
            current = json.loads(wire["messages"][-1]["content"])["context_pack"]["topology"]
            match = next(
                row
                for row in current["nodes"]
                if row["object"]["identity"] == {"device": SWITCH, "name": "Vlanif100"}
            )
            safe = {
                "subject": CSR,
                "target": f"{SWITCH} Vlanif100",
                "relation": "reported_next_hop_address_matches",
                "basis_refs": [receipt(received, *CAPTURES[i][:2]) for i in (41, 85)],
                "reason": (
                    "The local routing report names 100.100.100.254 as a default next hop. "
                    "The other device reports that address on Vlanif100. This is not a binding."
                ),
            }
            corrected.append(safe)
            return [
                (
                    "structure_update",
                    {
                        "assertions": [
                            {**safe, "target": "10.1.110.0/24"},
                            {**safe, "target": match["version_ref"]},
                            {**safe, "target": match["id"] + "@" + "0" * 64},
                        ]
                    },
                )
            ]
        if turn == 7:
            assert {"handoff", "observe", "structure_update"} <= {tool["function"]["name"] for tool in wire["tools"]}
            return [
                (
                    "handoff",
                    scoping_handoff(
                        (
                            "The remote next-hop identity remains unconfirmed.",
                            "The local RIB is not a forwarding trace.",
                        )
                    ),
                )
            ]
        payload = deepcopy(historical[turn + 11])
        # Only substitute freshly delivered aliases for the exact old source kind.
        mapping = {f"E{i}": received[(*CAPTURES[i][:2], 0)]["ref"] for i in (41, 57, 72, 99)}
        mapping.update(
            {
                f"E{j}": receipt(received, *CAPTURES[i][:2])
                for j, i in ((55, 41), (63, 57), (78, 72), (101, 99))
            }
        )
        for item in payload["assertions"]:
            item["basis_refs"] = [mapping[ref] for ref in item["basis_refs"]]
        return [("structure_update", payload)]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path,
        monkeypatch,
        provider,
        devices=(CSR, SWITCH),
        operations={READ_CLI},
        scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=10, max_reads=10, case_reserve=()),
        quotas=QUOTAS,
        question="Inspect reported route and interface structure on the two named devices.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == (8 if repair else 7)
    assert replay.calls == list(envelopes)
    writes = runtime.events(result, "scoping_structural_assertion_committed")
    assert len(writes) == int(repair)
    if repair:
        assert any(
            row.get("round") == 6
            and "COMMITTED_TOPOLOGY" in row.get("progress_basis", ())
            and row.get("no_progress") == 0
            for row in runtime.events(result, "scoping_turn")
        )
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert any(edge.relation_type == "ROUTE_NEXT_HOP" for edge in graph.edges.values())
        assert not any(
            edge.relation_label == "open:default_route_next_hop" for edge in graph.edges.values()
        )
        assert not any(edge.relation_type == "REFERENCE_BINDING" for edge in graph.edges.values())
        assert sum(
            edge.relation_label == "open:reported_next_hop_address_matches"
            for edge in graph.edges.values()
        ) == int(repair)


async def test_q37_mixed_assertions_preserve_only_independent_facts(tmp_path, monkeypatch):
    archive = ROOT / ".anthill/ctbench/20261212-223048-Q37"
    if not (archive / "sdk" / "0012-response.json").is_file():
        pytest.skip("Private Q37 trace not available")
    core, fw = "CORE_SW_01", "FW_02"
    brief, vrrp, rib = (
        "display ip interface brief",
        "display vrrp verbose",
        "display ip routing-table",
    )
    captures = {
        (core, brief): "4d201ff0a6d872c78cbef84ab14a90d4ecf79bdafb3ede2609c222d69b935426",
        (core, vrrp): "03b407c4e9961bb98b0305a42d23775ffebc292f3c91879e074168a4e33bd136",
        (core, rib): "687a828f574987f9946e551da06a92612c245848a6ccbafa27e9e76ea986cde0",
        (fw, brief): "acfaf5a0758f2563a6271acd6c5a9b6cac51fa0fc2a8e722d95c6fae11e7f764",
        (fw, rib): "b8f2027df98e12b87357ad43198d3fc49939913c92132dc09f66e7b96b5c8f75",
    }
    envelopes = {}
    for (device, command), digest in captures.items():
        [path] = (archive / "state.sqlite3.raw_outputs").glob(f"*/sha256/{digest[:2]}/{digest}")
        capture = path.read_bytes()
        assert sha256(capture).hexdigest() == digest
        envelopes[device, command] = synthetic_body(device, command, capture.decode())

    def historical(n, i):
        body = json.loads((archive / "sdk" / f"{n:04}-response.json").read_bytes())["body"]
        if isinstance(body, str):
            body = json.loads(body)
        update = body["choices"][0]["message"]["tool_calls"][0]["function"]
        assert update["name"] == "structure_update"
        return json.loads(update["arguments"])["assertions"][i]

    replay = ReplayOnly(question=1, devices=(core, fw), envelopes=envelopes)
    env = CTBenchEnvironment(replay, 1, {core: (brief, vrrp, rib), fw: (brief, rib)})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    received = {}

    def reply(role, turn, wire):
        assert role == "scoping"
        collect_windows(wire, received)
        if turn == 1:
            return [observe(core, brief), observe(core, vrrp), observe(core, rib)]
        if turn == 2:
            return [observe(fw, brief), observe(fw, rib)]
        if turn == 3:
            evidence = {key: receipt(received, *key) for key in captures}
            both = {**historical(12, 1), "basis_refs": [evidence[core, rib], evidence[fw, brief]]}
            return [
                (
                    "structure_update",
                    {
                        "assertions": [
                            {
                                **historical(9, 0),
                                "basis_refs": [evidence[core, brief], evidence[core, vrrp]],
                            },
                            {**both, "basis_refs": [evidence[core, rib]]},
                            both,
                            {**historical(12, 2), "basis_refs": [evidence[fw, rib]]},
                        ]
                    },
                )
            ]
        if turn == 4:
            feedback = sdk_feedback(wire["messages"])["k4-scoping-3-0"]
            assert feedback["status"] == "PARTIAL"
            props, local, endpoints, unowned = feedback["results"]

            def parts(result):
                assert result["outcome"] == "PARTIAL", result
                return {part["fact"]: part["outcome"] for part in result["parts"]}

            assert parts(props) == {
                "INTERFACE_ADDRESS": "ALREADY_EXISTS",
                "VRRP_INSTANCE": "ALREADY_EXISTS",
            }
            assert parts(local) == {"LOCAL_RIB": "ALREADY_EXISTS", "REMOTE_ADDRESS": "REJECTED"}
            assert parts(endpoints) == {
                "LOCAL_RIB": "ALREADY_EXISTS",
                "REMOTE_ADDRESS": "ALREADY_EXISTS",
            }
            assert parts(unowned) == {"LOCAL_RIB": "ALREADY_EXISTS"}
            assert all("changes" not in item for item in feedback["results"])
            assert endpoints["code"] == "STRUCTURAL_RELATION_ENDPOINTS"
            lookup = received[(core, rib, 0)]["ref"]
            invalid = {**historical(12, 1), "basis_refs": [lookup, receipt(received, fw, brief)]}
            return [("structure_update", {"assertions": [invalid]})]
        mixed = historical(9, 0)
        mixed["attributes"]["vrrp_virtual_mac"] = "0000-5e00-0105"
        mixed["basis_refs"] = [receipt(received, core, brief), receipt(received, core, vrrp)]
        if turn == 5:
            [unsafe] = sdk_feedback(wire["messages"])["k4-scoping-4-0"]["results"]
            assert unsafe["outcome"] == "SOURCE_NOT_AUTHORIZED" and "parts" not in unsafe
            assert received[(core, rib, 0)]["evidence_ref"] in unsafe["detail"]
            return [("structure_update", {"assertions": [mixed]})]
        assert turn in {6, 7}
        [result] = sdk_feedback(wire["messages"])[f"k4-scoping-{turn - 1}-0"]["results"]
        assert result["outcome"] == "PARTIAL"
        assert {part["fact"]: part["outcome"] for part in result["parts"]} == {
            "INTERFACE_ADDRESS": "ALREADY_EXISTS",
            "VRRP_INSTANCE": "WRITTEN" if turn == 6 else "ALREADY_EXISTS",
        }
        if turn == 6:
            assert "ATTRIBUTES" in result["changes"]
            return [("structure_update", {"assertions": [mixed]})]
        assert "changes" not in result
        return [
            (
                "handoff",
                scoping_handoff(
                    (
                        "Address match is not a confirmed next-hop binding.",
                        "The locally reported next hop remains unresolved.",
                    )
                ),
            )
        ]

    provider = ScriptedProvider(reply)
    result, store = await runtime.run_case(
        tmp_path,
        monkeypatch,
        provider,
        devices=(core, fw),
        operations={READ_CLI},
        scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=8, max_reads=8, case_reserve=()),
        quotas=QUOTAS,
        question="Inspect route and interface structure on the two named devices.",
    )
    provider.require_transport_evidence(result)
    assert provider.turns["scoping"] == 7
    [event] = runtime.events(result, "scoping_structural_assertion_committed")
    assert event["component"] == "VRRP_INSTANCE" and event["tool_call_id"] == "k4-scoping-5-0"
    progress = {
        row["round"]: row for row in runtime.events(result, "scoping_turn") if "no_progress" in row
    }
    assert "COMMITTED_TOPOLOGY" in progress[5]["progress_basis"]
    assert "COMMITTED_TOPOLOGY" not in progress[6]["progress_basis"]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not any(row.relation_type == "REFERENCE_BINDING" for row in graph.edges.values())
        [instance] = [
            node
            for node in graph.nodes.values()
            if node.object.object_type == "VRRP_INSTANCE"
            and node.object.identity.get("interface") == "Vlanif110"
        ]
        assert instance.attributes["virtual_mac"] == "00:00:5e:00:01:05"
