"""Repetition feedback is advisory and scoped to the actual project and invocation."""

import json
import os
from pathlib import Path
import sqlite3

import pytest
from test_p2_material_visibility import READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire

from anthill.communication.messages import PARAMETERS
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


@pytest.mark.parametrize("tool", PARAMETERS)
def test_only_equivalent_communication_failures_repeat(tool):
    basis = {"case": 1, "repetition": "unchanged"}
    args = {field: [] if field == "references" else "example" for field in PARAMETERS[tool]}

    def detect(outcome, *, current=basis, changed_error=False):
        trials = []
        for turn in "abc":
            reply, [action] = exchange(turn, tool, args)
            action["outcome"] = outcome
            if outcome != "ACCEPTED":
                action["reason_code"] = "INVALID_ACTION" if changed_error and turn == "c" else "POLICY_DENIED"
            trials.append((reply, [action]))
        return repetition_feedback(trials, current, lambda _: basis, role="diagnosis.general",
                                   is_owner=True, has_request=False)

    assert detect("REJECTED")["tool"] == tool
    assert detect("FAILED")["tool"] == tool
    assert detect("ACCEPTED") is None
    assert detect("REJECTED", changed_error=True) is None
    assert detect("REJECTED", current={"case": 2}) is None


@pytest.mark.parametrize("workbench", [True, False])
async def test_repeated_finish_rejections_warn_without_blocking_correction(tmp_path, monkeypatch, workbench):
    from test_runtime_p2a import ABSTAIN, finish

    store = SQLiteDomainStore(tmp_path / "finish.sqlite3")
    wires = []

    def respond(ctx):
        n = len(wires)
        feedback = ctx.get("repetition_feedback")
        if n <= 4 or n == 7:
            assert feedback is None
        else:
            assert feedback["tool"] == "finish" and feedback["consecutive_count"] == 3
        if 2 <= n <= 6:
            [rejected] = feedback_from_wire(ctx, wires[-1])
            [detail] = rejected["detail"]
            assert detail["field_path"] == "references"
            assert "propose_result" in detail["message"]
        if n <= 5:
            return [("finish", {"content": "First attempt." if n == 1 else "Missing proposal."})]
        if n == 6:
            return [ABSTAIN]
        return [finish(feedback_from_wire(ctx, wires[-1]))]

    await diagnose(store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench)
    with store.transaction(write=False) as tx:
        attempts = [e for e in tx.diagnosis_events(CASE)
                    if e["kind"] == "action" and e["name"] == "finish"]
    assert [e["outcome"] for e in attempts] == ["REJECTED"] * 5 + ["ACCEPTED"]
    assert all(e["reason_code"] == "FINISH_PROPOSAL_REQUIRED" for e in attempts[:-1])


def test_failed_batch_progress_and_delegation():
    basis = {"case": 1, "topology": "v1", "repetition": "v1"}

    def batch(i):
        calls, events = [], []
        for command in ("display version", "display clock"):
            args = {"device": "EXAMPLE", "command": command, "purpose": f"Check {i}."}
            reply, [event] = exchange(str(i), "read_cli", args, error="COMMAND_FAMILY_DENIED")
            calls.extend(reply["tool_calls"])
            events.append(event)
        return {"tool_calls": calls}, events

    def detect(items, previous=lambda _: basis):
        return repetition_feedback(items, basis, previous, role="diagnosis.scoping",
                                   is_owner=False, has_request=True)

    history = [batch(i) for i in range(5)]
    assert detect(history[:2]) is None
    assert "Change" in detect(history[:3])["guidance"]
    assert "REPORT" not in detect(history[:4])["guidance"]
    hint = detect(history)
    assert "REPORT" in hint["guidance"] and "HANDOFF" not in hint["guidance"]
    assert "EXAMPLE" not in json.dumps(hint)
    assert detect(history, lambda t: basis if t != "2" else basis | {"topology": "v2"}) is None
    for change in ("progress", "error", "argument", "incomplete"):
        reply, events = batch(2)
        if change == "progress":
            events[1].update(outcome="EXECUTED", result={"status": "SUCCEEDED"})
        elif change == "error":
            events[1]["reason_code"] = "OTHER"
        elif change == "argument":
            reply["tool_calls"].reverse()
        else:
            events.pop()
        assert detect([*history[:2], (reply, events), *history[3:]]) is None


async def test_repeated_denied_batch_warns_without_forcing_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "batch.sqlite3")
    replay = Replay()
    wires = []

    def respond(ctx):
        n = len(wires)
        hint = ctx.get("repetition_feedback")
        if n <= 3 or n > 6:
            assert hint is None
        else:
            assert hint["kind"] == "REPEATED_TOOL_BATCH" and hint["consecutive_count"] == n - 1
            assert hint["last_tool_call_ids"] == ["call-0", "call-1"]
            assert hint["last_tool_call_id"] == "call-1"
            assert "Change" in hint["guidance"]
            assert ("HANDOFF" in hint["guidance"]) == (n == 6)
        if n <= 5:
            return [("read_cli", {**READ[1], "command": command})
                    for command in ("display version", "display clock")]
        return [READ] if n == 6 else [WAIT]  # A different authorized action is still executable.

    await diagnose(store, monkeypatch, respond, root="diagnosis.scoping", submitted=wires,
                   environment=replay.environment(), host_policy=READ_POLICY,
                   capabilities=CapabilityRegistry(()), workbench_enabled=False)
    assert replay.reads == 1 and len(wires) >= 7
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0


