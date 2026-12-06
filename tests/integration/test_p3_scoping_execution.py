"""P3 Scoping investigation through the production SDK and SQLite paths."""

import json

import test_runtime_p01 as runtime

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.paths import PathResult
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

COMMAND = "display lldp neighbor"
AUTHORIZED = ("SW1", "SW2", "SW3")
CAPTURES = {
    "SW1": "Local port  Remote system  Remote port\nGi0/1       SW2            Gi0/1\n",
    "SW2": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW1            Gi0/1\nGi0/2       SW3            Gi0/1\n"),
    "SW3": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW2            Gi0/2\nGi0/2       NEARBY-SW4     unknown\n"),
}


async def test_scoping_follows_material_beyond_initial_seed(tmp_path, monkeypatch):
    """Consume reciprocal reports, deny an unauthorized read, then hand off the graph."""
    physical = []

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 1, "device_count": 4,
                        "devices": [*AUTHORIZED, "SW4"]}
            else:
                device = payload["device_name"]
                physical.append(device)
                assert payload["command"] == COMMAND
                body = {"status": "success", "device_name": device,
                        "command_executed": COMMAND, "result": CAPTURES[device]}
            return HTTPReply(200, json.dumps(body).encode())

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {device: (COMMAND,) for device in (*AUTHORIZED, "SW4")},
    ))
    windows = {}
    trace = []
    refs = {}
    exchange = []
    gda_calls = 0

    def read(device):
        return {"device": device, "command": COMMAND, "purpose": "Read local LLDP reports."}

    def endpoint(device, name):
        return {"object_type": "INTERFACE", "identity": {"device": device, "name": name}}

    def iface(device, name):
        return {"ref": f"{device}-{name.replace('/', '_')}", **endpoint(device, name),
                "basis_refs": [windows[device]["observation_id"]]}

    def link(ref, left, right):
        return {
            "ref": ref, "relation_type": "PHYSICAL_LINK",
            "source": "-".join(left).replace("/", "_"),
            "target": "-".join(right).replace("/", "_"),
            "basis_refs": [
                f"receipt:{windows[device]['receipt_id']}" for device, _ in (left, right)
            ],
        }

    def provider(request):
        nonlocal gda_calls
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            assert messages[0]["content"].startswith("# Task Interpretation")
            return runtime.completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "SW1 sporadic link",
                                       "object_hints": ["SW1"]}]},
                "seed_hints": ["SW1", "SW4"],
            })
        payload = json.loads(messages[-1]["content"])
        context = payload["context_pack"]
        if messages[0]["content"].startswith("# General Diagnosis Agent"):
            gda_calls += 1
            if gda_calls == 1:
                report = context["scoping_result"]
                assert report["outcome"] == "ANSWERED"
                assert report["stop_reason"] == "RETURN_RESULT"
                assert {refs["upstream"], refs["downstream"]} <= set(report["topology_refs"])
                assert {row["id"] for row in context["topology"]["edges"]} == {
                    refs["upstream"], refs["downstream"],
                }
                assert report["lead_refs"]
                return runtime.tools_reply("inspect_evidence", {"request": {
                    "operation": "inspect", "ref": windows["SW1"]["observation_id"],
                }})
            assert gda_calls == 2
            [delivered] = [
                row for row in payload["evidence_working_set"] if row["device"] == "SW1"
            ]
            assert delivered["text"] == CAPTURES["SW1"]
            assert delivered["receipt_id"] != windows["SW1"]["receipt_id"]
            return runtime.tools_reply(
                "abstain", {"reason": "Scoping supplied structural context."},
            )
        assert messages[0]["content"].startswith("# Scoping Agent")
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        trace.append(payload)
        step = len(trace)
        authority = context["authorized_investigation"]
        assert set(authority["network_read_operations_by_device"]) == set(AUTHORIZED)
        diagnosis_fields = {
            "finding_summary", "hypothesis_lineage", "epistemic_state", "read_feedback",
        }
        assert not diagnosis_fields & context.keys()
        for window in payload.get("evidence_working_set", []):
            assert window["text"] == CAPTURES[window["device"]]
            windows[window["device"]] = window
        if step == 1:
            assert not physical
            assert authority["footprint"] == ["SW1"]
            assert not context.get("topology", {}).get("edges")
            return runtime.tools_reply("read_cli", read("SW1"))
        if step == 2:
            assert "SW2" in windows["SW1"]["text"]
            return runtime.tools_reply("submit_topology_update", {
                "objects": [iface("SW1", "Gi0/1")],
                "leads": [{
                    "statement": "SW1 reports SW2 on Gi0/1. Check the reciprocal report.",
                    "object_refs": ["SW1-Gi0_1"],
                    "basis_refs": [windows["SW1"]["observation_id"]],
                }],
            })
        if step == 3:
            [committed] = results
            assert committed["status"] == "COMMITTED"
            refs.update(committed["refs"])
            assert physical == ["SW1"]
            return runtime.tools_reply("read_cli", read("SW2"))
        if step == 4:
            assert "SW3" in windows["SW2"]["text"]
            assert authority["footprint"] == ["SW1", "SW2"]
            return runtime.tools_reply("read_cli", read("SW3"))
        if step == 5:
            assert "NEARBY-SW4" in windows["SW3"]["text"]
            assert authority["footprint"] == list(AUTHORIZED)
            return runtime.tools_reply(
                "read_cli", read("SW4"),
                ("submit_topology_update", {
                    "objects": [{"ref": "SW1-Gi0_1", "node_ref": refs["SW1-Gi0_1"]},
                                iface("SW2", "Gi0/1"),
                                iface("SW2", "Gi0/2"), iface("SW3", "Gi0/1")],
                    "relations": [
                        link("upstream", ("SW1", "Gi0/1"), ("SW2", "Gi0/1")),
                        link("downstream", ("SW2", "Gi0/2"), ("SW3", "Gi0/1")),
                    ],
                    "leads": [{"statement": "Unconfirmed LLDP label NEARBY-SW4 at SW3 Gi0/2.",
                               "basis_refs": [windows["SW3"]["observation_id"]]}],
                }),
            )
        if step == 6:
            assert any(result.get("status") == "REJECTED" for result in results)
            [committed] = [result for result in results if result.get("status") == "COMMITTED"]
            refs.update(committed["refs"])
            return runtime.tools_reply(
                "query_topology", {"mode": "GET_NEIGHBORS", "device": "SW2"},
                ("query_topology", {"mode": "GET_RELATIONS", "relation_type": "PHYSICAL_LINK"}),
                ("query_topology", {"mode": "GET_NODE", "node_ref": refs["SW2-Gi0_1"]}),
                ("query_topology", {"mode": "FIND_PATH", "path_goal": {
                    "kind": "TOPOLOGICAL",
                    "start": endpoint("SW1", "Gi0/1"), "target": endpoint("SW2", "Gi0/1"),
                }}),
            )
        if step == 7:
            expected = {refs["upstream"], refs["downstream"]}
            assert [
                {edge["id"] for edge in row["evidence_access_feedback"]["edges"]}
                for row in results[:2]
            ] == [expected, expected]
            assert results[2]["evidence_access_feedback"]["node"]["id"] == refs["SW2-Gi0_1"]
            path = PathResult.model_validate(results[3]["evidence_access_feedback"]["path_result"])
            assert (path.completeness, path.operational_status) == ("COMPLETE", "UNVERIFIED")
            assert path.paths[0].hops[0].edge_refs == (refs["upstream"],)
            return runtime.tools_reply("return_result", {
                "summary": "Reciprocal LLDP reports corroborate the observed local chain.",
                "sufficiency": "SUFFICIENT",
            })
        raise AssertionError(f"Unexpected Scoping turn {step}")

    def capture(request):
        row = {"request": json.loads(request.content), "request_bytes": len(request.content)}
        exchange.append(row)
        try:
            response = provider(request)
        except Exception as error:
            row["fixture_error"] = repr(error)
            raise
        row["response"] = response.json()
        return response

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, capture, devices=AUTHORIZED, operations={READ_CLI},
        question="Investigate unexpected behavior at SW1.",
        excluded_fault_targets=("SW3",),
        scoping_limits=ScopingLimits(max_calls=10),
        quotas={BudgetResource.LLM_CALL: 14, BudgetResource.EVIDENCE_ACCESS: 32,
                BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    (tmp_path / "scoping-sdk-exchange.json").write_text(
        json.dumps({"exchange": exchange, "events": result.diagnosis_trace}, indent=2),
        encoding="utf-8",
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert physical == list(AUTHORIZED)
    assert gda_calls == 2
    [report] = runtime.events(result, "scoping_result")
    assert report["outcome"] == "ANSWERED", report
    assert report["budget_used"]["NETWORK_READ"] == 3
    assert report["budget_used"]["LLM_CALL"] == 7
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        scope = tx.scope(result.case_id)
        case = tx.get(result.case_id)
        assert scope.observation_targets == set(AUTHORIZED)
        assert case.task.readable_devices == set(AUTHORIZED)
        assert "SW3" not in scope.fault_search_targets
        assert set(tx.topology(result.case_id).edges) == {refs["upstream"], refs["downstream"]}
        assert {row.device for row in tx.observations(result.case_id)} == set(AUTHORIZED)
