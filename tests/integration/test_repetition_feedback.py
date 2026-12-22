"""Repetition feedback is advisory and scoped to the actual project and invocation."""

import json
import os
import sqlite3
from pathlib import Path

import pytest
from test_p2_material_visibility import READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose, feedback_from_wire
from test_runtime_p2a import ABSTAIN

from anthill.host.tools import ACTIONS
from anthill.context.feedback import repetition_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def exchange(turn, name, arguments, *, result=None, error=None):
    return (
        {"tool_calls": [{"id": turn, "function": {"name": name, "arguments": json.dumps(arguments)}}]},
        [{"turn": turn, "name": name, "outcome": "REJECTED" if error else "EXECUTED",
          **({"reason_code": error} if error else {"result": result})}],
    )


@pytest.mark.parametrize("name, selectors", [
    ("search_observations", {"observations": ["O1"], "query": "route"}),
    ("search_evidence", {"device": "CE"}),
    ("query_topology", {"node": "CE"}),
    ("recall_context", {"ref": "T1"}),
])
def test_purpose_does_not_change_action_identity(name, selectors):
    history = [
        exchange("a", name, {**selectors, "purpose": "Check the route."}, result={}),
        exchange("b", name, {**selectors, "purpose": "Recheck the next hop."}, result={}),
    ]
    assert repetition_feedback(history)["count"] == 2


def test_restore_starts_new_series_without_repeating_text():
    old = exchange("a", "read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": None, "byte_range": [0, 13]},
                   result={"text": "resident text", "material_ref": "E1", "start_byte": 0, "end_byte": 13})
    visible = exchange("b", "read_observation", {"purpose": "Review header.", "observation": "O1", "byte_range": [0, 13]},
                       result={"status": "ALREADY_VISIBLE", "material_ref": "E1",
                               "start_byte": 0, "end_byte": 13})
    assert repetition_feedback([old, visible])["count"] == 2
    history = [old, visible, exchange("d", "read_observation", {"purpose": "Verify output.", "observation": "O2"},
                                      error="POLICY_DENIED"), visible]
    feedback = repetition_feedback(history)
    assert feedback["count"] == 3 and feedback["status"] == "ALREADY_VISIBLE"
    assert "resident text" not in json.dumps(feedback)
    assert repetition_feedback([*history, old]) is None
    assert repetition_feedback([*history, old, visible])["count"] == 2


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
            # The older archive reattached text on every restore. It has no
            # ALREADY_VISIBLE outcome and cannot establish a missing delivery.
            assert len(samples) == 3
            assert len({rows[0]["result"]["material_ref"] for _, rows in samples}) == 1
            assert all(rows[0]["result"]["text"] for _, rows in samples)
            assert repetition_feedback(samples) is None
            return
        else:
            # Use one recorded rejection or one topology result, not invented result text.
            sample = next(pair for pair in pairs if pair[1][0]["outcome"] ==
                          ("REJECTED" if tool == "inspect_evidence" else "EXECUTED"))
            samples = [sample] * 3
    else:
        # Only the frozen SDK archive uses the retired tool name.
        if tool == "restore_evidence":
            tool = "read_observation"
        args = ({"observation": "O1", "purpose": "Verify output."}
                if tool == "read_observation" else {"ref": "example"})
        samples = [exchange(str(i), tool, args, error="POLICY_DENIED") for i in range(3)]
    assert repetition_feedback(samples[:1]) is None
    message = repetition_feedback(samples)
    assert message["tool"] == tool and message["count"] == 3
    assert all(rows[0]["name"] == tool for _, rows in samples)
    assert "HANDOFF" not in json.dumps(message)


