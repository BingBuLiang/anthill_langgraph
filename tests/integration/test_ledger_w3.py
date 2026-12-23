# Deprecated: Retained for regression testing.
"""W3 disclosures verified on final offline SDK requests and durable receipts."""

from collections import Counter

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_diagnostic_ledger import COMMAND, actions, handoff, item, rows, scenario, topology, update
from test_ledger_w2 import claim, hypothesis, record, request
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.history import delivery_receipt, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("budget", [70_000, 42_000, 41_000, 38_000, 36_280, 31_000])
async def test_long_ledger_wire_budget(tmp_path, monkeypatch, budget):
    store = SQLiteDomainStore(tmp_path / "long.db")
    limit = budget + len(AgentRoleRegistry.from_package().get(GDA).instructions.encode())
    sizes, views, turns = [], [], Counter()
    transport = httpx.MockTransport.handle_async_request

    async def capture(self, request):
        sizes.append(len(await request.aread()))
        return await transport(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)
    closed = [
        item("B", f"Completed feature {i:02}", "IRRELEVANT", note="detail " * 8)
        for i in range(40)
    ]

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            turns[SCOPING] += 1
            return {1: [topology()], 2: [query()], 3: [handoff("B", "C")]}[turns[SCOPING]]
        views.append(ctx["projection"]["diagnostic_ledger"]["DEVICE"])
        if len(views) == 1:
            return [
                update(
                    *closed,
                    item(status="IRRELEVANT", note="Outside scope"),
                    item("B", "NAT"),
                    item("B", "Routing", "UNRESOLVED", note="Return path unknown"),
                    item("B", "VPN", "INVESTIGATING"),
                )
            ]
        return [WAIT]

    await scenario(store, monkeypatch, respond, provider_options={"max_input_bytes": limit})
    assert max(sizes) <= limit
    assert len(rows(store)) == 45 and rows(store)[1]["note"] == "detail " * 8
    with store.transaction(write=False) as tx:
        blocked = [r for r in tx.diagnosis_events(CASE) if r["kind"] == "context_blocked"]
    if budget in (36_280, 31_000):
        assert len(views) == 1
        size = blocked[0]["request_bytes"]
        assert isinstance(size, int) and size > limit
        return
    assert views[1]["C"] == {"item_id": "I2", "status": "PENDING"}
    device = views[1]["B"]
    assert device["status"] == "IRRELEVANT"
    assert not blocked
    assert [r["feature"] for r in device["features"][:3]] == ["NAT", "Routing", "VPN"]
    assert [r["status"] for r in device["features"][:3]] == [
        "PENDING", "UNRESOLVED", "INVESTIGATING"
    ]
    if budget == 70_000:
        assert len(device["features"]) == 43 and device["features"][3]["note"] == "detail " * 8
    elif budget == 42_000:
        assert device["features"][3:] == [
            {"item_id": f"I{i}", "feature": r["feature"], "status": r["status"]}
            for i, r in enumerate(closed, 3)
        ]
        assert device["omitted_details"] == {"notes": 42}
    else:
        assert len(device["features"]) == 3
        assert [r["item_id"] for r in device["features"]] == ["I43", "I44", "I45"]
        assert device["omitted_features"] == {"IRRELEVANT": 40}
        assert device["omitted_details"] == {"notes": 42}


