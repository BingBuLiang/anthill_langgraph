"""Offline Case tests against the serialized SDK messages."""

import json
from collections import Counter

import pytest

from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import RECORD_SAMPLE
from test_runtime_evaluation import CANDIDATE, CASE, GDA, HVA, WAIT, inconclusive
from test_runtime_p2a import ABSTAIN, finish
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.context.history import _cli_output, segment
from anthill.context.projection import model_input
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_folded_cli_keeps_body_link_and_private_receipt():
    pin = "window:O1:0:2"
    result = {"observation_id": "O1", "material_ref": pin, "resident_body": True}
    actions = [{"name": name, "result": result} for name in ("read_observation", "read_cli")]
    body = {"material_ref": pin, "text": "ok"}
    original = {"history_index": [{"sequence": 7, "actions": actions}],
                "resident_material": [body, body]}
    visible = model_input({"events": [], "projection": original})["projection"]
    first, second = visible["history_index"][0]["actions"]
    assert first == actions[0] and first["result"]["material_ref"] == pin
    assert second["result"] == {"observation_id": "O1", "resident_body": True}
    assert visible["resident_material"] == [body, {"action": [7, 1], "text": "ok"}]
    assert original["resident_material"][1]["material_ref"] == pin
    assert actions[1]["result"]["material_ref"] == pin


async def test_repeated_first_window_guides_explicit_continuation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "continuation.db")
    wires = []
    tail = "rule name to_internet\n"
    captures = {"EXAMPLE": {"ip addr": "x" * 8191 + "\n" + tail}}

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 5:
            return [finish(ctx["projection"]["feedback"])]
        result = ctx["projection"]["feedback"][0]["result"]
        if n in (2, 3):
            assert result["output_complete"] is False
            assert "incomplete" in result["guidance"] and "read_observation" in result["guidance"]
            assert result["continuation"] == {
                "observation": "O1", "byte_range": [8192, 8192 + len(tail)],
            }
        if n == 2:
            assert "next_byte" not in result and result["truncated"] is False
            assert tail not in result["text"]
            return [read("ip addr")]
        if n == 3:
            assert "raw_delivery" not in result and result["reused"]
            assert result["text"] == "x" * 8191 + "\n" and "next_byte" not in result
            assert ctx["repetition_feedback"]["new_material"] is False
            return [("read_observation", {**result["continuation"], "purpose": "Verify output."})]
        assert n == 4
        assert result["start_byte"] == 8192 and result["text"] == tail
        return [ABSTAIN]

    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert reads == [("EXAMPLE", "ip addr")]
    descriptions = {t["function"]["name"]: t["function"]["description"] for t in wires[0]["tools"]}
    assert "first window" in descriptions["read_cli"] and "continuation" in descriptions["read_cli"]
    assert "explicit range" in descriptions["read_cli"]
    assert "first window" in descriptions["read_observation"]
    assert "continuation" in descriptions["read_observation"]
    assert "32768 bytes" in descriptions["read_observation"]
    assert "next_byte" in descriptions["read_observation"]


async def test_unrelated_stall_keeps_visible_cached_cli_body(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "unrelated.db")
    cli = [read("ip addr")]
    steps = iter([cli, *([[query()]] * 4), cli, [WAIT], [WAIT]])
    data = "route recorded\n"
    submitted = []
    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {"ip addr": data}}, submitted=submitted,
    )
    assert wires[5]["stall_feedback"]["reason_code"] == "REPEATED_NO_PROGRESS"
    assert data.strip() in json.dumps(submitted[5]["messages"])
    result = json.loads(submitted[6]["messages"][-2]["content"])["result"]
    assert result["text"] == data and result["reused"]
    assert reads == [("EXAMPLE", "ip addr")]


