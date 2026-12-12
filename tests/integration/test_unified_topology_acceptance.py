"""P2 acceptance through the native SDK, Case Host, archive and SQLite."""

import json
from hashlib import sha256

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime

from gda_fixtures import sdk_feedback
from native_tool_fixture import primitive_call, scoping_handoff

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration import read_coordinator
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.paths import PathResult
from anthill.contracts.relations import RelationInput, RelationOrigin, TopologySource
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.network.capabilities import CapabilityRegistry, FactSummary
from anthill.network.cli_topology import archived_cli_source
from anthill.network.derivation import RelationDerivation

DEVICES = ("CE", "ISP")


def obj(kind, device, **identity):
    return {"object_type": kind, "identity": {"device": device, **identity}}


def path_action():
    return {
        "mode": "FIND_PATH",
        "path_query": {"kind": "STRUCTURAL", "start": obj("DEVICE", "CE"),
                      "target": obj("DEVICE", "ISP")},
    }


def mock_network(monkeypatch, captures, *, truncated=()):
    calls = []

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                reply = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                reply = {
                    "status": "success", "question_id": 1,
                    "devices": list(DEVICES), "device_count": len(DEVICES),
                }
            else:
                device, command = payload["device_name"], payload["command"]
                calls.append((device, command))
                reply = {
                    "status": "success", "device_name": device, "command_executed": command,
                    "result": captures[device, command],
                }
                if (device, command) in truncated:
                    return HTTPReply(200, json.dumps(reply).encode(), truncated=True)
            return HTTPReply(200, json.dumps(reply).encode())

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {device: tuple(cmd for dev, cmd in captures if dev == device) for device in DEVICES},
    ))
    return calls


def read(device, command):
    return "read_cli", {"device": device, "command": command, "purpose": "Observe current interface structure."}


async def diagnose(tmp_path, monkeypatch, provide, *, max_turns=12, max_reads=6, directed=False):
    errors, replies = [], []
    delegated = False

    def provider(request):
        nonlocal delegated
        try:
            wire = json.loads(request.content)
            messages = wire["messages"]
            if "tools" not in wire:
                return runtime.completion(content={
                    "goal": {"symptoms": [{"symptom_id": "s1", "description": "Connectivity degradation",
                                           "object_hints": list(DEVICES)}]},
                    "seed_hints": list(DEVICES),
                })
            payload = json.loads(messages[-1]["content"])
            prior = list(sdk_feedback(messages).values())
            role = "scoping" if messages[0]["content"].startswith("# Scoping Agent") else "diagnosis"
            if directed and role == "diagnosis" and not delegated:
                delegated = True
                return runtime.tools_reply("delegate_scoping", {"goal": {
                    "question": "Is the previously reported port still attached?",
                    "purpose": "Return the observed connector and remaining gaps.",
                    "focus_devices": list(DEVICES),
                }})
            if directed and role == "scoping":
                tools = {item["function"]["name"]: item["function"] for item in wire["tools"]}
                if "structure_update" in tools:
                    choices = tools["structure_update"]["parameters"]["oneOf"]
                    assert [list(option["properties"]) for option in choices] == [["assertions"], ["removals"]]
            name, args, *extra = provide(role, payload, prior)
            assert primitive_call(name, args)[0] in {row["function"]["name"] for row in wire["tools"]}
            replies.append({
                "role": role, "tool": name, "arguments": args, "prior": prior,
                "wire": wire, "body_sha256": sha256(request.content).hexdigest(),
            })
            return runtime.tools_reply(name, args, *extra)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=DEVICES, operations={READ_CLI},
        quotas={
            BudgetResource.NETWORK_READ: max_reads + 2, BudgetResource.LLM_CALL: max_turns + 4,
            BudgetResource.EVIDENCE_ACCESS: 40, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20,
        },
        scoping_limits=ScopingLimits(
            max_reads=max_reads, max_calls=0 if directed else max_turns, case_reserve=(),
        ),
        delegated_scoping_limits=ScopingLimits(
            max_reads=max_reads, max_calls=max_turns, case_reserve=(), parent_reserve=(),
        ),
        question="Investigate unexpected traffic behavior.",
    )
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    return result, store, replies



