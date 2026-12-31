"""Shared budget and evidence selection on the actual offline SDK wire."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import GDA, HVA, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.budget import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_shared_budget_and_direct_inspection(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    wires = []

    def respond(ctx):
        n = len(wires)
        budget = ctx["remaining_budget"]
        assert budget["LLM_CALL"] == 11 - n
        assert budget["NETWORK_READ"] == int(n == 1)
        assert budget["LLM_TOKEN"] is None
        assert wires[-1]["max_tokens"] == 6000
        view = ctx["projection"]
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})]
        if n == 3:
            return [record_nodes(["E1"], interface("N"))]
        if n == 4:
            return [("handoff", {"receiver": GDA, "references": ["N"]})]
        if n == 5:
            assert ctx["capability"] == GDA
            assert view["observation_summary"] == {
                "EXAMPLE": [{"observation_id": "O1", "command": "ip addr", "total_lines": 1}]
            }
            [locator] = view["evidence_index"]
            assert locator["version_ref"] == "E1" and locator["consumption"] == "INDEX_ONLY"
            assert locator["referenceable"] and "N up" not in json.dumps(wires[-1])
            return [("inspect_evidence", {"ref": ref}) for ref in ("E1", "E999")]
        if n == 6:
            known, unknown = view["feedback"]
            assert known["result"]["text"] == "N up\n"
            assert unknown["outcome"] == "REJECTED" and "O1" not in str(unknown)
            assert json.dumps(wires[-1]).count("N up") == 1
            assert "E1" in view["material_refs"] and view["evidence_index"][0]["referenceable"]
            return [("record_hypotheses", {"hypotheses": [{"mechanism": "A link may fail."}]})]
        if n == 7:
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        if n == 8:
            assert ctx["capability"] == HVA and not view["observation_summary"]
            return [("inspect_evidence", {"ref": "E1"})]
        if n == 9:
            [inspection] = view["feedback"]
            assert inspection["result"]["text"] == "N up\n"
            return [inconclusive(ctx["inbound"][0], "Insufficient data."), WAIT]
        assert n == 10 and ctx["capability"] == GDA
        assert ctx["events"][0]["message"]["primitive"] == "REPORT"
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "N up\n"}},
        root=SCOPING, submitted=wires, quotas={Budget.LLM_CALL: 10, Budget.NETWORK_READ: 1},
    )
    assert len(wires) == 10 and reads == [("EXAMPLE", "ip addr")]


async def test_q1_handoff_select_by_command_and_diagnose(tmp_path, monkeypatch):
    root = Path(".anthill/ctbench/20261216-034324-Q1")
    if not root.is_dir():
        pytest.skip("Private Q1 archive unavailable")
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
    wires = []

    def respond(ctx):
        n = len(wires)
        assert ctx["remaining_budget"]["LLM_CALL"] == 31 - n
        # Replay the old topology actions after explicit selections in original O order.
        if n in (4, 15):
            chosen = range(1, 4) if n == 4 else range(4, 15)
            return [("record_evidence", {"observation_id": f"O{i}", "line_ranges": [[
                1, len(captures[rows[i-1]["device"]][rows[i-1]["request"]["command"]].splitlines())
            ]]}) for i in chosen]
        n -= int(n > 4) + int(n > 15)
        if n <= 21:
            if n == 20:
                assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
            body = json.loads((root / f"sdk/{n:04}-response.json").read_text())["body"]
            return [(fn["name"], json.loads(fn["arguments"]))
                    for call in body["choices"][0]["message"]["tool_calls"]
                    if (fn := call["function"])]
        view = ctx["projection"]
        if n == 22:
            index = {r["observation_id"]: (device, r["command"])
                     for device, group in view["observation_summary"].items() for r in group}
            assert index == {r["observation_id"]: (r["device"], r["request"]["command"])
                             for r in rows}
            assert "Vlanif120" in view["feedback"][1]["result"]["text"]
            assert "E1" in view["material_refs"]
            return [
                ("record_hypotheses", {"hypotheses": [{"mechanism": "Advertisements may be lost.", "sources": ["E1"]}]}),
            ]
        if n == 23:
            assert all(e["outcome"] == "EXECUTED" for e in view["feedback"])
            assert view["feedback"][0]["result"]["relations_added"] == 1
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        if n == 24:
            assert ctx["capability"] == HVA
            assert [b["material_ref"] for b in view["evidence_bodies"]] == ["E1"]
            assert "Vlanif120" in view["evidence_bodies"][0]["text"]
            return [inconclusive(ctx["inbound"][0], "Peer reception is unknown."), WAIT]
        if n == 25:
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
            assert "E1" in view["material_refs"]
            return [("save_diagnosis", {"kind": "PARTIAL", "summary": "Local Master.",
                                        "sources": ["E1"], "unresolved": ["Peer reception."]})]
        if n == 26:
            assert view["feedback"][0]["result"] == "R1"
        else:
            assert n == 27 and view["feedback"][0]["reason_code"] == "COVERAGE_REVIEW"
            assert ctx["events"][0]["system"]["open_items"]
        return [("finish_diagnosis", {"results": ["R1"]})]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, submitted=wires,
        question=json.loads((root / "public_question.json").read_text())["question"],
        quotas={Budget.LLM_CALL: 30, Budget.NETWORK_READ: 30},
    )
    assert len(reads) == len(rows) and len(wires) == 29
    assert result.diagnosis_result.results[0].result_id == "R1"


async def test_cli_and_restored_windows_share_capture_metadata(tmp_path, monkeypatch):
    from test_runtime_evaluation import CASE

    store = SQLiteDomainStore(tmp_path / "windows.db")
    log = "entry\n" * 2000
    captures = {"display vrrp": "State: Master\n", "display logbuffer": log,
                "display current-configuration": "sysname EXAMPLE\nreturn\n"}
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            return [read(command) for command in captures]
        if len(wires) == 2:
            return [("read_observation", {"purpose": "Verify output.", "observation": "O2", "byte_range": [9000, 9012]})]
        if len(wires) == 3:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["text"] == log[9000:9012] and result["lines_read"] == [1501, 1502]
            with store.transaction(write=False) as tx:
                assert not tx.spans(CASE)
            return [("record_evidence", {"observation_id": oid, "line_ranges": [lines]})
                    for oid, lines in [("O1", [1, 1]), ("O2", [1, 2]), ("O3", [1, 2]),
                                       ("O2", result["lines_read"])]]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": captures},
                       submitted=wires, quotas={Budget.LLM_CALL: 4, Budget.NETWORK_READ: 3})
    with store.transaction(write=False) as tx:
        state, first, config, later = reversed(tx.spans(CASE, limit=-1))
        assert state.origin == "OBSERVED_STATE" and state.coverage.completeness == "UNKNOWN"
        assert state.capture_complete and state.command == "display vrrp"
        assert config.origin == "EXPLICIT_CONFIG" and config.coverage.completeness == "COMPLETE"
        assert first.captured_bytes == later.captured_bytes == len(log)
        assert first.end_byte < later.start_byte == 9000
        assert first.version == later.version == tx.observation(CASE, "O2").version
        for span in (state, first, config, later):
            source = tx.observation(CASE, span.observation_id)
            assert span.version == source.version
            assert (span.initiator, span.executor, span.task_ref) == (
                source.initiator, source.executor, source.task_ref
            )
            assert span.coverage.negative_proof == "OPEN_WORLD"