@pytest.mark.parametrize("first", [8192, 8191])
async def test_stalled_cli_keeps_exact_continuation(tmp_path, monkeypatch, first):
    store = SQLiteDomainStore(tmp_path / "stalled-page.db")
    submitted = []
    tail = "界tail\n"
    data = "x" * first + tail

    def respond(ctx):
        n = len(submitted)
        if n <= 5:
            return [read("ip addr")]
        if n == 6:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["raw_delivery"] == "ALREADY_VISIBLE" and "text" not in result
            assert result["output_complete"] is False
            assert result["restore"] == {"observation": "O1", "byte_range": [0, first]}
            assert result["continuation"] == {
                "observation": "O1", "byte_range": [first, len(data.encode())],
            }
            assert "read_observation" in result["guidance"]
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": "T5"})]
        if n == 7:
            recalled = ctx["projection"]["feedback"][0]["result"]["actions"][0]["result"]
            assert "text" not in recalled and not recalled["output_complete"]
            assert recalled["restore"] == {"observation": "O1", "byte_range": [0, first]}
            return [("read_observation", {**recalled["continuation"], "purpose": "Verify output."})]
        if n == 8:
            assert ctx["projection"]["feedback"][0]["result"]["text"] == tail
            assert "stall_feedback" not in ctx
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": data}},
                                     submitted=submitted)
    assert len(submitted) >= 8 and reads == [("EXAMPLE", "ip addr")]


@pytest.mark.parametrize("partial, explicit", [(True, False), (False, False), (False, True)])
async def test_stalled_cli_restores_shortened_or_evicted_window(tmp_path, monkeypatch, partial, explicit):
    store = SQLiteDomainStore(tmp_path / "stalled-restore.db")
    submitted = []
    data = "head-marker" + "x" * 4000 + "tail-marker\n"
    if explicit:
        data = data.ljust(8191, "x")
    tail = "界tail\n" if explicit else ""
    # Trim only the blocking suffix, including after a locator-only cache receipt.
    cut = 5 if partial else 6

    def count(messages, tools):
        if len(submitted) == cut - 1 and "tail-marker" in json.dumps(messages):
            return 8192
        return 100

    def respond(ctx):
        n = len(submitted)
        if n == cut:
            wire = json.dumps(submitted[-1])
            assert "tail-marker" not in wire and "head-marker" in wire
            [row] = ctx["projection"]["observation_summary"]["EXAMPLE"]
            assert row["visible_ranges"] == [[0, data.index("tail-marker") + len("tail-marker") - 1]]
            assert ctx["stall_feedback"]["reason_code"] == "REPEATED_NO_PROGRESS"
            if explicit:
                result = ctx["projection"]["feedback"][0]["result"]
                assert result["raw_delivery"] == "ALREADY_VISIBLE"
                assert "read_observation" in result["guidance"]
                assert "when requested" in ctx["repetition_feedback"]["reason"]
                return [("read_observation", {**result[key], "purpose": "Verify output."}) for key in ("restore", "continuation")]
        if n <= cut:
            return [read("ip addr")]
        if n == cut + 1:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["text"] == data
            if explicit:
                assert ctx["projection"]["feedback"][1]["result"]["text"] == tail
                assert "stall_feedback" not in ctx
            else:
                assert result["reused"]
                assert ctx["stall_feedback"]["repeated_rounds"] == cut - 1
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": data + tail}}, submitted=submitted,
        provider_options={"provider_input_token_count": count},
    )
    assert len(submitted) > cut and reads == [("EXAMPLE", "ip addr")]


def test_cli_shortened_page_restores_hidden_bytes_before_next_page():
    source = {
        "status": "SUCCEEDED", "raw_delivery": "ATTACHED", "observation_id": "O1",
        "text": "x" * 8192, "material_ref": "window:O1:0:8192", "captured_bytes": 9258,
        "start_byte": 0, "end_byte": 8192, "_next_window_end_byte": 9258,
    }
    shown = segment(source, 1000)
    _cli_output(shown, source)
    assert shown["output_complete"] is False and shown["next_byte"] == 1000
    assert shown["continuation"] == {"observation": "O1", "byte_range": [1000, 8192]}
    assert shown["after_window"] == {"observation": "O1", "byte_range": [8192, 9258]}


def test_cli_incomplete_capture_does_not_offer_missing_bytes():
    source = {
        "status": "SUCCEEDED", "raw_delivery": "ATTACHED", "text": "partial",
        "start_byte": 0, "end_byte": 7, "captured_bytes": 7, "truncated": True,
    }
    shown = source.copy()
    _cli_output(shown, source)
    assert shown["output_complete"] is False and "capture" in shown["guidance"]
    assert "continuation" not in shown