def test_recorded_q37_already_visible_read_batches():
    trace = os.environ.get("ANTHILL_Q37_CACHE_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q37_CACHE_TRACE to replay the cached-read Q37 trace.")
    archive = (Path(trace) / "state.sqlite3").resolve()
    store = SQLiteDomainStore(archive, read_only=True)
    with sqlite3.connect(archive.as_uri() + "?immutable=1", uri=True) as db:
        case, = db.execute("SELECT case_id FROM cases").fetchone()
        turns = [turn for turn, in db.execute("SELECT turn FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid")]
    role = "diagnosis.scoping"
    with store.transaction(write=False) as tx:
        history = []
        for turn in turns[10:28]:
            actor, reply, finished = tx.turn(case, turn)
            events = tx.actions(case, turn)
            assert actor == role and finished
            assert len(events) == 4 and all(
                row["name"] == "read_cli" and row["result"]["raw_delivery"] == "ALREADY_VISIBLE"
                and row["result"]["physical_reads"] == 0 and row["result"]["reused"] is True
                for row in events
            )
            history.append((reply, events))
            hint = repetition_feedback(history, tx.turn_basis(case, turn), lambda t: tx.turn_basis(case, t),
                                       role=role, is_owner=True, has_request=False)
            n = len(history)
            if n < 3:
                assert hint is None
                continue
            assert hint["kind"] == "REPEATED_TOOL_BATCH" and hint["consecutive_count"] == min(n, 5)
            assert "already-visible" in hint["reason"] and ("HANDOFF" in hint["guidance"]) == (n >= 5)
        assert len(history) == 18  # The archived loop contains 72 reused CLI calls.


@pytest.mark.parametrize("workbench", [False, True])
async def test_no_progress_read_batches_in_native_model_input(tmp_path, monkeypatch, workbench):
    from test_ca_a_structural_discovery import run_captures

    devices = ("FW_01", "FW_02", "CORE_SW_01", "CORE_SW_02")
    command = "display ip routing-table"
    alternative = "display ip interface brief"
    captures = {device: {command: f"{device} route recorded\n"} for device in devices}
    captures[devices[0]][alternative] = "Distinct interface state recorded\n"
    store = SQLiteDomainStore(tmp_path / "cached-batches.sqlite3")
    wires = []

    def ask(device, selected=command):
        return "read_cli", {"device": device, "command": selected, "purpose": "Check the path to the destination."}

    def respond(ctx):
        n = len(wires)
        hint = ctx.get("repetition_feedback")
        if 5 <= n <= 7:
            assert hint["kind"] == "REPEATED_TOOL_BATCH" and hint["consecutive_count"] == n - 2
            assert "already-visible" in hint["reason"] and "Change your action" in hint["guidance"]
            assert ("HANDOFF" in hint["guidance"]) == (n == 7)
        else:
            assert hint is None
        if n == 2:
            assert all(row["result"]["physical_reads"] == 1 for row in feedback_from_wire(ctx, wires[-1]))
        if 3 <= n <= 7:
            visible = feedback_from_wire(ctx, wires[-1])
            assert len(visible) == 4 and all(
                row["result"]["raw_delivery"] == "ALREADY_VISIBLE" and row["result"]["physical_reads"] == 0
                for row in visible
            )
        if n <= 6:
            # The same four cache hits in a different order are still the same batch.
            return [ask(device) for device in (devices[::-1] if n == 2 else devices)]
        if n == 7:
            return [ask(devices[0], alternative)]
        if n == 8:
            assert feedback_from_wire(ctx, wires[-1])[0]["result"]["physical_reads"] == 1
        return [WAIT]

    _, _, physical = await run_captures(
        store, monkeypatch, respond, captures, root="diagnosis.scoping",
        submitted=wires, workbench_enabled=workbench, allow_model_raw_output=True,
        question=f"Destination 192.0.2.10 is unreachable from {devices[0]}.",
    )
    assert physical == [(device, command) for device in devices] + [(devices[0], alternative)]
    assert len(wires) >= 8
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0


def test_cached_batch_streak_resets_on_new_material_or_delivery():
    basis = {"case": 1, "topology": "v1", "repetition": "v1"}

    def history_entry(turn):
        calls, events = [], []
        for device in ("A", "B"):
            reply, [row] = exchange(turn, "read_cli", {"device": device, "command": "show ip route"}, result={
                "status": "SUCCEEDED", "raw_delivery": "ALREADY_VISIBLE", "reused": True, "physical_reads": 0,
                "observation_id": f"obs:{device}", "material_ref": f"span:{device}",
            })
            calls.extend(reply["tool_calls"])
            events.append(row)
        return {"tool_calls": calls}, events

    def detect(history, previous=lambda _: basis):
        return repetition_feedback(history, basis, previous, role="diagnosis.scoping", is_owner=False,
                                   has_request=True)

    history = [history_entry(str(i)) for i in range(5)]
    assert "REPORT" in detect(history)["guidance"]
    assert detect(history, lambda t: basis if t != "2" else basis | {"repetition": "new evidence"}) is None
    for update in (
        {"raw_delivery": "ATTACHED"},
        {"physical_reads": 1, "reused": False},
        {"material_ref": "span:different"},
        {"observation_id": "obs:different"},
    ):
        changed = history_entry("2")
        changed[1][0]["result"].update(update)
        assert detect([*history[:2], changed, *history[3:]]) is None
