"""Task-relative snapshots: never replay/modify the terminal Case or execute its calls."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from hashlib import sha256

import httpx
import openai
import pytest
from pydantic_core import to_json

from anthill.workbench.context_pack import build_context_pack
from anthill.evidence.topology_sources import topology_source_lookup
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.scoping_runner import _initial_handoff_refs
from anthill.topology.versions import present_topology_versions
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs, ContextPackFocus, ReadFeedback
from anthill.contracts.scoping import ScopingGoal
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.infrastructure.agent_backends.structured_openai import MAX_INPUT_BYTES
from anthill.network.capabilities import CapabilityRegistry
from anthill.topology.query import select_topology

BASE = Path(__file__).resolve().parents[2] / ".anthill/topology-p2/live-two-01"


@pytest.mark.asyncio
@pytest.mark.parametrize(("run", "first", "last"), [("one", 6, 14), ("two", 5, 13)])
async def test_authorized_historical_cuts_in_mock_http(tmp_path, run, first, last):
    folder = BASE / run
    if not (folder / "state.sqlite3").exists():
        pytest.skip("original optional Q37 P2 private research archive not installed")
    info = json.loads((folder / "summary.json").read_bytes())
    cid = info["case_id"]
    store = SQLiteDomainStore(folder / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        graph, case, inv = tx.topology(cid), tx.get(cid), tx.inventories(cid)
        obs, evidence, events = tx.observations(cid), tx.evidence(cid), tx.diagnosis_events(cid)
        _, budget = tx.budget(cid, "VERIFICATION")
    goal = ScopingGoal.model_validate(info["handoff"][0]["goal"])
    [edge] = [x for x in graph.edges.values() if getattr(x.target, "prefix", None) == "0.0.0.0/0"
              and x.target.observer == "CORE_SW_01"]
    assert edge.target.next_hop == "10.1.200.5"
    seen, reads, acquired, named = [], [], set(), set()
    matrix = []
    for event in events:
        t = event["payload"]
        if event["kind"] == "scoping_read":
            reads.append(t)
            acquired.update(t["new_topology_refs"])
        if event["kind"] != "scoping_input" or not first <= (n := t["round"]) <= last:
            seen.append(event)
            continue
        assert all(r["case_revision"] <= t["case_revision"] for r in reads)
        previous_ids = {r["observation_id"] for r in reads}
        allowed = case.task.readable_devices - case.task.denied_read_devices
        valid = lambda v: v.device.upper() in allowed and v.observation_id in previous_ids
        ledger = InMemoryEvidenceLedger()
        for record in evidence:
            if record.observation_id in previous_ids:
                ledger.append_once(record)
        epochs = ContextEpochs.model_validate(reads[-1]["epochs"])
        raw = topology_source_lookup(store, case, SimpleNamespace(case_id=cid, events=seen),
                                     epochs, allow_text=True, scan_limit=64*1024*1024,
                                     permits_observation=valid)
        selection = select_topology(topology=graph, observations=tuple(o for o in obs if valid(o)),
                                    ledger=ledger, capabilities=CapabilityRegistry(()), epochs=epochs,
                                    inventories=inv, devices=allowed, known_devices=allowed,
                                    permits=valid, raw_material=raw)
        with store.transaction(write=False) as tx:
            scope = tx.scope(cid, t["scope_revision"])
        original = json.loads((folder / "sdk" / f"{n:04}-request.json").read_bytes())["body"]
        original_current = json.loads(original["messages"][-1]["content"])
        old = original_current["context_pack"]["topology"]
        assert edge.id not in {r["id"] for r in old.get("edges", ())}
        for row in original["messages"]:
            if row["role"] == "assistant":
                for call in row.get("tool_calls", ()):
                    f = call["function"]
                    if f["name"] == "explore":
                        args = json.loads(f["arguments"])
                        named.update(ref for key in ("relation_ref", "node_ref")
                                     if (ref := args.get(key)))
            if row["role"] == "tool":
                for result in json.loads(row["content"]).get("results", ()):
                    if result.get("outcome") == "WRITTEN":
                        acquired.update(result.get("refs", ()))
        checked = ReadFeedback.model_validate({k: v for k, v in reads[-1].items()
                                              if k in ReadFeedback.model_fields})
        pack = build_context_pack(
            case=case, scope=scope, network_view=graph, ledger=ledger,
            capabilities=CapabilityRegistry(()), budget=budget, budget_stage="VERIFICATION",
            relation_projection=selection, observations=tuple(o for o in obs if valid(o)),
            epochs=epochs, read_feedback=checked, research_topology=True,
            acquired_topology=acquired, scoped_operations=frozenset(),
            focus=ContextPackFocus(object_hints=goal.boundary_devices, topology_refs=tuple(named)),
        )
        new = DiagnosisContextProjector.scoping_model_input(pack)["topology"]
        present_topology_versions(new, selection.citation_basis())
        # Isolate edge selection: leave all other actual historic HTTP fields,
        # incl historic node versions, evidence allocations and native history, unchanged.
        replacement = {**old, "edges": new["edges"], "omitted_edges": new.get("omitted_edges", 0)}
        original_current["context_pack"]["topology"] = replacement
        candidate = {**original, "messages": [*original["messages"][:-1], {
            **original["messages"][-1], "content": json.dumps(original_current, ensure_ascii=False),
        }]}
        messages = candidate["messages"]
        actual = []
        def capture(req):
            assert req.url.host == "fixture.invalid"
            actual.append(req.content)
            return httpx.Response(200, json={"id":"mock","object":"chat.completion","created":0,
                                             "model":original["model"], "choices":[]})
        known = {"model", "messages", "tools", "tool_choice", "temperature", "max_tokens", "stream"}
        async with openai.AsyncOpenAI(api_key="fixture", base_url="https://fixture.invalid/v1", max_retries=0,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(capture), trust_env=False)) as sdk:
            await sdk.chat.completions.create(**{k:v for k,v in candidate.items() if k in known},
                                              extra_body={k:v for k,v in candidate.items() if k not in known})
        [wire] = actual
        assert json.loads(wire) == candidate
        assert (len(to_json(messages[1:])) + len(messages[0]["content"].encode()) +
                len(json.dumps(candidate["tools"], separators=(",", ":")).encode())) <= MAX_INPUT_BYTES
        final = json.loads(json.loads(wire)["messages"][-1]["content"])["context_pack"]["topology"]
        [row] = [x for x in final["edges"] if x["id"] == edge.id]
        assert row["relation_type"] == "ROUTE_NEXT_HOP" and row["resolution"] == "UNRESOLVED"
        assert row["basis"] == "REPORTED" and row["version_ref"].startswith(edge.id + "@")
        assert row["target_object"]["prefix"] == "0.0.0.0/0"
        assert row["target_object"]["routing_context"] == "default"
        assert row["target_object"]["next_hop"] == "10.1.200.5"
        assert row["source_captures"] and set(row["source_captures"]) <= previous_ids
        matrix.append(dict(round=n, rank=final["edges"].index(row)+1,
                           before=len(old.get("edges", ())), after=len(final["edges"]),
                           omitted=final.get("omitted_edges",0), bytes=len(wire), sha256=sha256(wire).hexdigest()))
        (tmp_path/f"{run}-{n:02}-cut-counterfactual.json").write_bytes(wire)
        seen.append(event)
    assert len(matrix) == 9
    current = selection.citation_basis().keys()
    covered = _initial_handoff_refs(graph, acquired | set(topo["id"] for topo in old["nodes"]),
                                    current, goal, scope.observation_targets, set(), set(),
                                    task_edges=pack.topology.edges, focus_nodes=(), research=True)
    assert edge.id in covered and set(edge.node_refs) <= set(covered)
    (tmp_path / f"{run}-matrix.json").write_text(json.dumps({"rows":matrix, "handoff_refs":covered}, indent=2))