@pytest.mark.parametrize("size", [100, 8191, 8192, 8193, 9258, 104197])
async def test_cli_output_pages_on_wire(tmp_path, monkeypatch, size):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    wires = []
    data = "x" * size
    if size == 9258:
        data = "x" * 8192 + "rule name to_internet\n".ljust(1066, "y")
    if size == 104197:
        # Both the CLI and first archive page would split a UTF-8 character.
        data = "x" * 8191 + "界" + "y" * 32764 + "界" + "z" * (size - 40961)
    pages = []

    def respond(ctx):
        if len(wires) == 1:
            return [read("ip addr")]
        if pages and sum(map(len, pages)) == size:
            return [finish(ctx["projection"]["feedback"])]
        message = next(m for m in reversed(wires[-1]["messages"]) if m["role"] == "tool")
        result = json.loads(message["content"])["result"]
        if not pages:
            assert result["output_complete"] is (size <= 8192)
            fields = {"status", "cli_status", "observation_id", "captured_bytes",
                      "lines_read", "truncated", "output_complete", "text"}
            if size > 8192:
                fields.update({"guidance", "continuation"})
            assert set(result) == fields
            assert result["captured_bytes"] == size
            if size > 8192:
                delivered = len(result["text"].encode())
                assert result["guidance"] == (
                    f"Command output is incomplete. Showing {delivered} of {size} captured bytes. "
                    "Call read_observation with the continuation arguments for the next page. "
                    "Repeating read_cli does not advance the page."
                )
                assert result["continuation"]["byte_range"] == (
                    [8191, 40958] if size == 104197 else [8192, size]
                )
        else:
            assert result["start_byte"] == sum(map(len, pages))
            assert result["end_byte"] == result["start_byte"] + len(result["text"].encode())
        pages.append(result["text"].encode())
        if sum(map(len, pages)) < size:
            assert result["continuation"]["byte_range"][0] == sum(map(len, pages))
            return [("read_observation", {**result["continuation"], "purpose": "Verify output."})]
        assert "continuation" not in result
        return [ABSTAIN]

    captures = {"EXAMPLE": {"ip addr": data}}
    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert reads == [("EXAMPLE", "ip addr")]
    assert b"".join(pages) == data.encode()


async def test_cli_cache_does_not_limit_observation_window(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "sizes.db")
    wires = []
    data = "x" * 40000

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 5:
            return [finish(ctx["projection"]["feedback"])]
        result = ctx["projection"]["feedback"][0]["result"]
        if n == 2:
            assert result["text"] == data[:8192]
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [0, 8192]})]
        if n == 3:
            assert result["text"] == data[:8192] and "continuation" not in result
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"})]
        assert n == 4 and result["text"] == data[:32768]
        assert result["continuation"]["byte_range"] == [32768, len(data)]
        return [ABSTAIN]

    captures = {"EXAMPLE": {"ip addr": data}}
    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert reads == [("EXAMPLE", "ip addr")]


