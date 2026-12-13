"""Exercise the frozen P4-E3 read, submit and handoff contracts."""
from native_tool_fixture import scoping_handoff
from pathlib import Path
import json
from hashlib import sha256

from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import completion, events, run_case, tools_reply

from gda_fixtures import sdk_feedback

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.evidence.topology_sources import topology_source_lookup
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.contracts.context_pack import ContextEpochs, ContextPack
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment, SCOPED_CONFIG, _interface_capture
from anthill.network.vrp_topology import parse_vrp_topology

ROOT = Path(__file__).resolve().parents[2]
CAPTURES = ROOT / "CTBench_question" / "1"


def capture(device, command):
    return (CAPTURES / device / (command.replace(" ", "_") + ".txt")).read_bytes()


def test_real_vrp_ranges_and_explicit_relations():
    local = "CORE_SW_01"
    for command in ("display interface brief", "display ip interface brief", "display vrrp verbose", "display vlan"):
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
            tagged = [fact for fact in facts if fact.binding and fact.object.identity.get("vlan_id") == "120"]
            assert {fact.interface for fact in tagged} == {"Eth-Trunk1", *(f"GE1/0/{i}" for i in range(3, 8))}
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
    section, _, _ = _interface_capture(full_config.decode())
    assert not parse_vrp_topology(local, SCOPED_CONFIG, full_config)
    scoped_facts = parse_vrp_topology(local, SCOPED_CONFIG, section.encode())
    configured, = (fact for fact in scoped_facts if fact.binding)
    assert configured.interface == "Vlanif120" and configured.configured
    assert any(fact.object == configured.object and fact.attributes == {"configured_priority": 120}
               for fact in scoped_facts)
    assert all(fact.object.identity.get("name", "Vlanif120") == "Vlanif120" for fact in scoped_facts)
    assert not parse_vrp_topology(local, "display ospf lsdb", capture(local, "display ospf lsdb"))


def test_role_task_projection_uses_limits_and_symptoms():
    public = json.loads((ROOT / "CTBench_question/q1_full_question_information.json").read_bytes())["question"]["text"]
    context = ContextPack.model_construct(question=public, evidence_summary=(), observation_summary=())
    view = DiagnosisContextProjector.scoping_model_input(context)
    assert "question" not in view
    assert "Do not consider deploying NAT functions on Huawei firewalls in this question." in view["user_constraints"]
    assert any("Core_SW_02" in row for row in view["user_constraints"])
    assert "shutdown" not in str(view) and "output format" not in str(view).lower()
    mixed = "Hosts behind Leaf-3 report packet loss. Please avoid changing any configuration. Output format: fault-node."
    view = DiagnosisContextProjector.scoping_model_input(context.model_copy(update={"question": mixed}))
    assert view["user_constraints"] == ["Please avoid changing any configuration."]


