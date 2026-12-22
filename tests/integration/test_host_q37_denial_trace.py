"""Replay the original Scoping handoff and GDA decisions against the current Host."""

import json
import os
import sqlite3
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import run_captures
from test_host_rejected_loop import BLOCK, DENIED, events

from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.budget import BudgetResource
from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import add_replay_purpose


async def test_full_q37_denial_trace(tmp_path, monkeypatch):
    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261221-012323-Q37"
    if not root.is_dir():
        pytest.skip("Private Q37 denial trace unavailable")

    def sdk(n, kind):
        return json.loads((root / "sdk" / f"{n:04}-{kind}.json").read_bytes())["body"]

    original = json.loads(sdk(49, "request")["messages"][-1]["content"])
    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as db:
        rows = [json.loads(v) for v, in db.execute("SELECT payload FROM observations")]
    raw = RawOutputStore(root / "state.sqlite3.raw_outputs", rows[0]["case_id"])
    captures, platforms = {}, {}
    for row in rows:
        device = row["device"]
        platforms[device] = row["payload"]["platform"]
        ref = next(r for r in row["raw_output_refs"] if r["stream"] == "stdout")
        captures.setdefault(device, {})[row["request"]["command"]] = raw.read_capture(
            ref["digest"], ref["captured_bytes"], account=lambda _: None,
        ).decode()

    store = SQLiteDomainStore(tmp_path / "replay.db")
    actors = []

    def replay(ctx, payload):
        actors.append(ctx["instance_handle"])
        assert len(actors) <= 68
        payload["choices"] = sdk(len(actors), "response")["choices"]
        add_replay_purpose(payload["choices"][0]["message"].get("tool_calls") or [])

    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: [], captures, platforms=platforms, root=SCOPING,
        question=original["task"], output_spec=original["requested_output"], wire_reply=replay,
        quotas={BudgetResource.LLM_CALL: 80, BudgetResource.NETWORK_READ: 50},
    )
    assert len(reads) == len(rows) == 36
    assert actors == ["A1"] * 48 + ["A2"] * 20
    for n, count in [(64, 2), (65, 3), (66, 4), (67, 5), (68, 5)]:
        notices = wires[n - 1]["repetition_feedback"]["actions"]
        assert [a["arguments"]["observation"] for a in notices] == ["O37", "O38"]
        assert all(a["count"] == count and a["reason_code"] == DENIED for a in notices)
        assert all(("Stop repeating" in a["guidance"]) == (n >= 65) for a in notices)
    log = events(store)
    actions = [e for e in log if e["kind"] == "action" and e["actor"] == "A2"]
    assert {e["result"]["observation_id"] for e in actions[:36]} == {f"O{i}" for i in range(1, 37)}
    assert [e.get("reason_code") for e in actions] == [None] * 36 + [DENIED] * 10 + [BLOCK] * 4
    assert log[-1]["outcome"] == "FAILED" and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