async def test_real_model_input_warns_after_two_without_blocking(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "repetition.sqlite3")
    replay = Replay()
    wires = []
    calls = ("read_observation", {})
    seen = []

    def respond(ctx):
        nonlocal calls
        n = len(wires)
        feedback = ctx.get("repetition_feedback")
        if n == 1:
            return [READ]
        if n == 2:
            [read] = feedback_from_wire(ctx, wires[-1])
            window = read["result"]
            calls = ("read_observation", {
                "purpose": "Verify output.",
                "observation": window["observation_id"],
                "byte_range": [0, len(window["text"].encode())],
            })
        if n < 5:
            assert feedback is None if n < 4 else feedback["count"] == 2
            return [calls]
        if n == 5:
            assert feedback["tool"] == "read_observation" and feedback["count"] == 3
            seen.append(feedback)
            return [calls]  # Advisory: the fourth call still executes normally.
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, environment=replay.environment(),
                   host_policy=READ_POLICY,
                   allow_model_raw_output=True)
    assert seen and replay.reads == 1
    with store.transaction(write=False) as tx:
        actions = [row for row in tx.diagnosis_events(CASE)
                   if row.get("kind") == "action" and row.get("name") == "read_observation"]
        assert len(actions) == 4 and all(row["outcome"] == "EXECUTED" for row in actions)


@pytest.mark.parametrize("tool", list(ACTIONS))
def test_communication_failures_and_accepted_request_facts(tool):
    args = {field: [] if field == "references" else "example"
            for field in ACTIONS[tool].model_fields}

    def detect(outcome, *, changed_error=False):
        trials = []
        for turn in "abc":
            reply, [action] = exchange(turn, tool, args)
            action["outcome"] = outcome
            if outcome != "ACCEPTED":
                action["reason_code"] = "INVALID_ACTION" if changed_error and turn == "c" else "POLICY_DENIED"
            trials.append((reply, [action]))
        return repetition_feedback(trials)

    assert detect("REJECTED")["tool"] == tool
    assert detect("FAILED")["tool"] == tool
    if tool == "request":
        assert detect("ACCEPTED")["count"] == 3
        assert "Equivalent REQUEST" in detect("ACCEPTED")["reason"]
    else:
        assert detect("ACCEPTED") is None
    assert detect("REJECTED", changed_error=True) is None


async def test_repeated_finish_rejections_warn_without_blocking_correction(tmp_path, monkeypatch):
    from test_runtime_p2a import ABSTAIN, finish

    store = SQLiteDomainStore(tmp_path / "finish.sqlite3")
    wires = []

    def respond(ctx):
        n = len(wires)
        feedback = ctx.get("repetition_feedback")
        if n <= 2 or n == 7:
            assert feedback is None
        else:
            assert feedback["tool"] == "finish_diagnosis" and feedback["count"] == n - 1
        if 2 <= n <= 6:
            [rejected] = feedback_from_wire(ctx, wires[-1])
            [detail] = rejected["detail"]
            assert detail["field_path"] == "results"
            assert "save_diagnosis" in detail["message"]
        if n <= 5:
            return [("finish_diagnosis", {"note": "First attempt." if n == 1 else "Missing proposal."})]
        if n == 6:
            return [ABSTAIN]
        return [finish(feedback_from_wire(ctx, wires[-1]))]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    with store.transaction(write=False) as tx:
        attempts = [e for e in tx.diagnosis_events(CASE)
                    if e["kind"] == "action" and e["name"] == "finish_diagnosis"]
    assert [e["outcome"] for e in attempts] == ["REJECTED"] * 5 + ["ACCEPTED"]
    assert all(e["reason_code"] == "FINISH_PROPOSAL_REQUIRED" for e in attempts[:-1])


def batch(turn, pattern):
    calls, events = [], []
    for index, command in enumerate(pattern):
        args = {"device": "EXAMPLE", "command": command, "purpose": f"Check {turn}."}
        reply, [event] = exchange(str(turn), "read_cli", args, error="COMMAND_FAMILY_DENIED")
        call = reply["tool_calls"][0]
        call["id"] = f"{turn}-{index}"
        calls.append(call)
        events.append(event)
    return {"tool_calls": calls}, events


@pytest.mark.parametrize(("patterns", "counts"), [
    (["A", "A", "A"], [3]), (["AAAB"] * 3, [9, 3]), (["AB"] * 3, [3, 3]),
    (["AB", "CA", "BDA"], [2, 3]), (["AB", "BA", "AB"], [3, 3]),
    (["A", "B", "A", "C", "A"], [3]),
])
def test_single_action_counts_across_batches(patterns, counts):
    history = [batch(i, p) for i, p in enumerate(patterns)]
    hint = repetition_feedback(history)
    assert [row["count"] for row in hint.get("actions", [hint])] == counts
    assert "EXAMPLE" not in json.dumps(hint)
    assert "HANDOFF" not in json.dumps(hint)


