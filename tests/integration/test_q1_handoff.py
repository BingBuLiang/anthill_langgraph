"""Offline SDK replay of the Q1 overview-only Scoping handoff."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import RECORD_SAMPLE
from test_runtime_evaluation import CASE, GDA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("last", [19, 20])
async def test_archived_overview_handoff(tmp_path, monkeypatch, last):
    root = Path(".anthill/ctbench/20261216-031832-Q1")
    if not root.is_dir():
        pytest.skip("Private Q1 archive unavailable")

    def actions(n):
        body = json.loads((root / f"sdk/{n:04}-response.json").read_text())["body"]
        return [(fn["name"], json.loads(fn["arguments"]))
                for call in body["choices"][0]["message"]["tool_calls"]
                if (fn := call["function"])]

    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as db:
        rows = [json.loads(v) for v, in db.execute("SELECT payload FROM observations")]
    raw = RawOutputStore(root / "state.sqlite3.raw_outputs", rows[0]["case_id"])
    captures = {}
    for row in rows:
        request = row["request"]
        stream = next(r for r in row["raw_output_refs"] if r["stream"] == "stdout")
        captures.setdefault(request["device"], {})[request["command"]] = raw.read_capture(
            stream["digest"], stream["captured_bytes"], account=lambda _: None,
        ).decode()
    store = SQLiteDomainStore(tmp_path / "q1.db")
    menus = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) == 4:
            return [("record_evidence", {
                "observation_id": row["observation_id"],
                "line_ranges": [[1, len(captures[row["device"]][row["request"]["command"]].splitlines())]],
            }) for row in rows[:3]]
        n = len(menus) - int(len(menus) > 4)
        if n == 5:
            graph = ctx["projection"]["topology"]
            members = [m for c in graph["components"] for m in c["members"]]
            edges = [n["edge"] for m in members for entries in m["neighbors"].values()
                     for n in entries if n["at"] != "target"]
            assert len(members) == len(edges) == len(set(edges)) == 8
        if 14 <= n <= 18:
            feedback = ctx["projection"]["feedback"]
            assert len(feedback) == 2
            for item in feedback:
                result = item["result"]
                assert result["reused"] and "physical_reads" not in result
                assert "raw_delivery" not in result
                assert result["observation_id"] in {row["observation_id"] for row in rows}
                assert result["text"]
        if n in (16, 17):
            assert ctx["stall_feedback"]["idle_rounds"] == n - 13
            assert "read_cli" in menus[-1]
        if n >= 18:
            assert menus[-1] == {"handoff"}
            assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
        assert n <= 19
        return actions(last if n == 19 else n)

    _, wires, reads = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, menus=menus,
        question="Destination 192.0.2.10 is unreachable from CORE_SW_01.",
    )
    assert len(reads) == len(rows)
    assert wires[20]["capability"] == GDA
    message = wires[20]["events"][0]["message"]
    expected = actions(last)[0][1]["references"]
    assert message["references"] == expected
    assert set(expected) <= set(wires[20]["projection"]["material_refs"])
    assert "topology:edge:" not in str(wires[20])
    graph = wires[20]["projection"]["topology"]
    members = [m for c in graph["components"] for m in c["members"]]
    assert len(members) == (8 if last == 19 else 2)
    edges = [n["edge"] for m in members for group in m["neighbors"].values()
             for n in group if n["at"] != "target"]
    assert sorted(edges) == sorted(expected)
    with store.transaction(write=False) as tx:
        assert not any(p.startswith("topology:") for p in material_delivered(tx, CASE, "A1"))


@pytest.mark.parametrize("valid", [True, False])
async def test_filter_handoff_references(tmp_path, monkeypatch, valid):
    store = SQLiteDomainStore(tmp_path / "filter.db")
    menus = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) == 1:
            return [read("ip addr")]
        if len(menus) == 2:
            return [RECORD_SAMPLE]
        if len(menus) == 3:
            return [record_nodes(["E1"], interface("N"), interface("other"))]
        refs = ["missing", "topology:node:N@obsolete"]
        if valid:
            refs.insert(1, "N")
        if len(menus) == 5:
            assert not valid and ctx["handoff"]["reason_code"] == "HANDOFF_REJECTED"
            [error] = ctx["projection"]["feedback"]
            assert error["reason_code"] == "REFERENCE_DENIED"
            assert "missing" in str(error["detail"])
        assert len(menus) <= 5
        return [("handoff", {"receiver": GDA, "references": refs})]

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "N and other up\n"}},
        root=SCOPING, menus=menus,
    )
    received = wires[4 if valid else 5]
    assert received["capability"] == GDA
    pins = received["events"][0]["message"]["references"]
    assert pins == (["N"] if valid else [])
    with store.transaction(write=False) as tx:
        [action] = [e for e in tx.diagnosis_events(CASE)
                    if e.get("name") == "handoff" and e["outcome"] == "ACCEPTED"]
        assert action["transferred"] and "excluded" in action["guidance"]
        assert [d["invalid_refs"] for d in action["detail"]] == [
            ["missing"], ["topology:node:N@obsolete"],
        ]
        assert all(d["next_step"] for d in action["detail"])


async def test_overview_does_not_grant_inform_or_change_recipient(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "denied.db")
    menus = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        if len(menus) == 2:
            return [RECORD_SAMPLE]
        n = len(menus) - int(len(menus) > 2)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [record_nodes(["E1"], interface("N"))]
        if n == 3:
            return [("inform", {"receiver": GDA, "references": ["N"]}), WAIT]
        assert "handoff" in ctx
        if n == 4:
            assert ctx["projection"]["feedback"][0]["reason_code"] == "REFERENCE_DENIED"
            return [("handoff", {"receiver": "HVA", "references": ["N"]})]
        assert n == 5
        assert ctx["projection"]["feedback"][0]["reason_code"] == "POLICY_DENIED"
        return [("handoff", {"receiver": GDA, "references": ["N"]})]

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "N up\n"}},
        root=SCOPING, menus=menus,
    )
    assert wires[6]["capability"] == GDA
    assert len(wires[6]["events"][0]["message"]["references"]) == 1


def test_short_id_requires_unique_identity_and_confirmed_version():
    from types import SimpleNamespace

    from anthill.contracts.references import ReferenceIssue
    from anthill.host.policy import bind_topology

    old = "topology:edge:e1@" + "a" * 64
    current = "topology:edge:e1@" + "b" * 64
    node = "topology:node:e1@" + "c" * 64
    events = []
    tx = SimpleNamespace(
        instances=lambda case: {GDA: {"turn": "now"}},
        actor_events=lambda *args, **kwargs: enumerate(events),
    )

    def bind(*pins):
        return bind_topology(tx, CASE, GDA, "e1", set(pins))

    assert bind() is None
    assert bind(old) == old
    with pytest.raises(ReferenceIssue, match="AMBIGUOUS"):
        bind(old, current)
    events.append(dict(kind="material_delivered", turn="earlier", refs=[current]))
    with pytest.raises(ReferenceIssue, match="AMBIGUOUS"):
        bind(old, current)
    events.append(dict(kind="material_delivered", turn="now", refs=[current]))
    assert bind(old, current) == current
    with pytest.raises(ReferenceIssue, match="AMBIGUOUS"):
        bind(node, current)


async def test_topology_update_requires_current_delivery_before_sharing(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "versions.db")
    n = 0

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        nonlocal n
        n += 1
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [RECORD_SAMPLE]
        if n in (3, 5):
            return [record_nodes(["E1"], interface("N", properties={"label": str(n)}))]
        if n == 4:
            return [("query_topology", {"purpose": "Check links.", "node": "N"})]
        if n == 6:
            return [("inform", {"receiver": GDA, "references": ["N"]})]
        if n == 7:
            assert ctx["projection"]["feedback"][0]["outcome"] == "REJECTED"
            return [("query_topology", {"purpose": "Check links.", "node": "N"})]
        if n == 8:
            assert "N" in ctx["projection"]["material_refs"]
            return [("inform", {"receiver": GDA, "references": ["N"]})]
        assert n == 9 and ctx["projection"]["feedback"][0]["outcome"] == "ACCEPTED"
        return [("handoff", {"receiver": GDA, "references": ["N"]})]

    _, wires, _ = await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "N up\n"}},
                                     root=SCOPING)
    assert any(e.get("message", {}).get("references") == ["N"] for w in wires for e in w["events"])
    with store.transaction(write=False) as tx:
        pins = {p for p in material_delivered(tx, CASE, "A1") if p.startswith("topology:node:N@")}
        assert len(pins) == 2
        [received] = pins & material_delivered(tx, CASE, tx.execution(CASE)[0])
        assert tx.topology_at(CASE, received) == tx.topology(CASE).nodes["N"]