async def test_fold_repeat_restore_and_finish_multiple_results(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "windows.db")
    wires = []
    captures = {device: {"ip addr": f"sample-{device}\n"} for device in ("EXAMPLE", "OTHER")}

    def count(messages, tools):
        # Force pressure only on the request containing both observations.
        rows = json.loads(messages[-1]["content"])["projection"]["observation_summary"]
        return 8192 if sum("visible_ranges" in r for group in rows.values() for r in group) == 2 else 100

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
            result = view["feedback"][0]["result"]
            assert result["output_complete"] and result["text"] == "sample-EXAMPLE\n"
            assert wire.count("sample-EXAMPLE") == 1
            return [read("ip addr", "OTHER")]
        if n == 4:
            assert "sample-EXAMPLE" not in wire and wire.count("sample-OTHER") == 1
            rows = {d: r for d, group in view["observation_summary"].items() for r in group}
            assert "visible_ranges" not in rows["EXAMPLE"]
            assert rows["OTHER"]["visible_ranges"] == [[0, len("sample-OTHER\n")]]
            past = json.loads(wires[-1]["messages"][2]["content"])["result"]
            return [("read_observation", {**past["restore"], "purpose": "Verify output."})]
        if n == 5:
            result = view["feedback"][0]["result"]
            assert result["text"] == "sample-EXAMPLE\n" and result["reused"]
            assert not {"request", "physical_reads", "raw_delivery"} & result.keys()
            assert wire.count("sample-EXAMPLE") == 1 and "sample-OTHER" not in wire
            rows = {d: r for d, group in view["observation_summary"].items() for r in group}
            assert rows["EXAMPLE"]["visible_ranges"] == [[0, len("sample-EXAMPLE\n")]]
            assert "visible_ranges" not in rows["OTHER"]
            return [RECORD_SAMPLE]
        if n == 6:
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
        if n == 7:
            # Registering a span for an evicted, previously seen window does not reload it.
            assert "E1" in view["material_refs"] and "E2" not in view["material_refs"]
            assert "sample-OTHER" not in wire and wire.count("sample-EXAMPLE") == 1
            assert {r["version_ref"]: r["consumption"] for r in view["evidence_index"]} == {
                "E1": "RESIDENT", "E2": "INDEX_ONLY",
            }
            return [("inspect_evidence", {"ref": "E2"})]
        if n == 8:
            assert view["feedback"][0]["result"]["text"] == "sample-OTHER\n"
            assert "E2" in view["material_refs"] and "E1" not in view["material_refs"]
        if n in (8, 9):
            return [("save_diagnosis", {
                "kind": "PARTIAL", "summary": f"Observed sample {n - 7}.",
                "sources": [f"E{n - 7}"], "unresolved": ["Cause remains unknown."],
            })]
        if n == 10:
            return [query()]
        assert n == 11
        ids = [r["result_ref"] for r in view["submitted_results"]]
        assert ids == ["R1", "R2"] and "diagnostic_coverage" not in view
        return [("finish_diagnosis", {"results": ids, "note": "Two partial findings."})]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert reads == [(device, "ip addr") for device in captures]
    assert [r.result_id for r in result.diagnosis_result.results] == ["R1", "R2"]


async def test_message_focus_survives_followup_with_scoped_receipts(tmp_path, monkeypatch):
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
                return [RECORD_SAMPLE]
            if n == 3:
                return [record_nodes(["E1"], interface("N"))]
            if n == 4:
                return [query(node="N")]
            assert n == 5
            return [("inform", {"receiver": GDA, "note": "Inspect attachment."}),
                    ("handoff", {"receiver": GDA, "references": ["N"]}), WAIT]
        wire = json.dumps(wires[-1])
        assert "topology:node:" not in wire
        assert "N" in view["material_refs"]
        assert "private-stdout" not in wire
        [node] = [m for c in view["topology"]["components"] for m in c["members"]]
        assert node["supports"][0]["sources"] == ["E1"]
        [locator] = view["evidence_index"]
        assert locator["version_ref"] == "E1" and locator["observation_id"] == "O1"
        assert "E1" not in view["material_refs"]
        assert locator["consumption"] == "INDEX_ONLY" and not locator["referenceable"]
        if role == GDA:
            [summary] = view["observation_summary"]["EXAMPLE"]
            assert "visible_ranges" not in summary
        if role == HVA:
            assert view["cognition"]["nodes"][0]["communication_id"] == "H1"
            if n == 1:
                return [query()]
            assert n == 2
            return [inconclusive(ctx["inbound"][0], "Attachment uncertain."), WAIT]
        assert "Inspect attachment." in wire
        if n == 1:
            return [CANDIDATE, ("recall_context", {"purpose": "Recheck prior findings.", "ref": "N"})]
        if n == 2:
            recall = view["feedback"][1]["result"]
            assert recall["target"] == {"kind": "structure", "ref": "N"}
            assert recall["structure"][0]["nodes"][0]["id"] == "N"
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
        for actor, row in tx.instances(CASE).items():
            if row["capability"] == SCOPING:
                continue
            assert "E1" not in material_delivered(tx, CASE, actor)