def test_incomplete_or_changed_action_only_breaks_its_own_series():
    for change in ("progress", "error", "incomplete"):
        reply, events = batch(2, "AB")
        if change == "progress":
            events[1].update(outcome="EXECUTED", result={"status": "SUCCEEDED"})
        elif change == "error":
            events[1]["reason_code"] = "OTHER"
        else:
            events.pop()
        history = [batch(1, "AB"), (reply, events), batch(3, "AB")]
        assert repetition_feedback(history)["count"] == 3


async def test_gda_repeated_denied_batch_warns_without_forcing_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "batch.sqlite3")
    replay = Replay()
    wires = []

    def respond(ctx):
        n = len(wires)
        hint = ctx.get("repetition_feedback")
        if n <= 2 or n > 6:
            assert hint is None
        else:
            assert hint["kind"] == "REPEATED_TOOL_BATCH"
            assert [item["count"] for item in hint["actions"]] == [n - 1] * 2
            assert [item["last_tool_call_id"] for item in hint["actions"]] == ["call-0", "call-1"]
            assert "HANDOFF" not in json.dumps(hint)
        if n <= 5:
            return [("read_cli", {**READ[1], "command": command})
                    for command in ("display version", "display clock")]
        return [READ] if n == 6 else [WAIT]  # A different authorized action is still executable.

    await diagnose(store, monkeypatch, respond, root=GDA, submitted=wires,
                   environment=replay.environment(), host_policy=READ_POLICY,
                   )
    assert replay.reads == 1 and len(wires) >= 7
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0


def history_branch(archive, tmp_path):
    from test_interaction_history_completion import copy_history_fixture
    path = tmp_path / "history.db"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source, sqlite3.connect(path) as db:
        copy_history_fixture(source, db)
    return SQLiteDomainStore(path, read_only=True)


def test_recorded_q37_already_visible_read_batches(tmp_path):
    trace = os.environ.get("ANTHILL_Q37_CACHE_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q37_CACHE_TRACE to replay the cached-read Q37 trace.")
    archive = (Path(trace) / "state.sqlite3").resolve()
    store = history_branch(archive, tmp_path)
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
            hint = repetition_feedback(history)
            n = len(history)
            if n == 1:
                assert hint is None
                continue
            assert hint["kind"] == "REPEATED_TOOL_BATCH"
            assert [item["count"] for item in hint["actions"]] == [n] * 4
            assert all(item["status"] == "ALREADY_VISIBLE" for item in hint["actions"])
        assert len(history) == 18  # The archived loop contains 72 reused CLI calls.


