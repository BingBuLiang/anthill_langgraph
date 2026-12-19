"""Replay Q1 model actions through the current Host, local gateway and SDK transport."""

import json
import sqlite3
from collections import Counter
from itertools import pairwise
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import EpistemicState


def bodies(wire):
    return [
        result for message in wire["messages"] if message["role"] == "tool"
        and isinstance(result := json.loads(message["content"]).get("result"), dict)
        and "text" in result and "material_ref" in result
    ]


def complete_captures(wire):
    """Reassemble the wire after a requested excerpt takes priority over older text."""
    pieces = {}
    sizes = {}
    for message in wire["messages"]:
        if message["role"] != "tool":
            continue
        result = json.loads(message["content"]).get("result") or {}
        if not result.get("material_ref", "").startswith("window:"):
            continue
        oid = result["observation_id"]
        if "text" in result:
            chunks = [(result["start_byte"], result["end_byte"], result["text"])]
        else:
            chunks = [(*p["byte_range"], p["text"]) for p in result.get("text_segments", [])]
        for start, end, text in chunks:
            sizes[oid] = result["captured_bytes"]
            assert len(text.encode()) == end - start
            pieces.setdefault(oid, []).append((start, end, text))
    complete = {}
    for oid, parts in pieces.items():
        ordered = sorted(parts)
        assert ordered[0][0] == 0 and ordered[-1][1] == sizes[oid]
        assert all(left[1] == right[0] for left, right in pairwise(ordered))
        complete[oid] = "".join(part[2] for part in ordered)
    return complete


async def test_q1_sdk_replay_retains_observations_and_allows_correction(tmp_path, monkeypatch):
    directory = Path(".anthill/ctbench/20261216-024958-Q1/sdk")
    if not directory.is_dir():
        pytest.skip("Local Q1 SDK archive unavailable")

    def archived(n, kind="request"):
        return json.loads((directory / f"{n:04}-{kind}.json").read_text())["body"]

    def actions(n):
        calls = archived(n, "response")["choices"][0]["message"]["tool_calls"]
        return [(fn["name"], json.loads(fn["arguments"])) for call in calls
                if (fn := call["function"])]

    samples = bodies(archived(4)) + bodies(archived(5))
    assert [r["observation_id"] for r in samples] == ["O1", "O2", "O3", "O4"]
    assert not bodies(archived(6))
    reads = actions(3) + actions(4)
    device = reads[0][1]["device"]
    # The archived SDK JSON may redact configuration bytes. Use the original
    # digest-checked captures for line and byte selectors, without opening a writer.
    archive = (directory.parent / "state.sqlite3").resolve()
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        rows = {row["observation_id"]: row for (value,) in db.execute(
            "SELECT payload FROM observations"
        ) if (row := json.loads(value))}
    outputs = RawOutputStore(directory.parent / "state.sqlite3.raw_outputs", rows["O1"]["case_id"])
    commands = {}
    for (_, args), sample in zip(reads, samples, strict=True):
        row = rows[sample["observation_id"]]
        assert row["request"]["command"] == args["command"]
        raw = next(r for r in row["raw_output_refs"] if r["stream"] == "stdout")
        commands[args["command"]] = outputs.read_capture(
            raw["digest"], raw["captured_bytes"], account=lambda _: None,
        ).decode()
    expected = dict(zip(("O1", "O2", "O3", "O4"), commands.values(), strict=True))
    # Call 9 was rejected in the archive. Supply explicitly synthetic replies.
    for _, args in actions(9):
        commands[args["command"]] = "Mock physical interface example0 up\n"
    store = SQLiteDomainStore(tmp_path / "q1.db")
    wires, turns = [], Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        wire = wires[-1]
        menu = {tool["function"]["name"] for tool in wire["tools"]}
        current = complete_captures(wire)
        assert len({r["material_ref"] for r in bodies(wire)}) == len(bodies(wire))
        if role == SCOPING:
            if n <= 4:
                return actions(n)
            assert expected.items() <= current.items()
            if n <= 7:
                return actions(n)
            if n in (8, 9):
                assert "handoff" not in ctx
                assert ctx["stall_feedback"]["remaining_corrections"] == 10 - n
                assert {"record_topology", "correct_topology", "query_topology", "read_cli"} <= menu
                return actions(n)
            if n == 10:
                assert all(r["outcome"] == "EXECUTED" for r in ctx["projection"]["feedback"])
                assert "stall_feedback" not in ctx
                return [("record_evidence", {"observation_id": ctx["projection"]["feedback"][0]["result"]["observation_id"], "line_ranges": [[1, 1]]})]
            n -= 1
            if n == 10:
                source = ctx["projection"]["feedback"][0]["result"]["evidence_refs"][0]
                return [record_nodes([source], interface("example0"))]
            if n == 11:
                return [query(node="example0")]
            assert n == 12
            return [("handoff", {"receiver": GDA, "references": ["example0"]}), WAIT]
        assert role == GDA
        if n == 1:
            assert not current
            return actions(11)
        if n == 2:
            assert set(current) == {"O1", "O2"}
            return actions(12)
        if n <= 21:
            assert expected.items() <= current.items()
        else:
            assert current == expected  # Selecting O1 and O2 leaves all four windows visible.
        if n <= 20:
            return actions(n + 10)
        if n == 21:
            return [("record_evidence", {"observation_id": oid, "line_ranges": [[1, 1]]})
                    for oid in ("O1", "O2")]
        if n == 22:
            return [("record_hypotheses", {"hypotheses": [{
                "sources": ["E2", "E3"],
                "mechanism": "A local condition could interrupt forwarding.",
            }]})]
        assert len(ctx["projection"]["cognition"]["nodes"]) == 1
        return [WAIT]

    _, _, physical = await run_captures(
        store, monkeypatch, respond, {device: commands}, root=SCOPING, submitted=wires,
        question=f"Destination 192.0.2.10 is unreachable from {device}.",
    )
    assert physical == [(device, cmd) for cmd in commands]
    with store.transaction(write=False) as tx:
        assert "example0" in tx.topology(CASE).nodes
        state = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE), task_id="T0")
        assert not state.claims and len(state.hypothesis_refs) == 1
        assert {edge.source.ref for edge in state.relations} == {"E2", "E3"}
        assert {"E1", "E2", "E3"} <= material_delivered(tx, CASE, tx.execution(CASE)[0])