@pytest.mark.parametrize("scoping_only", [True, False])
async def test_real_read_increment_and_handoff(tmp_path, monkeypatch, scoping_only):
    device = "CORE_SW_01"
    command = "display vrrp verbose"
    stdout = capture(device, command).decode()
    physical = []

    class Replay:
        async def request(self, path, payload=None):
            if path.endswith("health"):
                reply = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                reply = {"status": "success", "question_id": 1, "devices": [device], "device_count": 1}
            else:
                assert payload["device_name"] == device and payload["command"] == command
                physical.append(command)
                reply = {"status": "success", "device_name": device, "command_executed": command, "result": stdout}
            return HTTPReply(200, json.dumps(reply).encode())

    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {device: (command,)},
    ))
    rounds = 0
    receiver = []
    material = {}

    def provider(request):
        nonlocal rounds
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "Reports VRRP dual-master.",
                                       "object_hints": [device, "Vlanif120"]}]},
                "seed_hints": [device],
            })
        payload = json.loads(wire["messages"][-1]["content"])
        pack = payload["context_pack"]
        if not wire["messages"][0]["content"].startswith("# Scoping Agent"):
            receiver.append(pack)
            windows = material_ranges(payload)
            assert windows and all(row["source_ref"].removeprefix("receipt:") != material["source_ref"].removeprefix("receipt:") for row in windows)
            return tools_reply("abstain", {"reason": "The affected topology remains partially observed."})
        rounds += 1
        assert "question" not in pack
        if rounds == 1:
            assert not pack.get("topology", {}).get("nodes", [])
            return tools_reply("read_cli", {"device": device, "command": command, "purpose": "Read local VRRP"})
        if windows := material_ranges(payload):
            material.update(windows[0])
        node = next(row for row in pack["topology"]["nodes"] if row["object"]["identity"].get("vrid") == "6")
        assert node["attributes"]["state"] == "Master"
        assert any(row["relation_type"] == "VRRP_INSTANCE_ON_INTERFACE" for row in pack["topology"]["edges"])
        if rounds == 2:
            return tools_reply("structure_update", {
                "assertions": [{
                    "subject": node["id"], "attributes": {"state": "Master"},
                    "basis_refs": [material["source_ref"]],
                }],
            })
        if rounds == 3:
            [feedback] = list(sdk_feedback(wire["messages"]).values())
            assert feedback["status"] == "COMPLETED"
            [confirmed] = feedback["results"]
            assert confirmed["outcome"] == "ALREADY_EXISTS"
            assert confirmed["assurance"] == "DETERMINISTIC"
            assert confirmed["basis_indices"] == [0] and "changes" not in confirmed
            return tools_reply("structure_update", {"assertions": [
                {"subject": node["id"], "attributes": attrs,
                 "basis_refs": ["ev:undelivered"], "reason": "Verify refusal of a nonexistent source."}
                for attrs in ({"state": "Master"}, {"uncommitted_field": "value"})
            ]})
        [feedback] = list(sdk_feedback(wire["messages"]).values())
        assert feedback["status"] == "REJECTED"
        assert [(item["index"], item["outcome"], item["code"]) for item in feedback["results"]] == [
            (0, "SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE"),
            (1, "SOURCE_NOT_AUTHORIZED", "STRUCTURAL_SOURCE_UNAVAILABLE"),
        ]
        assert "state" not in node.get("agent_proposed_attributes", ())
        assert node["version_ref"].startswith(node["id"] + "@")
        assert "uncommitted_field" not in node["attributes"]
        return tools_reply("handoff", scoping_handoff((
            "Whether peer traffic reaches the bound interface.", "The local capture does not observe peer traffic.",
        )))

    fixture_errors = []

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            fixture_errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, checked_provider, devices=(device,), operations={READ_CLI},
        question=f"Investigate the VRRP dual-master symptom on {device} Vlanif120.",
        scoping_limits=ScopingLimits(max_calls=5, max_reads=2, case_reserve=()), scoping_only=scoping_only,
    )
    if fixture_errors:
        raise fixture_errors[0]
    assert physical == [command] and rounds == 4, events(result, "scoping_turn")
    pack = result.context_pack.model_dump(mode="json") if scoping_only else receiver[0]
    assert pack["topology"]["nodes"] and pack["topology"]["edges"] and not pack.get("leads")
    assert pack["scoping_result"]["topology_refs"]
    body = pack["scoping_result"]["local_payload"] if scoping_only else pack["initial_handoff"]["payload"]
    assert body["unresolved_premises"][0]["premise"] == "Whether peer traffic reaches the bound interface."
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        case = tx.get(result.case_id)
        observation, = tx.observations(result.case_id)
        assert len(graph.nodes) == 12 and len(graph.edges) == 6
        evidence = tx.evidence(result.case_id)
        assert sum(row.fact["kind"] == "raw_cli" for row in evidence) == 1
        assert all(row.capability == READ_CLI for row in evidence)
        node = next(row for row in graph.nodes.values() if row.object.identity.get("vrid") == "6")
        assert {source.origin.value for source in node.attribute_sources["state"]} == {"OBSERVATION_DERIVED"}
        assert not any(key.endswith("uncommitted_field") for key in node.attributes)
    trace = DiagnosisTrace(result.case_id, store)
    trace.events[:] = list(result.diagnosis_trace)
    ref = stored_material(store, result.case_id)[material["source_ref"]]
    epoch = ContextEpochs(config_epoch=observation.payload["config_epoch"], state_epoch=observation.payload["state_epoch"])

    def lookup(**settings):
        limits = {"allow_text": True, "scan_limit": 65_536}
        limits.update(settings)
        return topology_source_lookup(store, case, trace, limits.pop("epochs", epoch), **limits)

    assert lookup()(ref) == observation.observation_id
    assert lookup()("receipt:not-delivered") is None
    assert lookup(allow_text=False)(ref) is None
    assert lookup(scan_limit=1)(ref) is None
    assert lookup(permits_observation=lambda _: False)(ref) is None
    assert lookup(permits_raw=lambda *_: False)(ref) is None
    assert lookup(epochs=epoch.model_copy(update={"state_epoch": "stale"}))(ref) is None
    entry = next(item for item in trace.events if item["kind"] == "evidence_window_delivered"
                 and item["payload"]["receipt_id"] == ref.removeprefix("receipt:"))
    payload = entry["payload"]
    assert payload["observation_id"] == observation.observation_id
    for field, value in (("blob_digest", "0" * 64), ("slice_digest", "0" * 64), ("end_byte", 999_999)):
        original = payload[field]
        payload[field] = value
        assert lookup()(ref) is None
        payload[field] = original
    digest = observation.raw_output_refs[0].digest
    case_dir = sha256(result.case_id.encode()).hexdigest()
    blob = tmp_path / "p01.db.raw_outputs" / case_dir / "sha256" / digest[:2] / digest
    data = blob.read_bytes()
    blob.write_bytes(b"!" + data[1:])
    try:
        assert lookup()(ref) is None
    finally:
        blob.write_bytes(data)
    trace.case_id = "case:other"
    assert lookup()(ref) is None
