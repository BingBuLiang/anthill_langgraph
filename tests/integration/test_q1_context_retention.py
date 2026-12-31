"""Replay Q1 model actions through the current Host, local gateway and SDK transport."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import EpistemicState
from tests.archive_fixture import add_replay_purpose


def bodies(wire):
    rows = []
    for message in wire["messages"]:
        if message["role"] != "tool":
            continue
        action = json.loads(message["content"])
        result = action.get("result")
        if not isinstance(result, dict) or "text" not in result:
            continue
        if action.get("name") == "read_cli" and "material_ref" not in result:
            # Derive the expected private receipt from the bytes actually visible on the wire.
            end = len(result["text"].encode())
            result = dict(result, start_byte=0, end_byte=end,
                          material_ref=f"window:{result['observation_id']}:0:{end}")
        if "material_ref" in result:
            rows.append(result)
    return rows


def complete_captures(wire, expected=None):
    """Check every acquisition against the wire's complete original capture."""
    complete = {}
    parts = {}
    projection = json.loads(wire["messages"][-1]["content"])["projection"]
    for row in bodies(wire) + projection.get("evidence_bodies", []):
        if not row["material_ref"].startswith("window:"):
            continue
        oid = row["observation_id"]
        data = row["text"].encode()
        start, end = row["start_byte"], row["end_byte"]
        assert len(data) == end - start
        parts.setdefault(oid, []).append((start, end, data))
    for oid, spans in parts.items():
        data = b""
        stop = 0
        for start, end, chunk in sorted(spans):
            assert stop <= start < end
            if expected and oid in expected:
                assert chunk == expected[oid].encode()[start:end]
            else:
                assert stop == start
            data += chunk
            stop = end
        complete[oid] = data.decode()
    return complete


@pytest.mark.parametrize("correct", [False, True], ids=["original", "corrected"])
async def test_q1_sdk_replay_retains_observations_and_allows_correction(
    tmp_path, monkeypatch, correct,
):
    directory = Path(".anthill/ctbench/20261216-024958-Q1/sdk")
    if not directory.is_dir():
        pytest.skip("Local Q1 SDK archive unavailable")

    def archived(n, kind="request"):
        return json.loads((directory / f"{n:04}-{kind}.json").read_text())["body"]

    def actions(n):
        calls = archived(n, "response")["choices"][0]["message"]["tool_calls"]
        add_replay_purpose(calls)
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
    reviews = iter(range(13, 31))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        wire = wires[-1]
        menu = {tool["function"]["name"] for tool in wire["tools"]}
        current = complete_captures(wire, expected)
        for msg in wire["messages"]:
            if msg["role"] == "tool":
                action = json.loads(msg["content"])
                if action.get("name") in {"read_cli", "read_observation"} and action["outcome"] == "EXECUTED":
                    row = action["result"]
                    if "text" not in row:
                        locator = row["restore"]
                        assert locator["observation"].startswith("O")
                        a, b = locator["byte_range"]
                        assert 0 <= a < b
        if role == SCOPING:
            if n <= 4:
                return actions(n)
            if n < 10:
                assert expected.items() <= current.items()
            elif n < 13:
                assert {oid: current.get(oid) for oid in expected} == {
                    **expected, "O2": expected["O2"].encode()[:4398].decode(),
                }
            else:
                assert expected.keys().isdisjoint(current)
                assert {"O5", "O6"} <= current.keys()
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
            [locator] = ctx["projection"]["evidence_index"]
            assert locator["version_ref"] == "E1" and not locator["referenceable"]
            return [*actions(11), ("inspect_evidence", {"ref": locator["version_ref"]})]
        if n == 2:
            assert set(current) == {"O1", "O2"}
            assert "E1" in ctx["projection"]["material_refs"]
            assert ctx["projection"]["feedback"][-1]["result"]["text"] == (
                "Mock physical interface example0 up\n"
            )
            return actions(12)
        if n < 10:
            assert expected.items() <= current.items()
        elif n > 12:
            ranges = {item["observation_id"]: item.get("visible_ranges", [])
                      for group in ctx["projection"]["observation_summary"].values() for item in group}
            assert {oid: ranges[oid] for oid in expected} == {
                "O1": [[0, 2634]], "O2": [[43 if n == 13 else 0, 2588]],
                "O3": [[0, 1754]], "O4": [],
            }
            assert current == {
                oid: b"".join(data.encode()[a:b] for a, b in ranges[oid]).decode()
                for oid, data in expected.items() if ranges[oid]
            }
        else:
            assert current == {"O1": expected["O1"].encode()[:2634].decode(),
                               "O2": expected["O2"], "O3": expected["O3"]}
        if not correct:
            assert n <= 12
            if n >= 8:
                notice = ctx["stall_feedback"]
                assert notice["reason_code"] == "REPEATED_NO_PROGRESS"
                assert notice["repeated_rounds"] == n - 5
                assert notice.get("remaining_corrections") == (13 - n if n >= 10 else None)
            return actions(next(reviews))
        # T14 restores the O2 prefix within the same interval. Use the last correction
        # for each planned write, keeping all original reads in their original order.
        if n in (12, 20):
            assert ctx["stall_feedback"]["remaining_corrections"] == 1
        if n == 12:
            return [("record_evidence", {"observation_id": oid, "line_ranges": [[1, 1]]})
                    for oid in ("O1", "O2")]
        if n == 20:
            return [("record_hypotheses", {"hypotheses": [{
                "sources": ["E2", "E3"],
                "mechanism": "A local condition could interrupt forwarding.",
            }]})]
        if n <= 22:
            return actions(next(reviews))
        assert len(ctx["projection"]["cognition"]["nodes"]) == 1
        return [WAIT]

    _, _, physical = await run_captures(
        store, monkeypatch, respond, {device: commands}, root=SCOPING, submitted=wires,
        question=f"Destination 192.0.2.10 is unreachable from {device}.",
    )
    assert physical == [(device, cmd) for cmd in commands]
    with store.transaction(write=False) as tx:
        assert "example0" in tx.topology(CASE).nodes
        if not correct:
            log = tx.diagnosis_events(CASE)
            assert turns[GDA] == 12 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
            rounds = [e.get("no_progress_rounds", 0) for e in log if e["kind"] == "invoked"]
            assert rounds[-8:] == list(range(8))
            return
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
        view = json.loads(messages[-1]["content"])["projection"]
        return 8192 if len(wires) == 2 and view["material_refs"] else 100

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
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"})]
        if n == 4:
            restored = ctx["projection"]["feedback"][0]["result"]
            assert restored["text"] == "first record\n" and restored["reused"]
            assert shown == {"window:O1:0:13"}
            return [read("ip route")]
        assert shown == {"window:O1:0:13", "window:O2:0:14"}
        if n == 5:
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [0, 13]})]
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