async def test_p2_t05_unconfirmed_selector_is_handed_off_without_an_edge(tmp_path, monkeypatch):
    command = "display interface brief"
    calls = mock_network(monkeypatch, {
        ("CE", command): "eth0 description: possibly an ISP-facing cable. No neighbor identity confirmed.",
    })
    rounds = 0
    summary = "Verify the description against an actual neighboring device."

    def provide(role, payload, prior):
        nonlocal rounds
        if role == "diagnosis":
            pack = payload["context_pack"]
            assert not pack.get("leads") and (
                pack["initial_handoff"]["payload"]["unresolved_premises"][0]["impact_on_diagnosis"] == summary
            )
            return "abstain", {"reason": "The remote endpoint is unknown."}
        rounds += 1
        if rounds == 1:
            return read("CE", command)
        if rounds == 2:
            return "query_topology", path_action()
        found = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert found.completeness == "UNKNOWN" and not found.paths
        assert any(gap.reason == "RELATION_GAP" for gap in found.gaps)
        return "handoff", scoping_handoff(("Remote endpoint", summary))

    result, store, _ = await diagnose(tmp_path, monkeypatch, provide)
    assert calls == [("CE", command)]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not graph.nodes and not graph.edges


async def test_p2_t06_and_t07_current_attributes_and_conflicting_links(tmp_path, monkeypatch):
    old, new, other = "display interface brief", "display interface eth0", "display interface eth1"
    captures = {
        ("CE", old): "eth0 is UP. Description: uplink. Local panel reports cable to ISP eth0.\n",
        ("CE", new): "eth0 is DOWN. Local panel reports cable to ISP eth1.\n",
        ("ISP", other): "eth0 and eth1 are interfaces. Current patching is ambiguous.\n",
    }
    calls = mock_network(monkeypatch, captures)
    step, raw, source_refs, ids = 0, {}, {}, {}
    confirmed_nodes, parsed_refs = [], {}
    interpret = ObservationInterpreter.interpret_result
    derive = read_coordinator.relations_from_observation_evidence

    class FixturePanel:
        parser_version = "fixture-panel-v1"
        semantic_model_version = "fixture-panel-model-v1"

        @staticmethod
        def summarize_fact(fact, *, limit, relevant=()):
            return FactSummary(fields={"remote_interface": fact["remote_interface"]})

    capability_get = CapabilityRegistry.get

    def fixture_capability(self, name):
        return FixturePanel() if name == "FIXTURE_PATCH_PANEL" else capability_get(self, name)

    monkeypatch.setattr(CapabilityRegistry, "get", fixture_capability)

    def fixture_patch_panel(self, request, observation):
        result = interpret(self, request, observation)
        command = request.args.get("command")
        if request.device != "CE" or command not in {old, new}:
            return result
        [archived] = result.records
        # The mock panel producer explicitly reports two competing physical
        # links. They are intentionally not Agent proposals after the C04
        # change: an unchecked proposal cannot create a traversable conflict.
        target = "eth0" if command == old else "eth1"
        [stdout] = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
        text = captures["CE", command]
        assert stdout.digest == sha256(text.encode()).hexdigest()
        return result.model_copy(update={"records": (*result.records, archived.model_copy(update={
            "evidence_id": f"ev:{observation.observation_id}:fixture-patch",
            "fact": {"kind": "fixture_panel_report", "remote_interface": target},
            "capability": "FIXTURE_PATCH_PANEL",
            "parser_version": FixturePanel.parser_version,
            "semantic_model_version": FixturePanel.semantic_model_version,
        }))})

    def fixture_topology(observation, records):
        fact = next((row for row in records if row.fact.get("kind") == "fixture_panel_report"), None)
        if fact is None:
            return derive(observation, records)
        command = observation.request.args["command"]
        [stdout] = [ref for ref in observation.raw_output_refs if ref.stream == "stdout"]
        value = "UP" if command == old else "DOWN"
        line = f"eth0 is {value}.".encode()
        material = archived_cli_source(observation.observation_id, stdout.digest, [(0, len(line))])
        parsed_refs[command] = material.refs[0]
        local = ObjectRef.model_validate(obj("INTERFACE", "CE", name="eth0"))
        remote = ObjectRef.model_validate(obj("INTERFACE", "ISP", name=fact.fact["remote_interface"]))
        return RelationDerivation(
            relations=(RelationInput(
                case_id=observation.case_id, relation_type="PHYSICAL_LINK",
                source_object=local, target_object=remote,
                material=TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED,
                                        refs=(fact.evidence_id,)),
            ),),
            attributes=((local, {"oper_status": value, "physical_state": value}, material),),
        )

    monkeypatch.setattr(ObservationInterpreter, "interpret_result", fixture_patch_panel)
    monkeypatch.setattr(read_coordinator, "relations_from_observation_evidence", fixture_topology)
    delivered = EvidenceAccess.delivered

    def track_confirmed_node(access, feedback, invocation):
        if isinstance(feedback, dict) and feedback.get("mode") == "GET_NODE":
            confirmed_nodes.append((invocation, feedback["node"], feedback.get("delivery_context")))
        return delivered(access, feedback, invocation)

    monkeypatch.setattr(EvidenceAccess, "delivered", track_confirmed_node)

    def assert_attribute(key, value, command):
        return {"assertions": [{
            "subject": "CE interface eth0",
            "attributes": {key: value}, "basis_refs": [source_refs[command]],
            "reason": "The cited capture explicitly reports this local observation.",
        }]}

    def provide(role, payload, prior):
        nonlocal step
        if role == "diagnosis":
            return "abstain", {"reason": "The competing connections require additional observation."}
        for window in material_ranges(payload):
            if window["text"].startswith("eth0 is UP"):
                raw[old] = window["ref"]
                source_refs[old] = window["source_ref"]
            elif window["text"].startswith("eth0 is DOWN"):
                raw[new] = window["ref"]
                source_refs[new] = window["source_ref"]
            elif "patching is ambiguous" in window["text"]:
                raw[other] = window["ref"]
                source_refs[other] = window["source_ref"]
        step += 1
        if step == 1:
            return read("CE", old)
        if step == 2:
            return read("ISP", other)
        if step == 3:
            [local] = [row for row in payload["context_pack"]["topology"]["nodes"]
                       if row["object"] == obj("INTERFACE", "CE", name="eth0")]
            ids["ce"] = local["id"]
            [edge] = payload["context_pack"]["topology"]["edges"]
            ids["initial"] = edge["id"]
            # The new Parser commits DOWN in the read transaction. Therefore
            # capture the old UP in the previous exchange, not in that read's
            # exchange where rendering already uses the new Workbench state.
            return ("structure_update", assert_attribute("panel_description", "uplink", old),
                    ("query_topology", {"mode": "GET_NODE", "node_ref": ids["ce"]}))
        if step == 4:
            assert prior[0]["results"][0]["outcome"] == "WRITTEN", prior
            return read("CE", new)
        if step == 5:
            return "structure_update", assert_attribute("physical_state", "DOWN", new)
        if step == 6:
            assert prior[-1]["results"][0]["outcome"] == "ALREADY_EXISTS", prior
            return ("structure_update", assert_attribute("physical_state", "UP", old),
                    ("query_topology", {"mode": "GET_NODE", "node_ref": ids["ce"]}))
        if step == 7:
            assert prior[0]["results"][0]["code"] == "STRUCTURAL_ATTRIBUTE_VALUE_MISMATCH", prior
            node = prior[-1]["evidence_access_feedback"]["node"]
            assert node["attributes"]["oper_status"] == "DOWN"
            assert node["attributes"]["open:panel_description"] == "uplink"
            return "structure_update", assert_attribute("panel_port_report", "ISP eth1", new)
        if step == 8:
            assert prior[-1]["results"][0]["outcome"] == "WRITTEN", prior
            return "query_topology", path_action()
        path = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert not any(candidate.reaches_target for candidate in path.paths)
        assert any(gap.reason == "CONFLICT_GAP" for gap in path.gaps)
        return "handoff", scoping_handoff(
            ("Current interface status and physical endpoint", "The fault path remains unverified."),
        )

    result, store, replies = await diagnose(tmp_path, monkeypatch, provide)
    index = stored_material(store, result.case_id)
    assert calls == [("CE", old), ("ISP", other), ("CE", new)]
    scoped = [reply for reply in replies if reply["role"] == "scoping"]
    starts = [event for event in runtime.events(result, "llm_started")
              if event.get("invocation", "").startswith("scoping:")]
    assert len(scoped) == len(starts) == 9
    assert [row["body_sha256"] for row in scoped] == [event["sdk_body_sha256"] for event in starts]

    # Read the actual old and current tool payloads, not a recreated graph.
    prior_up = next(row["evidence_access_feedback"] for row in scoped[3]["prior"]
                    if row.get("evidence_access_feedback", {}).get("mode") == "GET_NODE")
    current_down = scoped[6]["prior"][-1]["evidence_access_feedback"]
    [historical_up] = [
        json.loads(message["content"])["evidence_access_feedback"]
        for message in scoped[6]["wire"]["messages"] if message["role"] == "tool"
        and json.loads(message["content"]).get("evidence_access_feedback", {}).get("mode") == "GET_NODE"
        and json.loads(message["content"])["evidence_access_feedback"].get("delivery_context")
        == "HISTORICAL_REQUEST"
    ]
    assert historical_up == {**prior_up, "delivery_context": "HISTORICAL_REQUEST"}
    assert current_down.get("delivery_context") != "HISTORICAL_REQUEST"
    assert prior_up["node"]["id"] == current_down["node"]["id"] == ids["ce"]
    assert prior_up["node"]["version_ref"] != current_down["node"]["version_ref"]
    def canonical(node):
        from copy import deepcopy
        copy = deepcopy(node)
        for sources in [copy["sources"], *copy["attribute_sources"].values()]:
            for source in sources:
                source["refs"] = [index.get(ref, ref) for ref in source["refs"]]
        return copy

    for feedback, value, command in ((historical_up, "UP", old), (current_down, "DOWN", new)):
        actual = feedback["node"]
        assert actual["attributes"]["oper_status"] == value
        [support] = actual["attribute_sources"]["oper_status"]
        assert support["origin"] == "OBSERVATION_DERIVED"
        assert [index[ref] for ref in support["refs"]] == [parsed_refs[command]]
        assert parsed_refs[command].startswith(f"cli-topology-v1:{index[raw[command]]}:")
        assert actual["attribute_sources"]["open:panel_description"] == [
            {"origin": "AGENT_PROPOSED", "refs": [source_refs[old]]},
        ]

    actual_workbench = json.loads(scoped[6]["wire"]["messages"][-1]["content"])
    [current_node] = [row for row in actual_workbench["context_pack"]["topology"]["nodes"]
                      if row["id"] == ids["ce"]]
    assert current_node["attributes"]["oper_status"] == "DOWN"

    # The original UP response as first sent remains privately intact even
    # though only its later wire projection carries past-tense context.
    [record] = [event for event in runtime.events(result, "scoping_interaction_tools_sent")
                if event["round"] == 4]
    [old_file] = list((tmp_path / "p01.db.model_debug").glob(record["record"]["ref"]))
    assert sha256(old_file.read_bytes()).hexdigest() == record["record"]["record_sha256"]
    old_response = [json.loads(message["content"]) for message in
                    json.loads(old_file.read_bytes())["payload"]["messages"]]
    assert any(row.get("evidence_access_feedback") == {**prior_up, "node": canonical(prior_up["node"])} for row in old_response)

    # Both intended GET_NODE submissions were confirmed once. Replaying old
    # results never reruns the query, recounts growth or spends raw coverage.
    assert confirmed_nodes == [
        (starts[3]["invocation"], canonical(prior_up["node"]), None),
        (starts[6]["invocation"], canonical(current_down["node"]), None),
    ]
    [stale_round] = [row for row in runtime.events(result, "scoping_turn")
                     if row["round"] == 6 and "progress_effect" in row]
    assert stale_round["progress_effect"] == "INCREMENT" and stale_round["progress"] is False
    scoping_ids = {event["invocation"] for event in starts}
    receipts = [row for row in runtime.events(result, "evidence_window_delivered")
                if row["invocation"] in scoping_ids]
    assert {row["observation_id"] for row in receipts} == {index[ref] for ref in raw.values()}
    assert len({row["receipt_id"] for row in receipts}) == len(receipts) == 3
    charges = {row["invocation"]: row["committed_first_delivery_bytes"]
               for row in runtime.events(result, "evidence_working_set_confirmed")
               if row["invocation"] in scoping_ids}
    assert [charges.get(row["invocation"], 0) for row in starts] == [
        0, len(captures["CE", old].encode()), len(captures["ISP", other].encode()), 0,
        len(captures["CE", new].encode()), 0, 0, 0, 0,
    ]
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["model_calls"] == 9 and handoff["physical_reads"] == 3
    # Three automatic restores and three intentional topology queries (the
    # two GET_NODE calls plus the final path query), and no history debit.
    assert handoff["budget_used"]["EVIDENCE_ACCESS"] == 6
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        node = graph.nodes[ids["ce"]]
        assert node.attributes["oper_status"] == "DOWN"
        assert node.attributes["open:panel_description"] == "uplink"
        assert node.attributes["open:panel_port_report"] == "ISP eth1"
        assert node.attribute_sources["oper_status"][0].refs == (parsed_refs[new],)
        assert node.attribute_sources["open:panel_description"][0].refs == (index[source_refs[old]],)
        assert ids["initial"] in graph.edges and len(graph.edges) == 2
        assert len(tx.observations(result.case_id)) == 3
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 3 and not budget.reservations


