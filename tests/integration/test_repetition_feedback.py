"""Repetition feedback is advisory and scoped to the actual project and invocation."""

import json
import os
from pathlib import Path
import sqlite3

import pytest
from test_p2_material_visibility import READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire

from anthill.host.history import repetition_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


def exchange(turn, name, arguments, *, result=None, error=None):
    return (
        {"tool_calls": [{"id": turn, "function": {"name": name, "arguments": json.dumps(arguments)}}]},
        [{"turn": turn, "name": name, "outcome": "REJECTED" if error else "EXECUTED",
          **({"reason_code": error} if error else {"result": result})}],
    )


@pytest.mark.parametrize("role,owner,inbound,hint", [
    ("diagnosis.scoping", True, False, "HANDOFF"),
    ("diagnosis.scoping", False, True, "REPORT"),
    ("diagnosis.general", True, False, None),
])
def test_role_advice_and_invocation_boundary(role, owner, inbound, hint):
    basis = {"case": 1, "topology": "v1", "repetition": "task-evidence-v1"}
    old = exchange("a", "restore_evidence", {"observation_ids": ["obs:x"], "before": 0},
                   result={"text": "resident text", "material_ref": "span:x", "start_byte": 0, "end_byte": 13})
    visible = [exchange(turn, "restore_evidence", {"operation": "restore", "observation_ids": ["obs:x"],
                                                 "stream": "stdout"},
                        result={"status": "ALREADY_VISIBLE", "material_ref": "span:x",
                                "start_byte": 0, "end_byte": 13})
               for turn in ("b", "c")]
    history = [old, *visible]
    def detect(items, current=basis):
        return repetition_feedback(items, current, lambda _: basis, role=role,
                                   is_owner=owner, has_request=inbound)

    assert detect(history[:2]) is None
    feedback = detect(history)
    assert feedback["consecutive_count"] == 3 and feedback["last_tool_call_id"] == "c"
    assert "resident text" not in json.dumps(feedback)
    if hint is not None:
        assert hint in feedback["guidance"]
    else:
        assert all(word not in feedback["guidance"] for word in ("HANDOFF", "REPORT"))
    for key in basis:
        assert detect(history, basis | {key: "changed"}) is None
    different = exchange("d", "restore_evidence", {"observation_ids": ["obs:other"]}, error="POLICY_DENIED")
    assert detect([old, different, *visible]) is None
    changed_result = exchange("d", "restore_evidence", {"observation_ids": ["obs:x"]},
                              result={"material_ref": "span:new", "start_byte": 0, "end_byte": 13})
    assert detect([*history[:2], changed_result]) is None


@pytest.mark.parametrize("tool", ["restore_evidence", "inspect_evidence", "query_topology"])
def test_recorded_q1_action_replays_three_times(tool):
    early = os.environ.get("ANTHILL_Q1_REPLAY_DIR")
    later = os.environ.get("ANTHILL_Q1_LATER_REPLAY_DIR")
    # Reuse action envelopes from the real Q1 SDK/SQLite logs when available;
    # force the chosen actions to be consecutive for inspect/query focused replay.
    trace = early if tool == "restore_evidence" else later
    if trace:
        path = (Path(trace) / "state.sqlite3").resolve()
        with sqlite3.connect(path.as_uri() + "?immutable=1", uri=True) as db:
            pairs = []
            for action_json, reply_json in db.execute("""
                SELECT e.payload, t.reply FROM diagnosis_events e JOIN model_turns t
                  ON e.case_id=t.case_id AND json_extract(e.payload,'$.turn')=t.turn
                WHERE json_extract(e.payload,'$.kind')='action'
                  AND json_extract(e.payload,'$.name')=?
                ORDER BY e.sequence
            """, (tool,)):
                action, reply = json.loads(action_json), json.loads(reply_json)
                if tool == "restore_evidence" and action.get("outcome") != "EXECUTED":
                    continue
                call = reply["tool_calls"][action["ordinal"]]
                pairs.append(({"tool_calls": [call]}, [action]))
        assert pairs, tool
        if tool == "restore_evidence":
            samples = pairs[-3:]
        else:
            # Use one recorded rejection or one topology result, not invented result text.
            sample = next(pair for pair in pairs if pair[1][0]["outcome"] ==
                          ("REJECTED" if tool == "inspect_evidence" else "EXECUTED"))
            samples = [sample] * 3
    else:
        samples = [exchange(str(i), tool, {"ref": "example"}, error="POLICY_DENIED") for i in range(3)]
    basis = {"repetition": "same-trace-snapshot"}
    args = dict(role="diagnosis.scoping", is_owner=True, has_request=False)
    assert repetition_feedback(samples[:2], basis, lambda _: basis, **args) is None
    message = repetition_feedback(samples, basis, lambda _: basis, **args)
    assert message["tool"] == tool and message["guidance"] and "HANDOFF" in message["guidance"]


@pytest.mark.parametrize("workbench", [True, False])
async def test_real_model_input_warns_after_three_without_blocking(tmp_path, monkeypatch, workbench):
    store = SQLiteDomainStore(tmp_path / "repetition.sqlite3")
    replay = Replay()
    wires = []
    calls = ("restore_evidence", {})
    seen = []

    def respond(ctx):
        nonlocal calls
        n = len(wires)
        feedback = ctx.get("repetition_feedback")
        if n == 1:
            return [READ]
        if n == 2:
            [read] = feedback_from_wire(ctx, wires[-1])
            calls = ("restore_evidence", {"observation_ids": [read["result"]["observation_id"]]})
        if n < 5:
            assert feedback is None
            return [calls]
        if n == 5:
            assert feedback["tool"] == "restore_evidence" and feedback["consecutive_count"] == 3
            seen.append(feedback)
            return [calls]  # Advisory: the fourth call still executes normally.
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, environment=replay.environment(),
                   host_policy=READ_POLICY, capabilities=CapabilityRegistry(()),
                   allow_model_raw_output=True, workbench_enabled=workbench)
    assert seen and replay.reads == 1
    with store.transaction(write=False) as tx:
        actions = [row for row in tx.diagnosis_events(CASE)
                   if row.get("kind") == "action" and row.get("name") == "restore_evidence"]
        assert len(actions) == 4 and all(row["outcome"] == "EXECUTED" for row in actions)