async def test_shared_graph_beyond_assignment_without_raw_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "graph.db")
    wires, versions = [], []

    def respond(ctx):
        if len(wires) == 2:
            return [RECORD_SAMPLE]
        n = len(wires) - int(len(wires) > 2) - int(len(wires) > 7)
        view = json.loads(wires[-1]["messages"][-1]["content"])["projection"]
        graph = view["cognition"]
        nodes = {row["communication_id"]: row for row in graph["nodes"]}
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [("record_hypotheses", {"hypotheses": [
                {"mechanism": "Assigned candidate."},
                {"mechanism": "Other candidate.", "sources": ["E1"]},
            ]})]
        if n == 3:
            assert view["evidence_index"][0]["referenceable"]
            assert [edge["relation"] for edge in graph["relations"]] == ["GROUNDS"]
            versions.append(nodes["H2"]["version_ref"])
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        if ctx["capability"] == HVA:
            assert ctx["inbound"] == ["Q1"]
            assert json.dumps(wires[-1]).count("private-owner-output") == int(n > 4)
            assert ("E1" in view["material_refs"]) == (n > 4)
            assert {"H1", "H2"} <= nodes.keys()
            assert nodes["H2"]["version_ref"] == versions[0]
            assert any(r["source"]["ref"] == "E1" for r in graph["relations"])
            assert any(r["ref"] == "rel:1" and r["source"]["ref"] == "E1" for r in graph["relations"])
            assert "rel:1" in view["material_refs"]
            entry = next(e for e in view["evidence_index"] if e["version_ref"] == "E1")
            assert entry["referenceable"] is (n > 4)
            assert entry["consumption"] == ("RESIDENT" if n > 4 else "INDEX_ONLY")
            if n == 4:
                return [
                    ("record_claims", {"claims": [{"statement": "Shared source.", "sources": ["E1"]}]}),
                    ("inspect_evidence", {"ref": "E1"}),
                    ("record_claims", {"relations": [{
                        "source": "E1", "target": versions[0],
                        "relation": "SUPPORTS", "reason": "Outside this assignment.",
                    }]}),
                    read("ip route"),
                ]
            if n == 5:
                recorded, inspect, write, _ = ctx["projection"]["feedback"]
                assert recorded["reason_code"] == "EVIDENCE_CONTENT_REQUIRED"
                assert "C1" not in nodes
                assert inspect["result"]["text"] == "private-owner-output"
                assert "HYPOTHESIS_OUTSIDE_SCOPE" in str(write)
                return [
                    ("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]}),
                    ("record_claims", {"claims": [
                        {"statement": "Shared source.", "sources": ["E1"]},
                        {"statement": "Local.", "sources": ["E1"]},
                    ]}),
                ]
            assert nodes["C1"]["statement"] == "Shared source."
            if n == 6 and "C3" not in nodes:
                claim = {"statement": "Peer fact.", "sources": ["E1", "E2"]}
                return [("record_claims", {"claims": [claim]})]
            assert n == 6 and "C3" in nodes
            return [inconclusive("Q1", "Mechanism unresolved."), WAIT]
        assert "private-verifier-output" not in json.dumps(wires[-1])
        assert "E2" not in view["material_refs"]
        assert nodes["C3"]["statement"] == "Peer fact."
        assert {r["source"]["ref"] for r in graph["relations"]} == {"E1", "E2"}
        assert {e["version_ref"] for e in view["evidence_index"]} == {"E1", "E2"}
        if n == 7:
            return [("revise_hypothesis", {"ref": versions[0], "mechanism": "Revised candidate."})]
        assert nodes["H2"]["mechanism"] == "Revised candidate."
        assert versions[0] not in json.dumps(graph)
        if n == 8:
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": versions[0]})]
        if n == 10:
            return [("finish_diagnosis", {"results": ["R1"]})]
        [old] = ctx["projection"]["feedback"][0]["result"]["cognition_graph"]["nodes"]
        assert old["version_ref"] == versions[0] and old["mechanism"] == "Other candidate."
        return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Mechanism unresolved."})]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {
        "ip addr": "private-owner-output", "ip route": "private-verifier-output",
    }}, submitted=wires)
    assert len(wires) == 12
    with store.transaction(write=False) as tx:
        assert "E1" in material_delivered(tx, CASE, "A2")
        assert "E2" not in material_delivered(tx, CASE, tx.execution(CASE)[0])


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


