"""Native receipts across topology changes, using the offline SDK transport."""

import json

import pytest

from anthill.context import history
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_ca_a_structural_discovery import query
from test_runtime_evaluation import CASE, WAIT
from test_structural_assertions_k4 import archive_raw, restore, structural_case


SOURCE = {"sources": ["task:question"], "basis": "unresolved", "note": "Check this link."}


def record(nodes, links=()):
    return "record_topology", {
        **SOURCE,
        "nodes": [{"id": key, "type": "device", "properties": {"role": "unknown"}} for key in nodes],
        "relations": [{"source": a, "relation": "connected_to", "target": b} for a, b in links],
    }


def queries(wire):
    found = []
    for m in wire["messages"]:
        if m["role"] == "assistant":
            ids = {c["id"] for c in m.get("tool_calls", ())
                   if c["function"]["name"] == "query_topology"}
        elif m["role"] == "tool" and m["tool_call_id"] in ids:
            found.append(m)
    return found


async def test_successive_edits_preserve_selected_queries(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "edits.db")
    wires = []
    steps = [
        query(), record(["A", "B"], [("A", "B")]), query(), record(["C"]),
        query(limit=2),
        ("correct_topology", {"corrections": [
            {**SOURCE, "action": "replace_property", "node_id": "A", "property": "role",
             "value": "router"},
        ]}),
        ("correct_topology", {"corrections": [
            {"action": "retract", "relation_id": "e1", "reason": "Attachment withdrawn."},
            {"action": "retract", "node_id": "B", "reason": "Attachment withdrawn."},
        ]}),
    ]

    def respond(ctx):
        return [steps[len(wires) - 1] if len(wires) <= len(steps) else WAIT]

    await structural_case(store, monkeypatch, respond, submitted=wires)
    assert len(wires) >= 8
    first, = queries(wires[1])
    assert json.loads(first["content"])["components"] == []
    third = queries(wires[3])[-1]
    fifth = queries(wires[5])[-1]
    assert json.loads(fifth["content"])["truncated"] is True
    # H retains four completed turns. Check both sides of each window boundary.
    assert queries(wires[4]) == [first, third]
    assert queries(wires[5]) == queries(wires[6]) == [third, fifth]
    assert queries(wires[7]) == [fifth]
    with store.transaction(write=False) as tx:
        graph = tx.topology(CASE)
        assert graph.nodes["A"].properties["role"][0].value == "router"
        assert graph.nodes["B"].retracted and graph.edges["e1"].retracted


async def test_sdk_history_does_not_regrant_replaced_link(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "link.db")
    wires = []
    steps = [
        [record(["R1", "R2"], [("R1", "R2")])],
        [query()],
        [("correct_topology", {"corrections": [
            {"action": "retract", "relation_id": "e1", "reason": "Indirect link."},
        ]}),
         record(["S1"], [("R1", "S1"), ("S1", "R2")])],
    ]

    def respond(ctx):
        return steps[len(wires) - 1] if len(wires) <= len(steps) else [WAIT]

    await structural_case(store, monkeypatch, respond, submitted=wires)
    old, = queries(wires[2])
    assert queries(wires[3]) == [old]
    first = json.loads(old["content"])["components"][0]["members"][0]
    assert first["neighbors"]["connected_to"][0]["edge"] == "e1"
    view = json.loads(wires[3]["messages"][-1]["content"])["projection"]
    members = [m for c in view["topology"]["components"] for m in c["members"]]
    assert sorted((m["id"], n["peer"], n["at"]) for m in members
                  for n in m["neighbors"]["connected_to"]) == [
        ("R1", "S1", "source"), ("R2", "S1", "target"),
        ("S1", "R1", "target"), ("S1", "R2", "source"),
    ]
    assert [row["name"] for row in view["feedback"]] == ["correct_topology", "record_topology"]
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
    turns = [e["turn"] for e in journal if e["kind"] == "invoked"]
    requests = [e["payload"] for e in journal if e["kind"] == "provider_request"
                and e["payload"].get("turn") == turns[3]]
    assert turns[1] not in requests[0]["presentation"]["decision"]["receipts"]
    assert all(not any(pin.startswith("topology:") for pin in e["refs"])
               for e in journal if e["kind"] == "material_delivered" and e["turn"] == turns[3])


def test_only_version_mismatch_can_request_history_authorization():
    def unexpected(event):
        raise AssertionError(event)

    for name, result in [
        ("query_topology", None),
        ("query_topology", {}),
        ("query_topology", {"_selection_version": "broken"}),
        ("recall_context", {"_selection_version": "a" * 64}),
        ("record_topology", {"_selection_version": "a" * 64}),
    ]:
        event = {"name": name, "result": result, "outcome": "EXECUTED"}
        assert not history._feedback_current(event, None, None, CASE, {}, "A1", True,
                                             stale_query=unexpected)


def test_reject_unproven_rows_and_duplicate_entities():
    endpoint = {"id": "A", "type": "device"}
    node = {**endpoint, "supports": [SOURCE]}
    edge = {"id": "e1", "source": "A", "target": "B", "relation": "link", "supports": [SOURCE]}
    result = {"nodes": [node, {**node, "id": "B"}], "edges": [edge],
              "truncated": True, "status": "SUCCEEDED"}
    assert history._historical_topology(CASE, result) is not None
    for change in [
        {"nodes": [endpoint, result["nodes"][1]]},
        {"nodes": [*result["nodes"], node]},
        {"edges": [edge, edge]},
        {"nodes": [node]},
        {"edges": [{**edge, "unknown": "hidden"}]},
        {"extra": True},
        {"truncated": 1},
    ]:
        assert history._historical_topology(CASE, {**result, **change}) is None


async def test_unconfirmed_query_cannot_use_history_exception(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "unconfirmed.db")
    wires = []

    def respond(ctx):
        return [query(), record(["A"])] if len(wires) == 1 else [WAIT]

    await structural_case(store, monkeypatch, respond, submitted=wires)
    assert len(wires) == 1
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_events(CASE)[-1]["reason_code"] == "POLICY_DENIED"


@pytest.mark.parametrize("deny", [False, True])
async def test_source_lookup_is_lazy_and_shared_only_within_projection(tmp_path, monkeypatch, deny):
    store = SQLiteDomainStore(tmp_path / "cache.db")
    wires, batches = [], []
    original = history.source_lookup

    def count_lookup(tx, case, epochs, allow_text):
        lookup, visible = original(tx, case, epochs, allow_text and not deny)
        calls = []
        batches.append(calls)

        def check(graph):
            calls.append(lookup.cache_info().misses)
            return visible(graph)

        return lookup, check

    monkeypatch.setattr(history, "source_lookup", count_lookup)

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [restore(archive_raw(store))]
        if n == 2:
            pin = ctx["projection"]["feedback"][0]["result"]["evidence_refs"][0]
            return [("record_topology", {"sources": [pin], "basis": "observed",
                                         "nodes": [{"id": "A", "type": "device"}]})]
        if n == 3:
            return [query(), query(node="A")]
        if n == 4:
            assert not batches
            return [record(["B"])]
        return [WAIT]

    await structural_case(store, monkeypatch, respond, submitted=wires)
    if deny:
        assert len(wires) == 4 and batches == [[0]]
        with store.transaction(write=False) as tx:
            assert tx.diagnosis_events(CASE)[-1]["reason_code"] == "POLICY_DENIED"
        return
    assert len(queries(wires[4])) == 2
    assert len(batches) >= 2
    assert all(batch == [0, 1] for batch in batches)