async def test_implicit_restore_after_pressure_uses_current_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "fold.db")
    wires = []
    captures = {"EXAMPLE": {"ip addr": "first record\n", "ip route": "second record\n"}}

    def count(messages, tools):
        # Only the third request is under pressure. The unsent projection
        # must not generate a receipt, a second model charge or a new read.
        return 8192 if len(wires) == 2 and "first record" in str(messages) else 100

    def respond(ctx):
        n = len(wires)
        shown = {r["material_ref"] for r in bodies(wires[-1])}
        assert shown == set(ctx["projection"]["material_refs"])
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            assert shown == {"window:O1:0:13"}
            return [query()]
        if n == 3:
            assert not shown
            assert not ctx["projection"]["evidence_index"]
            return [("read_observation", {"observation": "O1"})]
        if n == 4:
            restored = ctx["projection"]["feedback"][0]["result"]
            assert restored["text"] == "first record\n" and restored["reused"]
            assert shown == {"window:O1:0:13"}
            return [read("ip route")]
        assert shown == {"window:O1:0:13", "window:O2:0:14"}
        if n == 5:
            return [("read_observation", {"observation": "O1", "byte_range": [0, 13]})]
        if n == 6:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["status"] == "OK" and result["text"] == "first record\n"
        return [WAIT]

    _, _, physical = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert len(wires) >= 6 and physical == [("EXAMPLE", cmd) for cmd in captures["EXAMPLE"]]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        turns = [e["turn"] for e in events if e["kind"] == "invoked"]
        assert len(turns) == len(wires)
        assert not any(e["kind"] == "material_delivered" and e["turn"] == turns[2]
                       for e in events)
        assert not tx.spans(CASE)


async def test_empty_topology_requires_forced_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            if "handoff" in ctx:
                assert ctx["handoff"]["reason_code"] == "HANDOFF_REJECTED"
                [failure] = ctx["projection"]["feedback"]
                assert failure["reason_code"] == "HANDOFF_REFERENCES_REQUIRED"
            return [("handoff", {"receiver": GDA, "references": []})]
        return [WAIT]

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": ""}}, root=SCOPING,
    )
    assert "handoff" not in wires[0] and "handoff" in wires[1]
    assert wires[2]["capability"] == GDA
    message = wires[2]["events"][0]["message"]
    assert message["primitive"] == "HANDOFF" and message["references"] == []
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1 and not tx.topology(CASE).nodes


async def test_sdk_body_limit_folds_only_before_transport(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "bytes.db")
    wires = []
    captures = {"EXAMPLE": {"ip addr": "a\\" * 3900, "ip route": "b\\" * 3900}}

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            assert [r["material_ref"] for r in bodies(wires[-1])] == ["window:O1:0:7800"]
            return [read("ip route")]
        if n == 3:
            assert [r["material_ref"] for r in bodies(wires[-1])] == ["window:O2:0:7800"]
            assert ctx["projection"]["material_refs"] == ["window:O2:0:7800"]
        return [WAIT]

    result, _, _ = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"max_input_bytes": 60_000},
    )
    assert len(wires) >= 3, (result.termination, [len(json.dumps(w)) for w in wires])
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert sum(e["kind"] == "provider_request" for e in log) == len(wires)
        assert not any(e["kind"] == "model_failure" for e in log)
