"""The production Scoping tool can complete one topology with variable parser coverage."""

import json
from collections import Counter

import pytest
import test_runtime_p01 as runtime_fixture
from gda_fixtures import sdk_feedback, verifier_evidence_feedback
from test_runtime_p01 import completion, events, run_case, tools_reply
from test_p3_s5_verification import claim

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration import read_coordinator
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.capabilities import CapabilityRegistry

CLIENT, PEER = "CLIENT_A", "CLIENT_B"
NEIGHBOR = "ip link show"
ADDRESS = "192.0.2.10"
ADDR = f"2: eth0: <UP>\n    inet {ADDRESS}/24 scope global eth0\n"
UNKNOWN = (
    "Local Interface: eth0\nRemote Device: Unresolved-Appliance\nRemote Interface: xe7\n"
    "Local eth0 reports reported port xe7 for Unresolved-Appliance in the local table.\n"
)
ROUTES = f"default via {ADDRESS} dev eth0\n"
REPLIES = {
    (CLIENT, "ip addr"): ADDR, (PEER, "ip addr"): ADDR,
    (CLIENT, NEIGHBOR): UNKNOWN, (CLIENT, "ip route"): ROUTES,
    (CLIENT, "ip addr show"): ADDR, (PEER, "ip addr show"): ADDR,
    (CLIENT, "ip route show"): ROUTES,
}


def _observe(device, command):
    return "observe", {"device": device, "command": command, "purpose": "Establish local structure."}


def _feedback(messages):
    results = sdk_feedback(messages)
    [result] = results.values()
    return result.get("evidence_access_feedback", result.get("feedback", result))


