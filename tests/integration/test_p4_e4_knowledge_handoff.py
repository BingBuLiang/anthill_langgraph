"""P4-E4 authorization and handoff through the actual Scoping SDK and SQLite."""
import json
from pathlib import Path

import pytest
import test_runtime_p01 as runtime
from test_runtime_p01 import completion, events, run_case, tools_reply

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG, CTBenchEnvironment
from anthill.diagnosis.scoping.agent import ModelScopingAgent

DEVICES = ("CORE_SW_01", "CORE_SW_02")
COMMANDS = (SCOPED_CONFIG, "display ip interface brief")
CAPTURES = Path(__file__).resolve().parents[2] / "CTBench_question" / "1"


def replay(monkeypatch):
    physical = []

    class Replay:
        async def request(self, path, payload=None):
            if path.endswith("health"):
                result = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                result = {"status": "success", "question_id": 1, "devices": list(DEVICES), "device_count": 2}
            else:
                device, command = payload["device_name"], payload["command"]
                physical.append((device, command))
                stdout = CAPTURES / device / (command.replace(" ", "_") + ".txt")
                result = {"status": "success", "device_name": device, "command_executed": command,
                          "result": stdout.read_bytes().decode()}
            return HTTPReply(200, json.dumps(result).encode())

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {device: COMMANDS for device in DEVICES},
    ))
    return physical


def view(request):
    wire = json.loads(request.content)
    if "tools" not in wire:
        return None
    return json.loads(wire["messages"][-1]["content"])


def read(device, command):
    return {"device": device, "command": command, "purpose": "Compare evidence about the reported interface."}


def endpoint(device):
    return {"object_type": "INTERFACE", "identity": {"device": device, "name": "Vlanif120"}}


def configured_address_ids(pack):
    return {
        row["fact"]["object"]["identity"]["device"]: row["evidence_id"] for row in pack["evidence_summary"]
        if "configured_ip_prefixes" in row.get("fact", {}).get("attributes", {})
    }


async def exercise(tmp_path, monkeypatch, provider, *, raw_bytes=8000, max_calls=7):
    failures = []

    def guarded(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result = await run_case(
        tmp_path, monkeypatch, guarded, devices=DEVICES, operations={READ_CLI},
        question="The reported VRRP dual-master symptom involves CORE_SW_01 and CORE_SW_02 Vlanif120.",
        scoping_limits=ScopingLimits(max_calls=max_calls, max_reads=2, max_raw_bytes=raw_bytes, case_reserve=()),
        scoping_only=True,
    )
    if failures:
        raise failures[0]
    return result


async def test_delivered_structure_supports_lead_and_need_without_raw_delivery(tmp_path, monkeypatch):
    """T03/T07/T08/T09/T11. Use both full, actually projected E3 configuration address facts."""
    physical = replay(monkeypatch)
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "VRRP dual-master on Vlanif120.",
                                       "object_hints": [*DEVICES, "Vlanif120"]}]},
                "seed_hints": list(DEVICES),
            })
        rounds += 1
        pack = payload["context_pack"]
        assert not payload.get("evidence_working_set", [])
        if rounds == 1:
            return tools_reply("read_cli", read(DEVICES[0], SCOPED_CONFIG), ("read_cli", read(DEVICES[1], SCOPED_CONFIG)))
        if rounds == 2:
            ids = configured_address_ids(pack)
            assert set(ids) == set(DEVICES)
            return tools_reply("submit_topology_update", {
                "leads": [{"statement": "Both captures report the same configured interface address.",
                           "objects": list(map(endpoint, DEVICES)), "basis_refs": list(ids.values())}],
            })
        if rounds == 3:
            assert len(pack["leads"]) == 1
            return tools_reply("submit_topology_update", {
                "context_need_updates": [{"question": "Is there evidence of advertisement delivery?",
                                          "kind": "PHYSICAL_ADJACENCY"}],
            })
        assert rounds == 4 and pack["context_needs"]["open"]
        return tools_reply("return_result", {"sufficiency": "PARTIAL", "unresolved": ["Advertisement delivery is unknown."]})

    (result, store) = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 4 and physical == [(device, CONFIG_CAPTURE) for device in DEVICES]
    final = result.context_pack
    assert final.leads and final.topology.nodes and final.context_needs.open
    assert final.scoping_result.stop_reason == "RETURN_RESULT"
    assert final.scoping_result.lead_refs and final.scoping_result.unresolved_need_refs
    assert not events(result, "evidence_window_delivered")
    assert len(events(result, "scoping_topology_committed")) == 2
    with store.transaction(write=False) as tx:
        assert tx.context(result.case_id).leads[0].basis_refs == final.leads[0].basis_refs
        assert tx.context(result.case_id).open_needs
        assert not tx.spans(result.case_id)