@pytest.mark.parametrize("root", ["diagnosis.scoping", GDA])
async def test_no_progress_read_batches_in_native_model_input(tmp_path, monkeypatch, root):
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
        if root != GDA and ctx["capability"] == GDA:
            return [WAIT]
        if 3 <= n <= 7:
            assert hint["kind"] == "REPEATED_TOOL_BATCH"
            assert [item["count"] for item in hint["actions"]] == [n - 1] * 4
            assert all(item["new_material"] is False for item in hint["actions"])
        else:
            assert hint is None
        if n == 2:
            assert all(not {"physical_reads", "reused"} & row["result"].keys()
                       for row in feedback_from_wire(ctx, wires[-1]))
        if 3 <= n <= 7:
            visible = feedback_from_wire(ctx, wires[-1])
            assert len(visible) == 4
            for row in visible:
                result = row["result"]
                assert "physical_reads" not in result and result["reused"]
                if n <= 5:
                    assert "raw_delivery" not in result and result["text"].endswith("route recorded\n")
                else:
                    assert result["raw_delivery"] == "ALREADY_VISIBLE" and "text" not in result
                    assert result["status"] == "SUCCEEDED" and result["output_complete"]
            if n >= 6:
                assert all(item["status"] == "ALREADY_VISIBLE" for item in hint["actions"])
                before = json.dumps(wires[4]["messages"]).count("route recorded")
                assert json.dumps(wires[-1]["messages"]).count("route recorded") == before > 0
            if root == GDA and n >= 5:
                assert ctx["stall_feedback"]["repeated_rounds"] == n - 2
        if root != GDA and n in (5, 6):
            assert ctx["stall_feedback"]["remaining_corrections"] == 7 - n
        if root != GDA and n == 7:
            assert ctx["handoff"]["reason_code"] == "SCOPING_STALLED"
            return [("handoff", {"receiver": GDA, "references": []})]
        if n <= 6:
            # The same four cache hits in a different order are still the same batch.
            return [ask(device) for device in (devices[::-1] if n == 2 else devices)]
        if n == 7:
            return [ask(devices[0], alternative)]
        if n == 8:
            [row] = feedback_from_wire(ctx, wires[-1])
            assert not {"physical_reads", "reused"} & row["result"].keys()
        return [WAIT]

    _, _, physical = await run_captures(
        store, monkeypatch, respond, captures, root=root,
        submitted=wires, allow_model_raw_output=True,
        question=f"Destination 192.0.2.10 is unreachable from {devices[0]}.",
    )
    expected = [(device, command) for device in devices]
    if root == GDA:
        expected.append((devices[0], alternative))
        assert len(wires) >= 8
    else:
        assert len(wires) == 9
    assert physical == expected
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == int(root != GDA)


def test_cached_batch_streak_resets_on_new_material_or_delivery():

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

    history = [history_entry(str(i)) for i in range(5)]
    assert [a["count"] for a in repetition_feedback(history)["actions"]] == [5, 5]
    for update in (
        {"raw_delivery": "ATTACHED"},
        {"physical_reads": 1, "reused": False},
        {"material_ref": "span:different"},
        {"observation_id": "obs:different"},
    ):
        changed = history_entry("2")
        changed[1][0]["result"].update(update)
        hint = repetition_feedback([*history[:2], changed])
        assert hint["tool"] == "read_cli" and hint["count"] == 3
        next_hint = repetition_feedback([*history[:2], changed, *history[3:]])
        assert next_hint["actions"][1]["count"] == 5
        replaced = "material_ref" in update or "observation_id" in update
        assert next_hint["actions"][0]["count"] == (2 if replaced else 3)


def test_q37_exact_interleaved_history_and_terminal_error(tmp_path):
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT for the Q37 interrupted cycles.")
    path = Path(root).resolve() / "20261214-095450-Q37" / "state.sqlite3"
    with sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        case, = db.execute("SELECT case_id FROM cases").fetchone()
    with history_branch(path, tmp_path).transaction(write=False) as tx:
        log = tx.diagnosis_events(case)
        for actor in ("diagnosis.scoping", "diagnosis.general"):
            history = tx.history(case, actor)

            def after(n, history=history, actor=actor):
                last = history[n-1][1][-1]
                cutoff = log.index(last) + 1
                return repetition_feedback(history[:n], journal=log[:cutoff], actor=actor)

            if actor == "diagnosis.scoping":
                for turn, counts in [(16, [2, 3]), (18, [4, 5]), (20, [5, 6]), (34, [16, 17])]:
                    notices = after(turn)["actions"]
                    assert [n["count"] for n in notices] == counts
                    assert all(n["status"] == "ALREADY_VISIBLE" for n in notices)
                    assert not any(n["new_material"] for n in notices)
                    assert [n["last_tool_call_id"] for n in notices] == [
                        c["id"] for c in history[turn-1][0]["tool_calls"]
                    ]
                denial = after(19)
                assert denial["count"] == 2 and denial["reason_code"] == "COMMAND_FAMILY_DENIED"
                assert [n["count"] for n in after(31)["actions"]] == [5, 3]
                assert after(42)["count"] == 3
            else:
                assert after(15) is None
                for count in range(2, 12):
                    item = after(14 + count)
                    assert item["tool"] == "finish" and item["count"] == count
                    assert item["reason_code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
                    assert item["field_path"] == item["repair"] == "basis[6]"
                    detail = history[13 + count][1][-1]["detail"][0]
                    assert "basis[6]" in item["reason"] and detail["next_step"] in item["guidance"]


async def test_q58_repeated_save_status_on_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "save.db")
    changed = ("save_diagnosis", {"kind": "ABSTAIN", "reason": "The required capture is missing."})
    steps = iter([[ABSTAIN], [ABSTAIN], [ABSTAIN], [changed],
                  [("finish_diagnosis", {"results": ["R2"]})]])
    submitted = []
    result, wires = await diagnose(store, monkeypatch, lambda _: next(steps), submitted=submitted)
    assert result.status == "ABSTAINED"
    saved = [e["ref"] for e in result.diagnosis_trace if e["kind"] == "result_proposed"]
    assert saved == ["R1", "R2"]

    # Inspect the index separately. Merging the native receipt would mask a missing status.
    expected = [("R1", "SAVED"), ("R1", "UNCHANGED"), ("R1", "UNCHANGED"), ("R2", "SAVED")]
    for i, (ref, status) in enumerate(expected, 1):
        [receipt] = wires[i]["projection"]["feedback"]
        native = json.loads(submitted[i]["messages"][-2]["content"])
        assert native["result"] == ref and native["status"] == status
        assert receipt["status"] == status and "result" not in receipt
        if status == "SAVED":
            assert "repetition_feedback" not in wires[i]
        else:
            hint = wires[i]["repetition_feedback"]
            assert hint["tool"] == "save_diagnosis" and hint["count"] == i
            assert hint["outcome"] == "EXECUTED" and hint["status"] == "UNCHANGED"
            assert "finish_diagnosis" in hint["guidance"]


