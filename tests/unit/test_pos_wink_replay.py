"""Prefix and archive safety tests for the historical PoS/Wink CLI."""

import json
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from anthill.context.pos_wink import Receipt, short_repeat
from scripts.replay_pos_wink import load_archive, main, replay


def _archive():
    journal = []
    replies = {}
    recipients = {"r1": "verifier"}

    def add(kind, **fields):
        seq = len(journal) + 1
        journal.append((seq, {"kind": kind, **fields}))
        return seq

    add("initialized", runtime={"commit": "example", "package_sha256": "test"})
    add("cognition_committed", payload={"hypotheses": [{"ref": "h", "version": 1}]})
    add("agent_created", actor="verifier", task_id="task", hypothesis_id="h")
    sent = add("sent", actor="general", message_id="r1")

    def turn(n, *, previous=False, end=2, selected=(), expected=1, retry=False,
             visible=True, execution="same-authorization"):
        actor = "verifier"
        turn_id = f"turn{n}"
        reference = f"O:0:{end}"
        raw = {
            "observation_id": "O", "stream": "stdout", "start_byte": 0, "end_byte": end,
            "_archive_digest": "archive", "_source_digest": "same-version",
            "_slice_digest": f"digest-{end}", "byte_range": [0, end],
            "status": "OK", "_redelivered": previous, "text": "archived operational log",
        }
        add("invoked", actor=actor, turn=turn_id, selected=selected,
            basis={"execution": execution,
                   "presentation": {"resident": [["O", "stdout", 0, end, reference]]}})
        if n == 1:
            add("delivery", actor=actor, turn=turn_id, confirmed=[sent])
        payload = {"actor": actor, "turn": turn_id, "role": "diagnosis.verifier"}
        if retry:
            add("provider_request", payload=payload | {"attempt": 1})
            add("provider_failure", payload=payload | {"attempt": 1})
        attempt = 2 if retry else 1
        add("provider_request", payload=payload | {"attempt": attempt})
        add("provider_response", payload=payload | {"attempt": attempt})
        add("material_delivered", actor=actor, turn=turn_id,
            raw_spans=[reference] if visible else [])
        add("response", actor=actor, turn=turn_id, outcome="ACTIONS")
        add("action", actor=actor, turn=turn_id, ordinal=0, name="read_observation",
            outcome="EXECUTED", result=raw)
        call = {"function": {"name": "read_observation", "arguments": json.dumps(
            {"observation": "O", "byte_range": [0, end], "purpose": f"wording {n}"}
        )}}
        replies[turn_id] = {"tool_calls": [call] * expected}

    return journal, replies, recipients, add, turn


def test_replay_detects_at_committed_end_and_never_claims_historical_delivery():
    journal, replies, recipients, _, turn = _archive()
    turn(1)
    turn(2, previous=True)
    prefix, _ = replay(journal, replies, recipients, {"run": "test"})
    assert prefix[-1]["candidate"]
    assert prefix[-1]["historical_followup"] == "none_after_candidate"
    turn(3, end=3)
    turn(4, end=3, previous=True)
    rows, summary = replay(journal, replies, recipients, {"run": "test"})
    assert summary["candidate_calls"] == [2, 4]
    assert rows[1]["historical_followup"] == 3
    assert not rows[2]["candidate"] and rows[2]["material_new"]
    assert rows[3]["historical_followup"] == "none_after_candidate"
    assert summary["delivered"] == summary["attempted"] == summary["full_pos_scored"] == 0
    assert not any(row["delivered"] for row in rows)
    assert "archived operational log" not in json.dumps(rows)


def test_replay_retry_is_not_a_second_sample_and_half_batch_breaks_adjacency():
    journal, replies, recipients, _, turn = _archive()
    turn(1)
    turn(2, previous=True, expected=2)
    turn(3, previous=True, retry=True)
    turn(4, previous=True)
    rows, summary = replay(journal, replies, recipients, {"run": "test"})
    assert summary["model_calls"] == 5
    assert summary["candidate_calls"] == [5]
    assert not rows[1]["complete_batch"] and not rows[2]["complete_batch"]