async def test_indirect_claim_index_then_inspect_and_supplement(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "indirect.db")
    turns, pins, actors = Counter(), {}, {}
    captures = {"B": {COMMAND: "upstream marker\nprivate remainder\n"}, "F": {COMMAND: "new fact"}}

    def respond(ctx):
        role, actor = ctx["capability"], ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if role == GDA:
            if n == 1:
                return [hypothesis("First path.")]
            if n == 2:
                return [request("H1"), WAIT]
            if n == 3:
                return [hypothesis("Alternative path.", pins["derived"])]
            if n == 4:
                return [request("H2"), WAIT]
            assert set(view["diagnostic_ledger"]["DEVICE"]) == {"B"}
            return [WAIT]
        assert role == HVA
        [rid] = ctx["inbound"]
        actors[rid] = actor
        if rid == "Q1":
            if n == 1:
                return [read(COMMAND, "B")]
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 3:
                return [record(claim("Marker.", name="seen"), claim("Indirect.", "local:seen"))]
            pins["derived"] = feedback[0]["result"]["claims"][1]
            return [
                ("inform", dict(receiver=GDA, references=[pins["derived"]], note="Check route.")),
                inconclusive(rid, "Path unknown."),
                WAIT,
            ]
        assert rid == "Q2"
        assert "private remainder" not in str(ctx)
        if n == 1:
            assert pins["derived"] in view["material_refs"]
            [index] = view["evidence_index"]
            assert index["consumption"] == "INDEX_ONLY" and not index["referenceable"]
            assert "E1" not in view["material_refs"] and "upstream marker" not in str(ctx)
            with store.transaction(write=False) as tx:
                assert delivery_receipt(tx, CASE, actors["Q1"], "E1")
                assert not delivery_receipt(tx, CASE, actor, "E1")
            return [
                record(claim("Unseen.")),
                record(claim("Based on the shared finding.", pins["derived"])),
                ("inspect_evidence", {"ref": index["version_ref"]}),
            ]
        if n == 2:
            assert feedback[0]["outcome"] == "EXECUTED"
            assert feedback[1]["outcome"] == "EXECUTED"
            assert feedback[2]["result"]["text"].strip() == "upstream marker"
            assert "E1" in view["material_refs"]
            return [record(claim("Confirmed marker.")), read(COMMAND, "F")]
        assert feedback[0]["outcome"] == feedback[1]["outcome"] == "EXECUTED"
        return [inconclusive(rid, "Further evidence needed."), WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, question="B cannot reach F."
    )
    assert reads == [("B", COMMAND), ("F", COMMAND)]
    assert len(actions(store, "inspect_evidence")) == 1
    assert rows(store) == [item(refs=[], note="")]
    with store.transaction(write=False) as tx:
        assert actors["Q1"] != actors["Q2"]
        assert delivery_receipt(tx, CASE, actors["Q2"], "E1")
        assert "E1" in material_delivered(tx, CASE, actors["Q2"])
        assert not tx.relations(CASE)


async def test_ledger_does_not_renew_expired_evidence(tmp_path, monkeypatch):
    from anthill.evidence import anchors

    store = SQLiteDomainStore(tmp_path / "expiry.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n == 1:
            return [read(COMMAND, "B")]
        if n == 2:
            return [RECORD_SAMPLE]
        if n == 3:
            return [update(item(refs=["E1"]))]
        view = ctx["projection"]
        device = view["diagnostic_ledger"]["DEVICE"]["B"]
        if n == 4:
            assert device["refs"] == ["E1"]
            monkeypatch.setattr(anchors, "observation_fresh", lambda *args: False)
            return [query()]
        assert device == {"item_id": "I1", "status": "PENDING", "unavailable_refs": ["E1"]}
        assert "E1" not in view["material_refs"]
        if n == 5:
            return [update(item(refs=["E1"], status="INVESTIGATED", note="Route checked"))]
        return [WAIT]

    await scenario(store, monkeypatch, respond)
    assert actions(store)[1]["reason_code"] == "REFERENCE_NOT_CURRENT_OR_DELIVERED"
    assert rows(store) == [item(refs=["E1"], note="")]


async def test_folded_ledger_update_does_not_recreate_closed_state(tmp_path, monkeypatch):
    import json

    store = SQLiteDomainStore(tmp_path / "fold.db")
    turns = Counter()

    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") == GDA and turns[GDA] == 2:
            if not ctx["projection"].get("history_index"):
                return 1900
        return 100

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return {1: [topology()], 2: [query()], 3: [handoff("B")]}[n]
        if n == 1:
            return [update(item("B", "NAT", "IRRELEVANT", note="previous")), query()]
        view = ctx["projection"]
        [feature] = view["diagnostic_ledger"]["DEVICE"]["B"]["features"]
        if n == 2:
            assert feature["note"] == "previous"
            return [update(item("B", "NAT", note="", refs=[]))]
        assert feature == {"item_id": "I2", "feature": "NAT", "status": "PENDING"}
        assert view["history_index"][0]["actions"][0]["name"] == "update_ledger"
        return [WAIT]

    await scenario(
        store, monkeypatch, respond, provider_options={"provider_input_token_count": count}
    )
    assert turns[GDA] >= 3
    assert rows(store)[1] == item("B", "NAT", refs=[], note="")