@pytest.mark.parametrize("partial_source", [False, True])
async def test_graph_provenance_does_not_confirm_missing_fact(tmp_path, monkeypatch, partial_source):
    """T04: the exact SDK body either omits the fact or carries only a fragment of it."""
    replay(monkeypatch)
    old_project = ModelScopingAgent.project_payload

    def projected(self, payload):
        value = old_project(self, payload)
        if isinstance(value, dict) and (pack := value.get("context_pack")):
            for row in pack.get("evidence_summary", []):
                fact = row.get("fact", {})
                if (fact.get("object", {}).get("identity", {}).get("device") == DEVICES[0]
                        and "configured_ip_prefixes" in fact.get("attributes", {})):
                    row["fact"] = {"kind": fact["kind"], "object": fact["object"]} if partial_source else {}
        return value

    monkeypatch.setattr(ModelScopingAgent, "project_payload", projected)
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "VRRP dual-master on Vlanif120.",
                                       "object_hints": [DEVICES[0], "Vlanif120"]}]}, "seed_hints": [DEVICES[0]],
            })
        rounds += 1
        if rounds == 1:
            return tools_reply("read_cli", read(DEVICES[0], SCOPED_CONFIG))
        if rounds == 2:
            node = next(n for n in payload["context_pack"]["topology"]["nodes"] if n["object"] == endpoint(DEVICES[0]))
            provenance = node["attribute_sources"]["configured_ip_prefixes"][0]["refs"][0]
            return tools_reply("submit_topology_update", {
                "leads": [{"statement": "Check address assignment.", "basis_refs": [provenance]}],
            })
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    (result, store) = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 3
    assert any("source metadata is not a delivered fact" in str(event.get("reason"))
               for event in events(result, "scoping_turn"))
    with store.transaction(write=False) as tx:
        assert not tx.context(result.case_id).leads
    assert not events(result, "evidence_window_delivered")


@pytest.mark.parametrize("unsafe_return", [False, True])
async def test_default_selection_bare_receipt_and_partial_handoff(tmp_path, monkeypatch, unsafe_return):
    """T01/T02/T05/T06/T09/T10. Bare own receipt and a failed mixed batch."""
    replay(monkeypatch)
    rounds = 0
    saved = {}

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "VRRP dual-master on Vlanif120.",
                                       "object_hints": [*DEVICES, "Vlanif120"]}]},
                "seed_hints": list(DEVICES),
            })
        rounds += 1
        pack = payload["context_pack"]
        if rounds == 1:
            return tools_reply("read_cli", read(DEVICES[0], SCOPED_CONFIG), ("read_cli", read(DEVICES[1], SCOPED_CONFIG)))
        if rounds == 2:
            for window in payload["evidence_working_set"]:
                assert window["source_ref"] == "receipt:" + window["receipt_id"]
                saved[window["device"]] = window["receipt_id"]
            saved["node"] = next(n["id"] for n in pack["topology"]["nodes"] if n["object"] == endpoint(DEVICES[0]))
            return tools_reply("submit_topology_update", {
                "basis_refs": [saved[device] for device in DEVICES],
                "objects": [{"node_ref": saved["node"], "attributes": {"dhcp_mode": "relay"},
                             "attribute_basis": {"dhcp_mode": [saved[DEVICES[0]]]}}],
            })
        if rounds == 3:
            assert any(n["id"] == saved["node"] and n["attributes"]["dhcp_mode"] == "relay"
                       for n in pack["topology"]["nodes"])
            return tools_reply("submit_topology_update", {
                "basis_refs": [saved[device] for device in DEVICES],
                "objects": [{"node_ref": saved["node"], "attributes": {"uncommitted_field": "must roll back"}}],
            })
        if rounds == 4:
            paired = {"sufficiency": "PARTIAL", "use_committed_only": True,
                      "unresolved": ["The paired update remains uncommitted."]}
            if unsafe_return:
                paired.update(sufficiency="SUFFICIENT", summary="The paired update was saved.")
            return tools_reply("submit_topology_update", {
                "objects": [{"node_ref": saved["node"], "attributes": {"uncommitted_field": "must roll back"},
                             "attribute_basis": {"uncommitted_field": ["f" * 32]}}],
            }, ("return_result", paired))
        assert rounds == 5 and unsafe_return
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    (result, store) = await exercise(tmp_path, monkeypatch, provider)
    assert rounds == (5 if unsafe_return else 4), events(result, "scoping_turn")
    assert len(events(result, "scoping_topology_committed")) == 1
    assert {row.get("code") for row in events(result, "scoping_tool_result")} >= {
        "TOPOLOGY_SOURCE_SCOPE_MISMATCH", "TOPOLOGY_SOURCE_UNAVAILABLE",
    }
    assert result.context_pack.scoping_result.stop_reason == "RETURN_RESULT"
    if unsafe_return:
        assert any(row.get("code") == "TOPOLOGY_CORRECTION_REQUIRED" for row in events(result, "scoping_tool_result"))
    else:
        assert "SAME_BATCH_TOPOLOGY_UPDATE_REJECTED" in result.context_pack.scoping_result.limitations
    with store.transaction(write=False) as tx:
        node = tx.topology(result.case_id).nodes[saved["node"]]
        assert node.attributes["dhcp_mode"] == "relay" and "uncommitted_field" not in node.attributes
        assert node.attribute_sources["dhcp_mode"][0].refs == ("receipt:" + saved[DEVICES[0]],)


async def test_need_only_can_be_handed_off_without_any_reads(tmp_path, monkeypatch):
    physical = replay(monkeypatch)
    rounds = 0

    def provider(request):
        nonlocal rounds
        payload = view(request)
        if payload is None:
            return completion(content={
                "goal": {"symptoms": [
                    {"symptom_id": "s1", "description": "VRRP dual-master.", "object_hints": [DEVICES[0]]},
                    {"symptom_id": "s2", "description": "Unexpected interface state.", "object_hints": [DEVICES[1]]},
                ]},
                "seed_hints": list(DEVICES),
            })
        rounds += 1
        if rounds == 1:
            return tools_reply("submit_topology_update", {
                "context_need_updates": [{"question": "Which peer interface is physically attached?",
                                          "kind": "PHYSICAL_ADJACENCY"}],
            })
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    result, store = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 2 and not physical
    pack = result.context_pack
    assert pack.scoping_result.outcome == "PARTIAL"
    assert pack.scoping_result.unresolved_need_refs and pack.context_needs.open and not pack.topology.nodes
    with store.transaction(write=False) as tx:
        assert tx.context(result.case_id).open_needs