def test_new_request_input_or_version_never_uses_previous_batch():
    journal, replies, recipients, add, turn = _archive()
    turn(1)
    turn(2, previous=True, selected=[10])
    add("cognition_committed", payload={"hypotheses": [{"ref": "h", "version": 2}]})
    turn(3, previous=True)
    turn(4, previous=True)
    rows, summary = replay(journal, replies, recipients, {"run": "test"})
    assert not summary["candidate_calls"]
    assert rows[1]["suppression_reason"] == "new_message"
    assert rows[2]["suppression_reason"] == "assignment_or_version_unknown"


def test_restoring_an_evicted_window_not_repeat_but_can_be_the_next_repeat_anchor():
    journal, replies, recipients, _, turn = _archive()
    turn(1)
    turn(2, previous=True, visible=False)
    turn(3, previous=True)
    rows, summary = replay(journal, replies, recipients, {"run": "test"})
    assert summary["candidate_calls"] == [3]
    assert rows[1]["material_new"] is None
    assert not rows[1]["candidate"]


def test_returning_to_an_old_snapshot_does_not_bridge_the_middle_turn():
    journal, replies, recipients, _, turn = _archive()
    turn(1)
    turn(2, previous=True, execution="different-authorization")
    turn(3, previous=True)
    turn(4, previous=True)
    _, summary = replay(journal, replies, recipients, {"run": "test"})
    assert summary["candidate_calls"] == [4]


def test_task_book_abstraction_reproduces_the_expected_boundaries():
    path = Path(__file__).parents[1] / "fixtures/anthill_pos_wink_cases.json"
    case = json.loads(path.read_text(encoding="utf-8-sig"))["Q37_excerpt"]
    expected = case["expected"]
    previous, detected, protected, tail = (), [], [], Counter()
    with_turn = [row[0] for row in case["turns"]]
    for turn, *encoded in case["turns"]:
        values = [entry.split(":", 1) for entry in encoded]
        current = tuple(
            Receipt(key, (kind == "D", key), repeat=kind == "O", denied=kind == "D")
            for kind, key in values
        )
        if short_repeat(previous, current):
            detected.append(turn)
        if turn in expected["protected_new_windows"]:
            assert any(kind == "N" for kind, _ in values) and turn not in detected
            protected.append(turn)
        if 75 <= turn <= 80:
            tail.update(kind for kind, _ in values)
        previous = current
    assert detected == expected["adjacent_repeat_ends"]
    assert with_turn[with_turn.index(detected[0]) + 1] == expected["first_next_turn"]
    assert protected == expected["protected_new_windows"]
    assert dict(tail) == expected["tail_75_80"]
    assert with_turn[-1] == expected["no_followup_after"]


def test_archive_consistency_and_no_output_overwrite(tmp_path):
    journal, _, _, _, _ = _archive()
    run = tmp_path / "historical"
    run.mkdir()
    with sqlite3.connect(run / "state.sqlite3") as db:
        db.executescript(
            "CREATE TABLE cases (case_id TEXT);"
            "CREATE TABLE diagnosis_events (case_id TEXT,sequence INT,payload TEXT);"
            "CREATE TABLE model_turns (case_id TEXT, turn TEXT, reply TEXT, finished INT);"
            "CREATE TABLE messages (case_id TEXT,message_id TEXT,receiver TEXT,primitive TEXT);"
        )
        db.execute("INSERT INTO cases VALUES ('case')")
        db.executemany("INSERT INTO diagnosis_events VALUES ('case',?,?)",
                       [(seq, json.dumps(event)) for seq, event in journal])
    result = run / "historical.json"
    payload = {"case_id": "case", "diagnosis_trace": [event for _, event in journal]}
    result.write_text(json.dumps(payload), encoding="utf-8")
    (run / "public_question.json").write_text('{"scenario_id":"demo"}', encoding="utf-8")
    original = (run / "state.sqlite3").read_bytes()
    assert load_archive(run)[0] == journal
    out = tmp_path / "replay"
    main(["--run-dir", str(run), "--out", str(out)])
    assert (out / "rounds.jsonl").is_file()
    assert json.loads((out / "summary.json").read_text(encoding="utf-8"))["events"] == len(journal)
    with pytest.raises(SystemExit):
        main(["--run-dir", str(run), "--out", str(out)])
    with pytest.raises(SystemExit):
        main(["--run-dir", str(run), "--out", str(run / "output")])
    assert original == (run / "state.sqlite3").read_bytes()
    result.write_text(json.dumps(payload | {"diagnosis_trace": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="ordered SQLite event"):
        load_archive(run)
