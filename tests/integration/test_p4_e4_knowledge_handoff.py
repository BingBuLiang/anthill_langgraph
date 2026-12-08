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


async def test_initial_returns_parser_knowledge_to_formal_gda_without_writes(tmp_path, monkeypatch):
    physical = replay(monkeypatch)
    requests = {"scoping": [], "general": []}
    summary = "The two local captures report the same configured address."
    unresolved = ["The intended addressing and interconnect are unknown."]
    limitations = ["The local captures do not show advertisement delivery."]

    def provider(request):
        payload = view(request)
        if payload is None:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "Reported redundant gateway issue.",
                                       "object_hints": [*DEVICES, "Vlanif120"]}]},
                "seed_hints": list(DEVICES),
            })
        wire = json.loads(request.content)
        role = "scoping" if wire["messages"][0]["content"].startswith("# Scoping Agent") else "general"
        requests[role].append(payload)
        if role == "general":
            if len(requests[role]) == 1:
                return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
            return tools_reply("abstain", {"reason": "The intended addressing needs further investigation."})
        if len(requests[role]) == 1:
            return tools_reply("read_cli", read(DEVICES[0], SCOPED_CONFIG),
                               ("read_cli", read(DEVICES[1], SCOPED_CONFIG)))
        return tools_reply("return_result", {
            "sufficiency": "PARTIAL", "summary": summary,
            "unresolved": unresolved, "limitations": limitations,
        })

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=DEVICES, operations={READ_CLI},
        question="Investigate the reported redundant gateway issue involving CORE_SW_01 and CORE_SW_02.",
        scoping_limits=ScopingLimits(max_calls=4, max_reads=2, case_reserve=()),
    )
    assert physical == [(device, CONFIG_CAPTURE) for device in DEVICES]
    assert len(requests["scoping"]) == len(requests["general"]) == 2
    assert set(configured_address_ids(requests["scoping"][-1]["context_pack"])) == set(DEVICES)
    assert not events(result, "scoping_topology_committed")
    for payload in requests["general"]:
        pack = payload["context_pack"]
        handoff = pack["scoping_result"]
        assert handoff["summary"] == summary and handoff["unresolved"] == unresolved
        assert all(limit in handoff["limitations"] for limit in limitations)
        assert handoff["outcome"] == "PARTIAL"
        assert handoff["topology_refs"] and handoff["evidence_refs"] and handoff["observation_refs"]
        assert pack["topology"]["nodes"] and pack["topology"]["edges"] and pack["evidence_catalog"]
        assert {"leads", "context_needs"}.isdisjoint(pack)
    scoping_receipts, gda_receipts = (
        {row["receipt_id"] for row in events(result, "evidence_window_delivered")
         if row["actor"].startswith(f"diagnosis.{role}:")} for role in ("scoping", "general")
    )
    assert len(scoping_receipts) == 2 and len(gda_receipts) == 1 and not (scoping_receipts & gda_receipts)
    assert not requests["general"][1].get("evidence_working_set")
    with store.transaction(write=False) as tx:
        [handoff] = tx.scoping_results(result.case_id)
        assert handoff.summary == summary and handoff.unresolved == tuple(unresolved)
        assert set(limitations) <= set(handoff.limitations)
        assert handoff.stop_reason == "RETURN_RESULT"


@pytest.mark.parametrize("partial_source", [False, True])
async def test_graph_provenance_does_not_confirm_missing_fact(tmp_path, monkeypatch, partial_source):
    """T04: the exact SDK body either omits the fact or carries only a fragment of it."""
    replay(monkeypatch)
    old_project = ModelScopingAgent.project_payload
    source = {}

    def projected(self, payload):
        value = old_project(self, payload)
        if isinstance(value, dict) and (pack := value.get("context_pack")):
            for row in pack.get("evidence_summary", []):
                fact = row.get("fact", {})
                if (fact.get("object", {}).get("identity", {}).get("device") == DEVICES[0]
                        and "configured_ip_prefixes" in fact.get("attributes", {})):
                    source["unconfirmed"] = row["evidence_id"]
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
            assert "attribute_sources" not in node
            provenance = source["unconfirmed"]
            return tools_reply("submit_topology_update", {"objects": [{
                "node_ref": node["id"], "attributes": {"uncommitted_field": "value"},
                "attribute_basis": {"uncommitted_field": [provenance]},
            }]})
        return tools_reply("return_result", {"sufficiency": "PARTIAL"})

    (result, store) = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 3
    assert any("source metadata is not a delivered fact" in str(event.get("reason"))
               for event in events(result, "scoping_turn"))
    with store.transaction(write=False) as tx:
        assert all("uncommitted_field" not in node.attributes
                   for node in tx.topology(result.case_id).nodes.values())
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
    assert result.context_pack.scoping_result.stop_reason == (
        "RETURN_RESULT_ASSISTED" if unsafe_return else "RETURN_RESULT"
    )
    if unsafe_return:
        assert any(row.get("code") == "TOPOLOGY_CORRECTION_REQUIRED" for row in events(result, "scoping_tool_result"))
    else:
        assert "SAME_BATCH_TOPOLOGY_UPDATE_REJECTED" in result.context_pack.scoping_result.limitations
    with store.transaction(write=False) as tx:
        node = tx.topology(result.case_id).nodes[saved["node"]]
        assert node.attributes["dhcp_mode"] == "relay" and "uncommitted_field" not in node.attributes
        assert node.attribute_sources["dhcp_mode"][0].refs == ("receipt:" + saved[DEVICES[0]],)


async def test_initial_free_text_alone_cannot_supply_material(tmp_path, monkeypatch):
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
        return tools_reply("return_result", {
            "summary": "Unverified background knowledge.",
            "unresolved": ["Which interface is physically attached?"], "sufficiency": "PARTIAL",
        })

    result, store = await exercise(tmp_path, monkeypatch, provider, raw_bytes=0)
    assert rounds == 1 and not physical
    pack = result.context_pack
    assert pack.scoping_result.outcome == "BLOCKED" and not pack.topology.nodes
    assert pack.scoping_result.unresolved == ("Which interface is physically attached?",)
    with store.transaction(write=False) as tx:
        assert not tx.topology(result.case_id).nodes