def test_rejected_save_keeps_its_error_without_finish_advice():
    history = [exchange(turn, "save_diagnosis", {}, error="INVALID_ACTION") for turn in ("a", "b")]
    hint = repetition_feedback(history)
    assert hint["status"] == "REJECTED" and hint["reason_code"] == "INVALID_ACTION"
    assert "finish_diagnosis" not in hint.get("guidance", "")


def test_finish_feedback_keeps_distinct_names_for_the_same_error():
    args = {"results": ["R1"]}
    code = "DIAGNOSIS_BASIS_NOT_DELIVERED"
    history = [exchange("a", "finish", args, error=code),
               exchange("b", "finish_diagnosis", args, error=code)]
    assert repetition_feedback(history) is None
    item = repetition_feedback([*history, exchange("c", "finish_diagnosis", args, error=code)])
    assert item["tool"] == "finish_diagnosis" and item["count"] == 2
    assert item["repair"] == "Result"
    assert "unchanged" in item["reason"] and "save_diagnosis" in item["guidance"]


async def test_interleaving_on_actual_sdk_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "interleaved.db")
    replay, wires = Replay(), []
    pattern = "AAAB" * 3
    seen = []

    def respond(ctx):
        turn = len(wires) - 1
        notice = ctx.get("repetition_feedback")
        if turn > len(pattern):
            assert notice is None
            return [WAIT]
        if turn:
            prev = pattern[turn-1]
            n = pattern[:turn].count(prev)
            if n > 1:
                assert notice["count"] == n and notice["tool"] == "read_cli"
                assert notice["reason_code"] == "COMMAND_FAMILY_DENIED"
                assert notice["last_tool_call_id"] == "call-0"
                seen.append((prev, n))
            else:
                assert notice is None
        if turn == len(pattern):
            return [WAIT]
        command = "display version" if pattern[turn] == "A" else "display clock"
        return [("read_cli", {**READ[1], "command": command,
                               "purpose": f"Verification attempt {turn}"})]

    await diagnose(store, monkeypatch, respond, root=GDA, submitted=wires,
                   environment=replay.environment(), host_policy=READ_POLICY,
                   )
    assert seen[-2:] == [("A", 9), ("B", 3)]
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0
        actions = [e for e in tx.diagnosis_events(CASE)
                   if e["kind"] == "action" and e["name"] == "read_cli"]
        assert len(actions) == len(pattern)


