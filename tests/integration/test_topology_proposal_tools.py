"""Exercise the topology tool proposals at the real offline SDK/Host boundary."""

import json

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.topology.proposals import CorrectTopology, RecordTopology
from anthill.topology.pool import Changes
from anthill.host.validation import compact_schema

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING, StructuralEnvironment, archive_raw, graph, restore,
)


async def test_topology_tool_feedback_correction_and_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-tools.sqlite")
    bodies, notes, calls = [], {}, {}
    left, right = "example-leaf", "example-uplink"
    relation = {"source": left, "relation": "connected_to", "target": right}

    def record(**proposal):
        return "record_topology", {"sources": [notes["pin"]], "basis": "observed", **proposal}

    def respond(ctx):
        actor = ctx["capability"]
        n = calls[actor] = calls.get(actor, 0) + 1
        projection = ctx["projection"]
        feedback = [row["result"] for row in projection["feedback"] if "result" in row]
        if actor == GDA:
            if n == 1:
                assert ctx["events"][0]["message"]["primitive"] == "HANDOFF"
                assert not projection["topology"]["components"]  # Forced empty selection.
                return [("query_topology", {"purpose": "Check links.", "node": left})]
            if n == 2:
                delivered = [json.loads(row["content"]) for row in bodies[-1]["messages"]
                             if row["role"] == "tool"]
                assert any(m["id"] == left for row in delivered
                           for c in row.get("components", ()) for m in c["members"]), delivered
            return [WAIT]
        if n == 1:
            return [restore(archive_raw(store, text="A test capture shows two connected interfaces.\n"))]
        if n == 2:
            notes["pin"] = feedback[0]["evidence_refs"][0]
            return [record(nodes=[{"id": left, "type": "interface"}], relations=[relation])]
        if n == 3:
            last, = feedback
            assert last["status"] == "PARTIAL"
            assert "versions" not in last and "Retry only" in last["guidance"]
            assert [(row["path"], row["ok"]) for row in last["changes"]] == [
                ("nodes[0]", True), ("relations[0]", False),
            ]
            assert last["nodes_changed"] == 1 and last["relations_changed"] == 0
            issue, = last["errors"]
            assert issue["path"] == "relations[0].target" and issue["code"] == "MISSING_ENDPOINT"
            assert "Retry only the failed relation" in issue["guidance"]
            return [record(nodes=[{"id": right, "type": "interface"}])]
        if n == 4:
            return [record(relations=[relation])]
        if n == 5:
            return [record(relations=[relation])]
        if n == 6:
            last, = feedback
            assert last["status"] == "UNCHANGED"
            return [("correct_topology", {"retract_nodes": [right], "reason": "Not a current interface."})]
        if n == 7:
            last, = feedback
            assert last["errors"][0]["code"] == "ACTIVE_EDGES"
            assert last["errors"][0]["relations"] == ["e1"]
            return [("correct_topology", {"retract_nodes": [right], "retract_relations": ["e1"],
                                         "reason": "The fixture marks this attachment withdrawn."})]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        last, = feedback
        assert last["status"] == "UPDATED"
        assert last["nodes_changed"] == last["relations_changed"] == 1
        return [("handoff", {"receiver": GDA, "references": []})]

    await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=StructuralEnvironment(),
        allow_model_raw_output=True, submitted=bodies,
    )
    assert calls[GDA] >= 2
    final = graph(store)
    assert not final.nodes[left].retracted and final.nodes[right].retracted and final.edges["e1"].retracted
    tools = {row["function"]["name"]: row["function"] for row in bodies[0]["tools"]}
    assert "assert_structure" not in tools
    assert {"record_topology", "correct_topology", "query_topology"} <= tools.keys()
    for name, model in (("record_topology", RecordTopology), ("correct_topology", CorrectTopology)):
        parameters = tools[name]["parameters"]
        assert parameters["properties"]["sources"]["description"] == model.model_fields["sources"].description
        schema = json.dumps(parameters)
        assert '"operations"' not in schema and "UpsertNode" not in schema
    raw = Changes.model_json_schema()
    before = json.dumps(compact_schema(raw), separators=(",", ":"))
    after = json.dumps(tools["record_topology"]["parameters"], separators=(",", ":"))
    assert len(after) < len(before)
    for body in bodies:
        assert all("_operations" not in msg.get("content", "") for msg in body["messages"]
                   if msg["role"] == "tool")
    with store.transaction(write=False) as tx:
        rows = [row for row in tx.diagnosis_events(CASE) if row.get("kind") == "action"]
    assert any(row.get("result", {}).get("_operations") for row in rows
               if row.get("name") == "correct_topology")