@pytest.mark.parametrize("assistance", ["full", "partial", "none", "agent-first"])
async def test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance(
    assistance, tmp_path, monkeypatch,
):
    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 2, "devices": [CLIENT, PEER], "device_count": 2}
            else:
                key = payload["device_name"], payload["command"]
                body = {"status": "success", "device_name": key[0], "command_executed": key[1],
                        "result": REPLIES[key]}
            return HTTPReply(200, json.dumps(body).encode())

    catalog = {
        CLIENT: ("ip addr", "ip route", "ip addr show", "ip route show", NEIGHBOR),
        PEER: ("ip addr", "ip addr show"),
    }
    client = Replay()
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: CTBenchEnvironment(client, 2, catalog))
    real_extract = read_coordinator.extract_cli_topology

    def optionally_extract(observation, archive):
        command = observation.request.args["command"]
        if (assistance == "none" and command in {"ip addr", "ip route"}) or (
            assistance == "partial" and observation.device == CLIENT and command == "ip addr"
        ):
            return ()
        return real_extract(observation, archive)

    monkeypatch.setattr(read_coordinator, "extract_cli_topology", optionally_extract)
    roles = Counter()
    errors = []
    seen = {}
    deferred_parser = assistance != "full"

    def scoping(turn, payload, messages, tools):
        assert "structure_update" in tools and "claim" not in tools and "hypothesize" not in tools
        if turn == 1:
            reads = [_observe(CLIENT, NEIGHBOR)]
            if assistance in {"full", "partial"}:
                reads += [
                    _observe(CLIENT, "ip addr"), _observe(PEER, "ip addr"),
                    _observe(CLIENT, "ip route"),
                ]
            elif assistance == "none":
                # This initial capture really arrives, but the test injects no Parser help.
                reads.append(_observe(CLIENT, "ip addr"))
            return tools_reply(*reads[0], *reads[1:])
        if turn == 2:
            pack = payload["context_pack"]
            captures = {(item["device"], item["command"]): item for item in material_ranges(payload)}
            unexpected = captures[CLIENT, NEIGHBOR]
            assert unexpected["text"] == UNKNOWN
            [meta] = [item for item in pack["materials"] if item["command"] == NEIGHBOR]
            assert meta["coverage"] == "FULL" and meta["ranges"][0]["text"] == UNKNOWN
            known = {row["object"]["identity"].get("device"): row
                     for row in pack["topology"].get("nodes", ())
                     if row["object"]["identity"].get("name") == "eth0"}
            if assistance in {"none", "agent-first"}:
                assert not known
            elif assistance == "partial":
                assert "ip_addresses" not in known[CLIENT].get("attributes", {})
            seen["initial_interface"] = (known.get(CLIENT) or {}).get("id")
            seen["scoping_receipt"] = unexpected["source_ref"].removeprefix("receipt:")
            return tools_reply("structure_update", {"assertions": [{
                "kind": "relation",
                "subject": {"device": CLIENT, "type": "interface", "name": "eth0"},
                "relation": "reported_remote_port",
                "target": {
                    "device": CLIENT, "type": "reported_port", "name": "xe7",
                    "context": {"remote_label": "Unresolved-Appliance"},
                },
                "reason": "The local interface reports that remote label without identifying its owner.",
                "basis_refs": [unexpected["source_ref"]],
            }]})
        if turn == 3:
            update = _feedback(messages)
            assert update["status"] == "COMPLETED", update
            [item] = update["results"]
            assert item["outcome"] == "WRITTEN" and item["assurance"] == "GROUNDED_INTERPRETATION"
            # Linux route/address captures are outside the new scoped assertion
            # rule. Let a subsequent real Parser read supply those canonical
            # fields rather than passing arbitrary facts as verified canon.
            if assistance == "partial":
                return tools_reply(*_observe(CLIENT, "ip addr show"))
            if deferred_parser:
                return tools_reply(
                    *_observe(CLIENT, "ip addr show"), _observe(PEER, "ip addr show"),
                    _observe(CLIENT, "ip route show"),
                )
            return tools_reply("explore", {"mode": "GET_NEIGHBORS", "device": CLIENT})
        if turn == 4 and deferred_parser:
            return tools_reply("explore", {"mode": "GET_NEIGHBORS", "device": CLIENT})
        [edge] = _feedback(messages)["edges"]
        [local] = [row for row in payload["context_pack"]["topology"]["nodes"]
                   if row["object"] == edge["source_object"]]
        seen.update(edge=edge["id"], local=local["id"])
        assert edge["relation_type"] == "OPEN"
        assert edge["open_semantics"] == {
            "label": "reported_remote_port", "scope": {"remote_label": "Unresolved-Appliance"},
        }
        assert edge["relationship_guarantee"] == "OPEN_ASSOCIATION"
        assert edge["target_object"]["object_type"] == "OPEN"
        return tools_reply("handoff", {
            "handoff_readiness": "PARTIAL",
            "network_context": [{
                "statement": "The local interface reports an unresolved peer.",
                "epistemic_status": "OBSERVED", "source_refs": [edge["version_ref"]],
            }],
            "unresolved_premises": [{
                "premise": "The adjacency beyond the reported remote label is unknown.",
                "impact_on_diagnosis": "Local port labels do not prove upstream identity.",
            }],
        })

    def gda(turn, payload, messages):
        if turn == 1:
            pack = payload["context_pack"]
            assert seen["edge"] in pack["scoping_result"]["topology_refs"]
            [edge] = [row for row in pack["topology"]["edges"] if row["id"] == seen["edge"]]
            seen["gda_edge"] = edge["version_ref"]
            return tools_reply("explore", {"mode": "FIND_ADDRESS", "address": ADDRESS})
        if turn == 2:
            rows = payload["context_pack"]["evidence_access_feedback"]["nodes"]
            assert {row["object"]["identity"]["device"] for row in rows} == {CLIENT, PEER}
            assert all(row["attribute_sources"]["ip_addresses"] for row in rows)
            return tools_reply("explore", {"mode": "FIND_PATH", "path_query": {
                "kind": "STRUCTURAL", "start": {"object_type": "DEVICE", "identity": {"device": CLIENT}},
                "target": {"object_type": "DEVICE", "identity": {"device": PEER}},
            }})
        if turn == 3:
            path = payload["context_pack"]["evidence_access_feedback"]["path_result"]
            assert path["completeness"] == "UNKNOWN"
            assert not path.get("paths", ())
            assert any(gap["reason"] == "RELATION_GAP" for gap in path["gaps"])
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "A missing upstream adjacency may explain the symptom.",
                "rationale": "The reported remote label does not resolve the path.", "fault_targets": [CLIENT],
                "grounds": [seen["gda_edge"]],
            }]})
        if turn == 4:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify", {
                "question": "Does visible structure establish the peer path?",
                "rationale": "Test the principal unresolved dependency.", "coverage": "full_mechanism",
                "purpose": "challenge", "target_hypotheses": [hypothesis["version_ref"]], "focus_devices": [CLIENT],
            })
        assert seen["hva_challenged"]
        return tools_reply("respond", {"decision": "abstain", "summary": "The remote identity remains unresolved."})

    def hva(turn, payload, messages):
        if turn == 1:
            return tools_reply("explore", {"mode": "FIND_ADDRESS", "address": ADDRESS, "device": PEER})
        if turn == 2:
            rejected = verifier_evidence_feedback(payload, messages)
            # PEER is within the true delegated ACL, even if CLIENT is the focus.
            assert rejected["status"] == "OK", rejected
            assert [node["object"]["identity"]["device"] for node in rejected["nodes"]] == [PEER]
            return tools_reply("explore", {"mode": "GET_NEIGHBORS", "device": CLIENT})
        if turn == 3:
            [edge] = verifier_evidence_feedback(payload, messages)["edges"]
            assert edge["id"] == seen["edge"]
            assert all(item["source_ref"].removeprefix("receipt:") != seen["scoping_receipt"]
                       for item in material_ranges(payload))
            return tools_reply("explore", {
                "mode": "GET_RELATIONS", "device": CLIENT, "relation_type": "ROUTE_NEXT_HOP",
            })
        if turn == 4:
            [route] = verifier_evidence_feedback(payload, messages)["edges"]
            assert route["basis"] == "REPORTED" and route["resolution"] == "UNRESOLVED"
            assert route["next_hop"] == ADDRESS
            assert route["source"] == CLIENT
            return tools_reply("claim", {"claims": [claim(
                "Scoping's local remote-port text establishes the upstream interface.",
                basis=[f"receipt:{seen['scoping_receipt']}"], verdict="SUPPORTED",
                rationale="Attempt to cite the Scoping actor's receipt as the Verifier.",
            )]})
        assert turn == 5
        issues = payload["progress"]["reference_issues"]
        assert any(issue["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
                   and f"receipt:{seen['scoping_receipt']}" in issue["invalid_refs"] for issue in issues)
        assert not any(row.get("kind") == "claim" for row in payload["context"]["cognition_graph"]["nodes"])
        seen["hva_challenged"] = True
        return tools_reply("report", {"status": "UNDETERMINED", "rationale": "The path has an unresolved endpoint.",
                                      "unresolved": ["Independent remote identity is missing."]})

    def provider(request):
        try:
            wire = json.loads(request.content)
            messages = wire["messages"]
            if "tools" not in wire:
                return completion(content={"goal": {"symptoms": [{
                    "symptom_id": "s1", "description": "CLIENT_A cannot reach its upstream service.",
                    "object_hints": [CLIENT],
                }]}, "seed_hints": [CLIENT]})
            role = messages[0]["content"].splitlines()[0]
            roles[role] += 1
            (tmp_path / f"sdk-{sum(roles.values()):02d}.json").write_text(json.dumps(wire))
            payload = json.loads(messages[-1]["content"])
            if role == "# Scoping Agent":
                return scoping(roles[role], payload, messages, {row["function"]["name"] for row in wire["tools"]})
            if role == "# Hypothesis Verification Agent":
                return hva(roles[role], payload, messages)
            assert role == "# General Diagnosis Agent"
            return gda(roles[role], payload, messages)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=(CLIENT, PEER), operations={READ_CLI},
        question="CLIENT_A cannot reach its upstream service.",
        quotas={BudgetResource.LLM_CALL: 24, BudgetResource.EVIDENCE_ACCESS: 20,
                BudgetResource.ARCHIVE_SCAN_BYTES: 1_048_576},
        scoping_limits=ScopingLimits(max_reads=6, max_calls=12, case_reserve=()),
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    assert not events(result, "diagnosis_failed")
    assert len(events(result, "verification_report")) == 1
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
        local = topology.nodes[seen["local"]]
        assert local.object.identity == {"device": CLIENT, "name": "eth0"}
        assert local.attributes["ip_addresses"][0]["address"] == f"{ADDRESS}/24"
        assert any(row.value.next_hop == ADDRESS for row in topology.route_observations(local.id))
        expected = {"OBSERVATION_DERIVED"}
        if assistance in {"none", "agent-first"}:
            expected.add("AGENT_PROPOSED")
        assert {source.origin for source in (
            *local.sources, *(item for entries in local.attribute_sources.values() for item in entries),
        )} == expected
        if seen["initial_interface"]:
            assert local.id == seen["initial_interface"]
        assert len(topology.nodes) == 5
        assert {edge.relation_type for edge in topology.edges.values()} == {"OPEN", "ROUTE_NEXT_HOP"}
        edge = topology.edges[seen["edge"]]
        assert edge.source == local.id and edge.relation_type == "OPEN"
        assert edge.open_semantics.label == "reported_remote_port"
        assert edge.sources[0].origin == "AGENT_PROPOSED"
        assert edge.sources[0].refs == (f"receipt:{seen['scoping_receipt']}",)
        remote = topology.nodes[edge.target].object
        assert remote.identity == {"device": CLIENT, "local_id": "xe7"}
        assert remote.scope == {"remote_label": "Unresolved-Appliance"}
        first = tx.observations(result.case_id)[0]
    restored = await VerificationCaseApplication(
        environment=CTBenchEnvironment(client, 2, catalog),
        domain_store=SQLiteDomainStore(store.path, read_only=True),
        allow_model_raw_output=True, capabilities=CapabilityRegistry(()),
    ).recover_diagnosis(result.case_id, current_epochs=ContextEpochs(**{
        key: first.payload[key] for key in ContextEpochs.model_fields
    }))
    graph = restored["current_epistemic"]["cognition_graph"]
    [relation] = graph["relations"]
    assert relation["source"]["ref"] == seen["edge"]
    assert relation["relation"] == "GROUNDS"


def test_address_context_and_ambiguous_attribute_preserve_independent_sources():
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.relations import RelationOrigin, TopologySource
    from anthill.network.context import TopologyPool
    from anthill.network.topology_query import TopologySelection, object_within_devices

    topology = TopologyPool(case_id="case:ambiguity")
    parser = TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=("obs:parser",))
    agent = TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=("receipt:scoping",))
    client = ObjectRef(object_type="INTERFACE", identity={"device": CLIENT, "name": "eth0"})
    peer = ObjectRef(object_type="INTERFACE", identity={"device": PEER, "name": "eth0"})
    graph = topology.ingest((), attributes=[
        (client, {"ip_addresses": [
            {"address": ADDRESS, "routing_context": "blue"},
            {"address": "::ffff:" + ADDRESS, "routing_context": "blue"},
        ]}, parser),
        (peer, {"ip_addresses": [{"address": ADDRESS, "routing_context": "red"}]}, parser),
        (peer, {"link_description": "first"}, parser),
        (peer, {"link_description": "conflicting"}, agent),
    ], locate=lambda _: None)
    assert len(graph.nodes) == 2
    disputed = graph.nodes[graph.node_id(peer)]
    assert "link_description" not in disputed.attributes
    assert set(source.origin for source in disputed.attribute_sources["link_description"]) == {
        "OBSERVATION_DERIVED", "AGENT_PROPOSED",
    }
    projection = TopologySelection((), tuple(graph.nodes.values()))
    assert len(projection.find_interface_address(ADDRESS, None, None)) == 2
    [v6] = projection.find_interface_address("::ffff:" + ADDRESS, None, "blue")
    assert v6["id"] == graph.node_id(client)
    assert v6["attributes"]["ip_addresses"] == [
        {"address": "::ffff:" + ADDRESS, "routing_context": "blue"},
    ]
    assert not projection.find_interface_address("::ffff:" + ADDRESS, None, "red")
    [red] = projection.find_interface_address(ADDRESS, None, "red")
    assert red["id"] == graph.node_id(peer)
    reported = ObjectRef(object_type="INTERFACE", identity={
        "reporter": CLIENT, "reported_device": PEER, "name": "eth0",
    })
    assert not object_within_devices(reported, frozenset({CLIENT}), known_devices=frozenset({CLIENT, PEER}))
