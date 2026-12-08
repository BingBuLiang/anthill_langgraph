"""P3 Scoping investigation through the production SDK and SQLite paths."""

import json
from argparse import Namespace
from pathlib import Path

import httpx
import openai
import pytest
import test_runtime_p01 as runtime

from gda_fixtures import sdk_feedback

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG, CTBenchEnvironment
from scripts.run_ctbench import _diagnose

COMMAND = "display lldp neighbor"
AUTHORIZED = ("SW1", "SW2", "SW3")
CAPTURES = {
    "SW1": "Local port  Remote system  Remote port\nGi0/1       SW2            Gi0/1\n",
    "SW2": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW1            Gi0/1\nGi0/2       SW3            Gi0/1\n"),
    "SW3": ("Local port  Remote system  Remote port\n"
            "Gi0/1       SW2            Gi0/2\nGi0/2       NEARBY-SW4     unknown\n"),
}


@pytest.mark.parametrize("reuse", [False, True])
async def test_scoping_repeated_query_tracks_material_and_stops(tmp_path, monkeypatch, record_property, reuse):
    root = Path(__file__).resolve().parents[2]
    device = "CORE_SW_01"
    case = CTBenchCase.load(root / "CTBench_question/q1_full_question_information.json")
    config = (root / "tests/fixtures/run03_vlanif120.stdout").read_text().replace("}\n", "#\n")
    query = {"mode": "GET_DEPENDENCIES", "device": device}
    rounds = []
    backend = []
    topology = EvidenceAccess._topology

    def count_topology(access, *args):
        backend.append(access.actor)
        return topology(access, *args)

    async def archive_request(_, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {"status": "success", "question_id": 1, "device_count": 1, "devices": [device]}
        else:
            assert payload["device_name"] == device and payload["command"] == CONFIG_CAPTURE
            body = {"status": "success", "device_name": device, "command_executed": CONFIG_CAPTURE,
                    "result": config}
        return HTTPReply(200, json.dumps(body).encode())

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content={"goal": {"symptoms": [{
                "symptom_id": "scene", "description": "Investigate the local configuration",
                "object_hints": [device],
            }]}, "seed_hints": [device]})
        tools = {row["function"]["name"] for row in wire["tools"]}
        rounds.append([row.get("evidence_access_feedback") for row in sdk_feedback(wire["messages"]).values()])
        if tools == {"handoff"}:
            return runtime.tools_reply("handoff", {"summary": "Collected the local interface configuration."})
        if len(rounds) == 1:
            return runtime.tools_reply("explore", query, ("learn", {"unknown_field": True}))
        if len(rounds) == 3:
            return runtime.tools_reply("observe", {"device": device, "command": SCOPED_CONFIG,
                                                   "purpose": "Compare the interface with the visible dependencies."})
        return runtime.tools_reply("explore", query)

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    monkeypatch.setattr(CTBenchClient, "request", archive_request)
    monkeypatch.setattr(EvidenceAccess, "_topology", count_topology)
    if not reuse:
        monkeypatch.setattr(EvidenceAccess, "_reused_query", lambda *_: None)
    environment = CTBenchEnvironment(CTBenchClient("http://127.0.0.1:8030"),
                                     command_catalog={device: (SCOPED_CONFIG,)})
    store = SQLiteDomainStore(tmp_path / "scoping.sqlite3")
    result = await _diagnose(
        Namespace(model="fixture"), case, store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        environment, "case:scoping-reuse:", scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=9, case_reserve=()),
    )
    events = result.diagnosis_trace
    queries = [event["payload"] for event in events if event["kind"] == "evidence_access"
               and event["payload"]["operation"] == "query_topology"]
    record_property("query_outcomes", json.dumps([
        [row["status"], row["backend_executed"], row["usage"]] for row in queries
    ]))
    record_property("topology_backend_calls", len(backend))
    assert len(queries) >= 4 and all(row["usage"] == {"EVIDENCE_ACCESS": 1} for row in queries)
    assert [row["backend_executed"] for row in queries[:3]] == [True, not reuse, True]
    assert any(row and row.get("edges") for batch in rounds for row in batch if row)
    assert any(row and row.get("new_knowledge") is False for batch in rounds for row in batch if row)
    progress = [event["payload"] for event in events if event["kind"] == "scoping_turn"
                and "progress_effect" in event["payload"]]
    record_property("progress", json.dumps([(row["round"], row["progress_effect"], row["progress_basis"])
                                             for row in progress]))
    assert any("COMMITTED_TOPOLOGY" in row["progress_basis"] for row in progress)
    assert progress[0]["progress_effect"] == "FREEZE"
    [stop] = [event["payload"] for event in events if event["kind"] == "scoping_return_only_dispatched"]
    assert stop["trigger"] == "NO_PROGRESS"
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        record_property("budget", json.dumps(budget.used))