@pytest.mark.parametrize("target_kind", ["wire", "CE"])
async def test_p2_t12_explicit_current_removal_cascades_without_inventing_absence(
    tmp_path, monkeypatch, target_kind,
):
    connected = "display interface brief"
    unrelated = "display interface eth0"
    truncated = "display interface mtu"
    removed = "display interface description"
    calls = mock_network(monkeypatch, {
        ("CE", connected): "Patch record: CE eth0 physically connected to ISP eth0.",
        ("ISP", connected): "Patch record: ISP eth0 physically connected to CE eth0.",
        ("CE", unrelated): "Interface table did not include a remote endpoint in this sample.",
        ("CE", truncated): "Possibly removed, without the complete capture.",
        ("CE", removed): "New patch record: CE eth0 connector was physically disconnected and the port was removed.",
    }, truncated={("CE", truncated)})
    step, sources, refs = 0, {}, {}
    def action(target, source):
        return {"removals": [{
            "ref": target, "basis_refs": [source],
            "reason": "Current patch record explicitly reports the port removed.",
        }]}

    def provide(role, payload, prior):
        nonlocal step
        if role == "diagnosis":
            return "abstain", {"reason": "The former port has been removed from the current map."}
        for window in material_ranges(payload):
            text = window["text"]
            if text.startswith("Patch record"):
                sources[window["device"]] = window["source_ref"]
            elif text.startswith("New patch record"):
                sources["removed"] = window["ref"]
        step += 1
        if step == 1:
            return read("ISP", connected)
        if step == 2:
            return "structure_update", {"assertions": [
                {"subject": "ISP interface eth0", "basis_refs": [sources["ISP"]]},
            ]}, read("CE", connected)
        if step == 3:
            return "structure_update", {"assertions": [{
                "subject": "CE interface eth0", "relation": "patch_connection",
                "target": "ISP interface eth0", "basis_refs": [sources["CE"]],
                "reason": "The CE patch record names the already observed ISP port.",
            }]}
        if step == 4:
            [discovery] = prior[-1]["results"]
            assert discovery["outcome"] == "WRITTEN"
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                graph = tx.topology("case:p01")
                refs.update({node.object.identity["device"]: node.id for node in graph.nodes.values()})
                [refs["wire"]] = graph.edges
            return read("CE", unrelated)
        if step == 5:
            return (
                "structure_update", action(refs["wire"], sources["CE"]),
                ("query_topology", {"mode": "GET_RELATIONS", "device": "CE"}),
                read("CE", removed),
            )
        if step == 6:
            assert prior[0]["feedback"]["code"] == "TOPOLOGY_REMOVAL_REQUIRES_CURRENT_MATERIAL"
            [edge] = prior[1]["evidence_access_feedback"]["edges"]
            assert edge["id"] == refs["wire"]
            return read("CE", truncated)
        if step == 7:
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                [incomplete] = [row for row in tx.observations("case:p01") if row.truncated]
            return "structure_update", action(refs["wire"], incomplete.observation_id)
        if step == 8:
            assert prior[-1]["feedback"]["code"] == "TOPOLOGY_SOURCE_UNAVAILABLE"
            return "structure_update", action(refs[target_kind], sources["removed"])
        if step == 9:
            assert not prior  # The previous pair's older topology pins no longer resolve.
            assert payload["interaction_history_omission"]["current_exchange_unavailable"] == 1
            receipt = payload["context_pack"]["topology_mutation_feedback"]
            assert receipt == {
                "status": "COMMITTED", "removed_refs": sorted({refs["wire"], refs[target_kind]}),
            }
            return "query_topology", path_action()
        path = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert path.completeness == "UNKNOWN" and not path.paths
        return "report", {
            "answer_status": "PARTIAL",
            "unresolved_premises": [{
                "premise": "Other connections", "impact_on_diagnosis": "The remaining path is unverified.",
            }],
        }

    result, store, replies = await diagnose(tmp_path, monkeypatch, provide, max_turns=14, directed=True)
    [ack_wire] = [
        row["wire"] for row in replies if row["role"] == "scoping"
        and "topology_mutation_feedback" in json.loads(row["wire"]["messages"][-1]["content"])["context_pack"]
    ]
    # The independent ISP discovery remains valid. No deleted edge or removal may replay.
    for row in ack_wire["messages"]:
        if row["role"] != "assistant":
            continue
        for call in row.get("tool_calls", ()):
            if call["function"]["name"] == "structure_update":
                assert json.loads(call["function"]["arguments"]) == {
                    "assertions": [{"subject": "ISP interface eth0", "basis_refs": [sources["ISP"]]}]
                }
    assert calls == [
        ("ISP", connected), ("CE", connected), ("CE", unrelated), ("CE", removed), ("CE", truncated),
    ]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not graph.edges
        assert set(graph.nodes) == {refs["ISP"]} | ({refs["CE"]} if target_kind == "wire" else set())
    [removal] = runtime.events(result, "scoping_topology_committed")[-1]["removals"]
    assert removal["ref"] == refs[target_kind] and removal["material_refs"][0].startswith("receipt:")


