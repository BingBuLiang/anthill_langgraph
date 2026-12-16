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
            assert len(graph["nodes"]) == len(graph["edges"]) == 8
        if 14 <= n <= 18:
            feedback = ctx["projection"]["feedback"]
            assert len(feedback) == 2
            for item in feedback:
                result = item["result"]
                assert result["reused"] and result["physical_reads"] == 0
                if result["raw_delivery"] == "ATTACHED":
                    assert result["observation_id"] in {"O1", "O2", "O3"}
                    assert result["text"]
                else:
                    assert result["raw_delivery"] == "ALREADY_VISIBLE"
                    assert "No new" in result["guidance"]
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
    assert [p.split("@")[0] for p in message["references"]] == [
        f"topology:edge:{ref}" for ref in expected
    ]
    graph = wires[20]["projection"]["topology"]
    assert len(graph["nodes"]) == (8 if last == 19 else 2)
    assert [row["id"] for row in graph["edges"]] == expected
    with store.transaction(write=False) as tx:
        assert not any(p.startswith("topology:") for p in material_delivered(tx, CASE, SCOPING))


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
    assert [p.split("@")[0] for p in pins] == (["topology:node:N"] if valid else [])
    with store.transaction(write=False) as tx:
        [action] = [e for e in tx.diagnosis_events(CASE)
                    if e.get("name") == "handoff" and e["outcome"] == "ACCEPTED"]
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