def instruction_bytes():
    """Keep the material budget independent of the current GDA prompt on the SDK wire."""
    prompt = AgentRoleRegistry.from_package().get(GDA).instructions
    return len(json.dumps(prompt, ensure_ascii=False).encode()) - 2


@pytest.mark.parametrize("limit", [49_403, 50_100, 50_700, 50_808, 52_105, 60_000])
async def test_over_limit_initial_request_never_reaches_transport(tmp_path, monkeypatch, limit):
    store = SQLiteDomainStore(tmp_path / "blocked.db")
    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: pytest.fail("over-limit request dispatched"),
        {"EXAMPLE": {"ip addr": "unused"}}, provider_options={"max_input_bytes": limit},
    )
    assert not wires and not reads
    with store.transaction(write=False) as tx:
        [blocked] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "context_blocked"]
        assert blocked["request_bytes"] > blocked["byte_limit"] == limit


@pytest.mark.parametrize("width", [6, 2])
async def test_sdk_body_limit_folds_only_before_transport(tmp_path, monkeypatch, width):
    store = SQLiteDomainStore(tmp_path / "bytes.db")
    wires = []
    limit = instruction_bytes() + 43_000
    # Same raw length and byte ceiling, different escaping overhead on the SDK wire.
    captures = {"EXAMPLE": {"ip addr": ("a" * (width - 1) + "\\") * (7800 // width),
                            "ip route": ("b" * (width - 1) + "\\") * (7800 // width)}}

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n in (2, 3):
            projection = ctx["projection"]
            rows = bodies(wires[-1]) + projection.get("evidence_bodies", [])
            assert {r["material_ref"] for r in rows} == set(projection["material_refs"])
            for row in rows:
                a, b = row["start_byte"], row["end_byte"]
                cmd = {"O1": "ip addr", "O2": "ip route"}[row["observation_id"]]
                assert 0 <= a < b <= 7800 and row["text"] == captures["EXAMPLE"][cmd][a:b]
            if n == 2:
                [first] = rows
                assert first["start_byte"] == 0 and first["observation_id"] == "O1"
                assert (first["end_byte"] == 7800) == (width == 6)
                if width == 2:
                    assert first["remaining_ranges"] == [[first["end_byte"], 7800]]
                return [read("ip route")]
            [second] = [r for r in rows if r["observation_id"] == "O2"]
            assert second["start_byte"] == 0
            if width == 6:
                [prior] = [r for r in rows if r["observation_id"] == "O1"]
                assert prior["start_byte"] == 0 < prior["end_byte"] < 7800
                assert second["end_byte"] == 7800
            else:
                assert rows == [second] and 0 < second["end_byte"] < 7800
                assert second["remaining_ranges"] == [[second["end_byte"], 7800]]
        return [WAIT]

    result, _, _ = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"max_input_bytes": limit},
    )
    assert len(wires) >= 3, (result.termination, [len(json.dumps(w)) for w in wires])
    assert all(len(json.dumps(w, ensure_ascii=False, separators=(",", ":")).encode()) <= limit
               for w in wires)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert sum(e["kind"] == "provider_request" for e in log) == len(wires)
        assert not any(e["kind"] == "model_failure" for e in log)
