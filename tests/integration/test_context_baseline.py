"""Offline Case tests against the serialized SDK messages."""

import json
from collections import Counter

from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CANDIDATE, CASE, GDA, HVA, WAIT, inconclusive
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_fold_repeat_restore_and_finish_multiple_results(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "windows.db")
    wires = []
    captures = {device: {"ip addr": f"sample-{device}\n"} for device in ("EXAMPLE", "OTHER")}

    def count(messages, tools):
        # Force pressure only on the request containing both observations.
        raw = json.dumps(messages)
        return 8192 if "sample-EXAMPLE" in raw and "sample-OTHER" in raw else 100

    def respond(ctx):
        n = len(wires)
        view = ctx["projection"]
        wire = json.dumps(wires[-1])
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            assert wire.count("sample-EXAMPLE") == 1
            return [read("ip addr")]
        if n == 3:
            assert view["feedback"][0]["result"]["raw_delivery"] == "ALREADY_VISIBLE"
            assert wire.count("sample-EXAMPLE") == 1
            return [read("ip addr", "OTHER")]
        if n == 4:
            assert "sample-EXAMPLE" not in wire and wire.count("sample-OTHER") == 1
            past = json.loads(wires[-1]["messages"][2]["content"])["result"]
            return [("read_observation", past["restore"])]
        if n == 5:
            result = view["feedback"][0]["result"]
            assert result["text"] == "sample-EXAMPLE\n" and result["reused"]
            assert not {"request", "physical_reads", "raw_delivery"} & result.keys()
            assert wire.count("sample-EXAMPLE") == 1 and "sample-OTHER" not in wire
        if n in (5, 6):
            return [("save_diagnosis", {
                "kind": "PARTIAL", "summary": f"Observed sample {n - 4}.",
                "sources": [f"E{n - 4}"], "unresolved": ["Cause remains unknown."],
            })]
        if n == 7:
            return [query()]
        assert n == 8
        ids = [r["result_ref"] for r in view["submitted_results"]]
        assert ids == ["R1", "R2"] and "diagnostic_coverage" not in view
        return [("finish", {"results": ids, "note": "Two partial findings."})]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert reads == [(device, "ip addr") for device in captures]
    assert [r.result_id for r in result.diagnosis_result.results] == ["R1", "R2"]


async def test_message_focus_survives_followup_without_raw_receipts(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "focus.db")
    turns, wires = Counter(), []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        if role == SCOPING:
            if n == 1:
                return [read("ip addr")]
            if n == 2:
                return [record_nodes(["E1"], interface("N"))]
            if n == 3:
                return [query(node="N")]
            assert n == 4
            return [("inform", {"receiver": GDA, "note": "Inspect attachment."}),
                    ("handoff", {"receiver": GDA, "references": ["N"]}), WAIT]
        wire = json.dumps(wires[-1])
        assert "private-stdout" not in wire
        [node] = view["topology"]["nodes"]
        assert node["supports"][0]["sources"] == ["E1"]
        [locator] = view["evidence_index"]
        assert locator["version_ref"] == "E1" and locator["observation_id"] == "O1"
        assert "E1" not in view["material_refs"]
        if role == HVA:
            assert view["cognition"]["nodes"][0]["communication_id"] == "H1"
            if n == 1:
                return [query()]
            assert n == 2
            return [inconclusive(ctx["inbound"][0], "Attachment uncertain."), WAIT]
        assert "Inspect attachment." in wire
        if n == 1:
            return [CANDIDATE]
        if n == 2:
            return [("request", {"receiver": HVA, "hypothesis": "H1", "targets": ["N"]}), WAIT]
        if n == 3:
            assert ctx["events"][0]["message"]["primitive"] == "REPORT"
            return [query()]
        assert "Attachment uncertain." in wire
        assert view["diagnostic_hypotheses"][0]["reports"][0]["verdict"] == "UNDETERMINED"
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "private-stdout\n"}},
                       root=SCOPING, submitted=wires)
    assert turns[GDA] >= 4 and turns[HVA] == 2
    with store.transaction(write=False) as tx:
        for actor in (GDA, HVA):
            assert "E1" not in material_delivered(tx, CASE, actor)


async def test_empty_and_denied_reads_leave_the_next_batch_usable(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")
    wires = []

    def respond(ctx):
        feedback = ctx["projection"]["feedback"]
        if len(wires) == 1:
            return [read("ip addr", "OUTSIDE"), read("ip addr")]
        if len(wires) == 2:
            denied, empty = feedback
            assert denied["outcome"] == "REJECTED"
            assert empty["result"]["cli_status"] == "EMPTY_OUTPUT"
            assert not ctx["projection"]["material_refs"]
            return [read("ip route")]
        if len(wires) == 3:
            assert feedback[0]["result"]["text"] == "route sample\n"
            messages = wires[-1]["messages"]
            assert [m["role"] for m in messages[1:-1]] == [
                "assistant", "tool", "tool", "assistant", "tool",
            ]
        return [WAIT]

    captures = {"EXAMPLE": {"ip addr": "", "ip route": "route sample\n"}}
    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert len(wires) >= 3 and reads == [("EXAMPLE", "ip addr"), ("EXAMPLE", "ip route")]