@pytest.mark.parametrize("normalized", [False, True])
async def test_configuration_path_query_keeps_policy_and_source_on_wire(tmp_path, monkeypatch, normalized):
    from anthill.network.adapters.containerlab import ContainerlabReadGateway
    from anthill.network.capabilities import ConfigSnapshotResponse
    from anthill.network.frr import config_body_digest

    if normalized:
        capture_record = ContainerlabReadGateway._capture_record

        def fixture_config(self, request, capture, payload, started):
            row = capture_record(self, request, capture, payload, started)
            if request.operation != "READ_DEVICE_CONFIG":
                return row
            raw_lines = tuple(capture.stdout.decode().splitlines())
            snapshot = ConfigSnapshotResponse(
                section="bgp", view="bgpd", daemon="bgpd", command=payload["command"],
                raw_lines=raw_lines, banner_offset=0, source_config_digest=config_body_digest(raw_lines),
                completeness="COMPLETE", config_epoch=row.payload["config_epoch"],
                state_epoch=row.payload["state_epoch"], diagnostics=(),
            )
            return row.model_copy(update={
                "normalization_status": "READY",
                "payload": row.payload | snapshot.model_dump(mode="json"),
            })

        monkeypatch.setattr(ContainerlabReadGateway, "_capture_record", fixture_config)

    rounds = 0
    state = {}
    query = {
        "kind": "STRUCTURAL",
        "start": obj("BGP_PEER", "CE", peer="192.0.2.6", vrf="default", afi_safi="ipv4"),
        "target_prefix_list": "P",
        "policy_stage": "bgp_import",
        "max_paths": 1,
        "max_hops": 2,
    }

    def provider(request):
        nonlocal rounds
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        assert wire["messages"][0]["content"].startswith("# Scoping Agent")
        rounds += 1
        if rounds == 1:
            return runtime.tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read configured policy dependencies.",
            })
        if rounds == 2:
            return runtime.tools_reply(
                "query_topology", {"mode": "FIND_PATH", "path_query": query},
                ("query_topology", {"mode": "FIND_PATH", "path_query": query | {"policy_stage": "bgp_export"}}),
                ("query_topology", {"mode": "FIND_PATH", "path_query": query | {"start": obj(
                    "BGP_PEER", "OUTSIDE", peer="192.0.2.6", vrf="default", afi_safi="ipv4",
                )}}),
            )
        replies = list(sdk_feedback(wire["messages"]).values())
        inbound, outbound, denied = replies
        found = PathResult.model_validate(inbound["evidence_access_feedback"]["path_result"])
        assert found.operational_status == "UNVERIFIED" and found.query.policy_stage == "bgp_import"
        if normalized:
            [chain] = found.paths
            assert chain.reaches_target
            assert any(hop.prefix_list == "P" and hop.evidence_refs for hop in chain.hops)
        else:
            assert not found.paths and found.completeness == "UNKNOWN"
        missing = PathResult.model_validate(outbound["evidence_access_feedback"]["path_result"])
        assert missing.completeness == "UNKNOWN" and not missing.paths
        assert "TOPOLOGY_PATH_OUTSIDE_SCOPE" in json.dumps(denied)
        state["found"] = found
        return runtime.tools_reply("handoff", {
            "handoff_readiness": "PARTIAL",
            "unresolved_premises": [{"premise": "Operational acceptance of the prefix",
                                     "impact_on_diagnosis": "The configuration alone does not establish acceptance."}],
        })

    errors = []

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, checked_provider, scoping_only=True, config=runtime.CONFIG + "end\n",
        scoping_limits=ScopingLimits(max_calls=5, case_reserve=()),
    )
    if errors:
        raise errors[0]
    assert rounds == 3 and bool(state["found"].paths) == normalized
    with store.transaction(write=False) as tx:
        [handoff] = tx.scoping_results(result.case_id)
        assert [row.premise for row in handoff.local_payload.unresolved_premises] == [
            "Operational acceptance of the prefix"
        ]
        assert {"path_query", "path_goal", "path_result"}.isdisjoint(handoff.model_dump())
        assert {"path_query", "path_goal"}.isdisjoint(handoff.goal.model_dump())
        assert bool(tx.topology(result.case_id).edges) == normalized