async def test_explicit_subset_is_delivered_in_latest_sdk_reply(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "subset.db")
    wires = []
    raw = "first line\nsecond line\nthird line\n"
    request = ("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [1, 2]})

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [request]
        if n == 6:
            return [finish(ctx["projection"]["feedback"])]
        actual = json.loads(wires[-1]["messages"][-2]["content"])["result"]
        assert actual["text"] == "first line\nsecond line\n"
        assert actual["next_byte"] == 23 and "continuation" not in actual
        assert actual["lines_read"] == [1, 2] and "_redelivered" not in actual
        assert bool(actual.get("reused")) == (n > 3)
        if n > 3:
            hint = ctx["repetition_feedback"]
            assert hint["count"] == n - 2 and hint["new_material"] is False
            assert "guidance" not in hint
        return [request] if n < 5 else [ABSTAIN]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}}, submitted=wires,
    )
    assert reads == [("EXAMPLE", "ip addr")]
    with store.transaction(write=False) as tx:
        [obs] = tx.observations(CASE)
        assert obs.observation_id == "O1" and len(obs.raw_output_refs) == 1
        events = tx.diagnosis_events(CASE)
        deliveries = [e for e in events if e["kind"] == "material_delivered"]
        spans = [e["raw_spans"] for e in deliveries]
        assert sum(isinstance(pins, list) and "window:O1:0:23" in pins for pins in spans) >= 3


async def test_native_windows_and_evidence_stay_independent(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "stable.db")
    wires = []
    raw = "one\ntwo\nthree\nfour\n"
    steps = iter([
        [read("ip addr"), read("ip route")],
        [("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [1, 2]})],
        [("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [2, 3]})],
        [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 2], [2, 3]]})],
        [WAIT], [WAIT],
    ])

    measured = []

    def count(messages, tools):
        measured.append(messages)
        return 100

    await run_captures(store, monkeypatch, lambda _: next(steps),
                       {"EXAMPLE": {"ip addr": raw, "ip route": raw}}, submitted=wires,
                       provider_options={"provider_input_token_count": count})
    assert wires[4]["messages"] in measured
    expected = [("O1", 0, len(raw)), ("O2", 0, len(raw)), ("O1", 0, 8), ("O1", 4, 14)]
    for wire, length in zip(wires[1:5], [2, 3, 4, 4], strict=True):
        rows = [json.loads(m["content"])["result"] for m in wire["messages"] if m["role"] == "tool"]
        projection = json.loads(wire["messages"][-1]["content"])["projection"]
        for row, (oid, start, end) in zip(rows[:length], expected[:length], strict=True):
            if "restore" in row:
                assert row["restore"] == {"observation": oid, "byte_range": [start, end]}
            else:
                assert row["observation_id"] == oid and row["text"] == raw[start:end]
        assert [m["tool_call_id"] for m in wire["messages"] if m["role"] == "tool"] == [
            c["id"] for m in wire["messages"] for c in m.get("tool_calls", ())
        ]
        assert [r["visible_ranges"] for group in projection["observation_summary"].values() for r in group] == [
            [[0, len(raw)]], [[0, len(raw)]],
        ]
        for word in raw.splitlines():
            assert sum(row.get("text", "").splitlines().count(word)
                       for row in rows + projection.get("evidence_bodies", [])) == 2
        calls = next(m["tool_calls"] for m in wire["messages"] if m["role"] == "assistant")
        assert [json.loads(c["function"]["arguments"])["command"] for c in calls] == ["ip addr", "ip route"]
    view = json.loads(wires[4]["messages"][-1]["content"])["projection"]
    assert rows[3]["text"] == raw[4:14]
    assert [(b["observation_id"], b["byte_range"], b["text"]) for b in view["evidence_bodies"]] == [
        ("O1", [14, 19], "four\n"), ("O1", [0, 4], "one\n"),
    ]
    assert {"E1", "E2"} <= set(view["material_refs"])
    assert [(r["version_ref"], r["byte_range"], r["consumption"]) for r in view["evidence_index"]] == [
        ("E1", [0, 8], "RESIDENT"), ("E2", [4, 14], "RESIDENT"),
    ]
    assert [raw[a:b] for a, b in (r["byte_range"] for r in view["evidence_index"])] == [
        "one\ntwo\n", "two\nthree\n",
    ]