@pytest.mark.parametrize("field", ["references", "results"])
def test_only_referenced_changes_break_series_including_indirect_result_sources(field):
    actor = "diagnosis.general"
    code = "DIAGNOSIS_BASIS_NOT_DELIVERED"
    history = [exchange(turn, "finish_diagnosis", {field: ["R99"]}, error=code)
               for turn in "abc"]
    actions = [dict(row, kind="action", actor=actor, ordinal=0) for _, [row] in history]
    saved = dict(kind="result_proposed", actor=actor, ref="R99",
                 proposal={"basis": ["E1"], "hypothesis": "hyp:a@1"})

    def detect(*changes):
        log = [saved, actions[0], actions[1], *changes, actions[2]]
        return repetition_feedback(history, journal=log, actor=actor)

    def revision(ref):
        return dict(kind="cognition_committed", payload={"hypotheses": [{"ref": ref, "version": 2}],
                                                       "claims": [], "relations": []})

    delivery = dict(kind="material_delivered", actor=actor, refs=["E1"])
    assert detect(revision("hyp:b"), delivery | {"refs": ["E2"]})["count"] == 3
    assert detect(delivery | {"actor": "diagnosis.verifier"})["count"] == 3
    assert detect(revision("hyp:a")) is None
    assert detect(delivery) is None
    assert detect(saved | {"ref": "R100"}) is None
    assert detect(dict(kind="invoked", actor=actor, basis={"execution": "changed-policy"})) is None
    corrected = exchange("d", "finish_diagnosis", {field: ["R100"]}, error=code)
    assert repetition_feedback([*history, corrected]) is None


def test_epoch_change_drops_only_older_executions():
    history = [batch(i, "A") for i in range(4)]
    journal = []
    for i, (_, [event]) in enumerate(history):
        journal.extend([
            dict(kind="invoked", actor="agent", basis={"execution": "old" if i < 2 else "current"}),
            dict(event, kind="action", actor="agent", ordinal=0),
        ])
        hint = repetition_feedback(
            history[:i+1], journal=journal, actor="agent", execution="current",
        )
        if i < 3:
            assert hint is None
    assert hint["count"] == 2


@pytest.mark.parametrize("pin", ["hyp:a@1", "H1@1"])
def test_new_evidence_for_requested_target_and_unchanged_topology_output(pin):
    def query(turn):
        return exchange(turn, "query_topology", {},
                        result={"nodes": [{"id": "A", "type": "device"}], "edges": [], "_selection_version": turn})
    assert repetition_feedback([query("a"), query("b")])["count"] == 2
    history = [exchange(t, "request", {"receiver": "verifier", "references": [pin],
                                       "content": "Check this target."}) for t in "ab"]
    for _, [e] in history:
        e.update(kind="action", actor="agent", ordinal=0, outcome="ACCEPTED", request_id="r:same")
    for target, expected in (("hyp:a@1", None), ("hyp:b@1", 2)):
        change = dict(kind="read_attribution", actor="agent",
                      hypothesis_refs=[target], observation_id="obs:new")
        log = [history[0][1][0], change, history[1][1][0]]
        notice = repetition_feedback(history, journal=log, actor="agent",
                                     cognition_ids={"hyp:a": "H1", "hyp:b": "H2"})
        assert (notice or {}).get("count") == expected


def test_same_permission_error_requires_same_admission_conditions():
    history = [batch(i, "A") for i in range(3)]
    for _, [event] in history:
        event["detail"] = [{"stage": "HOST_ADMISSION", "reason": "Choose a permitted command.",
                            "allowed_commands": ["first"]}]
    assert repetition_feedback(history)["count"] == 3
    history[-1][1][0]["detail"][0]["allowed_commands"] = ["second"]
    assert repetition_feedback(history) is None


def test_invalid_legacy_fields_do_not_match_current_calls():
    for name, current, obsolete in (
        ("read_cli", {"device": "EXAMPLE"}, {"device": "EXAMPLE", "evidence_refs": []}),
        ("finish_diagnosis", {"results": ["R1"]}, {"references": ["R1"]}),
    ):
        history = [exchange("a", name, obsolete, error="POLICY_DENIED"),
                   exchange("b", name, current, error="POLICY_DENIED")]
        assert repetition_feedback(history) is None
