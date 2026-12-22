"""Offline regression through MockTransport, real dispatch and SQLite history."""

import json
import os
import shutil
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, run_captures
from test_host_read_loop import CAPTURE
from test_host_rejected_loop import events
from test_runtime_evaluation import CASE
from test_runtime_p2a import ABSTAIN, finish

from anthill.context.projection import _omit_arguments
from anthill.host import cognition_refs
from anthill.host.validation import protocol_issue
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph

MARK = '<｜｜DSML｜｜ parameter name="other" string="false">[]'


async def test_protocol_replay(tmp_path, monkeypatch):
    sdk = Path(os.getenv("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261223-004414-Q37/sdk"
    if not sdk.is_dir():
        pytest.skip("Private Q37 SDK trace unavailable")

    def archived(n, stage):
        return json.loads((sdk / f"{n:04}-{stage}.json").read_bytes())["body"]

    store = SQLiteDomainStore(tmp_path / "replay.db")
    # Only restore the task's public ID mapping. Replay into a fresh journal.
    snapshot = tmp_path / "snapshot.db"
    shutil.copyfile(sdk.parent / "state.sqlite3", snapshot)
    case = json.loads(next(sdk.parent.glob("*-Q37.json")).read_bytes())["case_id"]
    with SQLiteDomainStore(snapshot, read_only=True).transaction(write=False) as tx:
        graph = load_task_graph(tx, case, "A2")
    monkeypatch.setattr(cognition_refs, "load_task_graph", lambda *_: graph)
    sent, originals = [], {}

    def replay(ctx, payload):
        n = 89 + len(sent)
        original = archived(n, "request")
        prior = [m["tool_calls"][0] for m in original["messages"]
                 if m["role"] == "assistant" and "DSML" in str(m)]
        assert [c["id"] for c in prior] == list(originals)[-6:]
        assert all(c["function"] == originals[c["id"]] for c in prior)
        payload["choices"] = archived(n, "response")["choices"]
        call, = payload["choices"][0]["message"]["tool_calls"]
        originals[call["id"]] = call["function"]
        assert "DSML" in call["function"]["arguments"]

    await run_captures(store, monkeypatch, lambda _: [], CAPTURE, wire_reply=replay, submitted=sent)
    log = events(store)
    actions = [e for e in log if e["kind"] == "action"]
    assert len(actions) == len(sent) == len(originals) == 8
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    with store.transaction(write=False) as tx:
        for action, (cid, fn) in zip(actions, originals.items(), strict=True):
            call, = tx.turn(CASE, action["turn"])[1]["tool_calls"]
            assert call["id"] == cid and call["function"] == fn
            assert action["outcome"] == "REJECTED" and action["reason_code"] == "INVALID_ACTION"
            assert action["detail"][0]["field_path"] == "locations"
            assert action["detail"][-1]["error_type"] == "tool_protocol_leakage"
            assert action["detail"][-1]["field_path"] == "summary"
    requests = [e["payload"] for e in log if e["kind"] == "provider_request"
                and e["payload"].get("presentation")]
    assert len(requests) == 8
    for i, body in enumerate(sent[1:], 1):
        assert "DSML" not in str(body)
        messages = body["messages"]
        seen = []
        for j, message in enumerate(messages):
            if message["role"] != "assistant":
                continue
            call, = message["tool_calls"]
            seen.append(call["id"])
            assert call["function"] == {**originals[call["id"]], "arguments": "{}"}
            receipt = messages[j + 1]
            assert receipt["role"] == "tool" and receipt["tool_call_id"] == call["id"]
            assert "omitted" in receipt["content"]
        assert seen == list(originals)[max(0, i - 6):i]
        omissions = requests[i]["presentation"]["argument_omissions"]
        assert all(o["reason"] == "tool_protocol_leakage" for o in omissions)
        assert [(o["turn"], o["ordinal"]) for o in omissions] == [
            (a["turn"], 0) for a in actions[max(0, i - 6):i]
        ]
        if i >= 3:
            notice = json.loads(messages[-1]["content"])["repetition_feedback"]
            assert notice["count"] == i - 1 and "Rebuild" in notice["guidance"]


async def test_parallel_and_recall(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "parallel.db")
    sent = []
    steps = iter([
        [query(), ("read_observation", {"observation": MARK}), ("finish_diagnosis", {"bad": MARK})],
        [("recall_context", {"purpose": "Check rejected actions.", "ref": ref})
         for ref in ("history", "T1")],
        [ABSTAIN],
    ])

    def respond(ctx):
        return next(steps, None) or [finish(ctx["projection"]["feedback"])]

    await run_captures(store, monkeypatch, respond, CAPTURE, submitted=sent)
    assert all("DSML" not in str(body) for body in sent)
    calls = next(m["tool_calls"] for m in sent[1]["messages"] if m["role"] == "assistant")
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [query()[1], {}, {}]
    receipts = [m for m in sent[1]["messages"] if m["role"] == "tool"]
    assert json.loads(receipts[0]["content"])["outcome"] == "EXECUTED"
    assert [m["tool_call_id"] for m in receipts] == [c["id"] for c in calls]
    recalled = [json.loads(m["content"])["result"] for m in sent[2]["messages"]
                if m["role"] == "tool" and json.loads(m["content"])["name"] == "recall_context"]
    assert "observation" not in recalled[0]["history"][0]["actions"][1]
    assert [a["arguments"] for a in recalled[1]["actions"]] == [query()[1], {}, {}]


def test_nested_path_and_ordinary_text():
    schema = {"properties": {"rows": {"items": {"properties": {"text": {}}}}}}
    issue = protocol_issue({"rows": [{"text": MARK}]}, schema)
    assert issue["field_path"] == "rows[0].text"
    assert "DSML" not in str(issue)
    assert protocol_issue({"private": MARK}, schema)["field_path"] == "<field>"
    for text in ('</assessment>', '<parameter name="a" string="true">', '{"items":[]}',
                 'interface Eth1', '<｜｜DSML｜｜ parameter>'):
        assert protocol_issue({"rows": [{"text": text}]}, schema) is None


def test_folded_and_native_turns_with_reused_ids():
    call = {"id": "same", "function": {"name": "example", "arguments": MARK}}
    reply = {"role": "assistant", "tool_calls": [call]}
    revision = {
        "units": [["first", 1], ["second", 2], ["third", 3]],
        "presentation": {"argument_omissions": [
            {"turn": turn, "ordinal": 0} for turn in ("first", "third")
        ]},
    }
    view = {
        "history_index": [{"turn": "first", "actions": [{"arguments": MARK}]}],
        "native_history": [reply, {"role": "tool"}, {"role": "user"}, reply],
    }
    _omit_arguments(view, revision)
    assert view["history_index"][0]["actions"][0]["arguments"] == {}
    assert view["native_history"][0] == reply
    assert view["native_history"][-1]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert call["function"]["arguments"] == MARK


async def test_accepted_text_and_ordinary_rejection_are_preserved(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "normal.db")
    sent = []
    batch = [query(purpose=MARK), ("read_observation", {"purpose": "</assessment>"})]

    def respond(ctx):
        if len(sent) == 1:
            return batch
        if len(sent) == 2:
            return [ABSTAIN]
        return [finish(ctx["projection"]["feedback"])]

    await run_captures(store, monkeypatch, respond, CAPTURE, submitted=sent)
    calls = next(m["tool_calls"] for m in sent[1]["messages"] if m["role"] == "assistant")
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [a for _, a in batch]
    rows = [json.loads(m["content"]) for m in sent[1]["messages"] if m["role"] == "tool"]
    assert [r["outcome"] for r in rows] == ["EXECUTED", "REJECTED"]
    assert "tool_protocol_leakage" not in str(rows)
