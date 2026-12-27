"""The agreed formula vectors and ordered, read-only receipt equivalence."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.pos_wink import (
    MIN_WINDOW,
    WINDOW,
    Receipt,
    Sample,
    World,
    receipt,
    score,
    short_repeat,
    suppression,
)
from anthill.host.pos_wink import _receipts

FIXTURE = Path(__file__).parents[1] / "fixtures/anthill_pos_wink_cases.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))


def world(values):
    return World(frozenset({"entity"}), frozenset(values), frozenset({"relation"}))


@pytest.mark.parametrize("vector", CASES["vectors"], ids=lambda row: row["id"])
def test_formula_vectors(vector):
    samples = [Sample(world(row["full_state"]), world(row["focus_state"]),
                      frozenset(row["E"]), frozenset(row["A"]), row["u"])
               for row in vector["rows"]]
    actual = score(samples)
    expected = vector["expected"]
    assert actual.pattern == expected["pattern"]
    if "valid_count" in expected:
        assert actual.valid == expected["valid_count"] and actual.h is None
        return
    assert actual.valid == 8
    assert actual.lag == expected["lag"]
    for field in ("P_E", "P_A", "S", "R", "H"):
        assert getattr(actual, field.lower()) == pytest.approx(expected[field], abs=1e-9)


def test_unknown_and_empty_focus_cannot_manufacture_recurrence():
    empty = World(frozenset(), frozenset(), frozenset())
    samples = [Sample(world(["same"]), empty, frozenset({"e"}), frozenset(), 0)] * 8
    actual = score(samples)
    assert actual.valid == 0 and actual.r is None and actual.pattern is None
    assert score([replace(samples[0], focus=None)] * 8).pattern is None


@pytest.mark.parametrize("length", range(1, 10))
def test_live_score_uses_actual_known_history_and_caps_at_eight(length):
    w = world(["stable"])
    idle = Sample(w, w, frozenset({"gap"}), frozenset(), 0)
    samples = [idle] * length + [replace(idle, progress=None), replace(idle, focus=None)]
    live = score(samples, minimum=MIN_WINDOW)
    assert live.valid == min(length, WINDOW)
    if length < 3:
        assert live.h is None and live.pattern is None
    else:
        assert (live.s, live.r, live.h, live.pattern) == (1, 1, 0, "Static")
    if length >= WINDOW:
        assert live == score(samples)


def test_early_window_does_not_infer_cycle_from_one_pair_or_bridge_replaced_gap():
    a, b = world(["a"]), world(["b"])
    first = Sample(a, a, frozenset({"a"}), frozenset(), 0)
    second = replace(first, full=b, focus=b)
    three = score([first, second, first], minimum=MIN_WINDOW)
    assert three.lag == 1 and three.r == 0 and three.pattern != "Cycle"
    four = score([first, second, first, second], minimum=MIN_WINDOW)
    assert four.lag == 2 and four.r == 1 and four.pattern == "Cycle"
    revised = replace(first, epistemic=frozenset({"other"}), progress=1)
    change = score([first, first, revised], minimum=MIN_WINDOW)
    assert change.h == 1 and change.pattern is None
    assert change.s == pytest.approx(2 / 3)


def test_ordered_receipt_equivalence_and_suppression():
    x = Receipt("read:x", ("span", "O1", "stdout", 0, 24, "blob"), repeat=True)
    y = Receipt("read:y", ("denied", "COMMAND_FAMILY_DENIED"), denied=True)
    assert short_repeat((x, y), (x, y))
    assert not short_repeat((x, y), (y, x))
    assert not short_repeat((x, y), (x, replace(y, identity="read:z")))
    assert not short_repeat((x, y), (replace(x, result=("span", "O1", "stdout", 0, 36, "blob")), y))
    assert not short_repeat((x, y), (replace(x, repeat=False), y))
    assert not short_repeat((x, y), (replace(x, blocked=True), y))
    assert not short_repeat((x, y), (x, y, x))
    assert not short_repeat((), ())
    assert short_repeat((replace(x, repeat=False, blocked=True),), (x,))
    assert not short_repeat((x,), (replace(x, blocked=True),))


def test_cooldown_and_cap_count_delivered_suggestions():
    assert suppression((), 5) is None
    assert suppression((5,), 6) == "COOLDOWN"
    assert suppression((5,), 7) is None
    assert suppression((5, 7), 67) == "REMINDER_LIMIT"


def test_receipt_ignores_delivery_label_but_not_evidence_version():
    action = {"name": "read_observation", "outcome": "EXECUTED", "result": {
        "status": "OK", "observation_id": "O1", "stream": "stdout", "start_byte": 0, "end_byte": 10,
        "_archive_digest": "archive-version", "_slice_digest": "slice", "raw_delivery": "ATTACHED",
    }}
    first = receipt(action, "read:x")
    result = action["result"]
    rep = receipt({**action, "result": {**result, "raw_delivery": "ALREADY_VISIBLE"}}, "read:x")
    changed = receipt({**action, "result": {**result, "_archive_digest": "new-version"}}, "read:x")
    assert first and rep and changed and first.result == rep.result != changed.result
    assert not short_repeat((first,), (changed,))


def test_restore_an_evicted_window_is_not_a_repeat_but_next_resident_read_is():
    material = Ranges([Span(Source("case:test", "O1", "version", "stdout"), 0, 10)])
    call = {"function": {"name": "read_observation", "arguments": '{"observation":"O1"}'}}
    action = {"actor": "A1", "turn": "t1", "ordinal": 0, "name": "read_observation",
              "outcome": "EXECUTED", "result": {
                  "status": "OK", "observation_id": "O1", "stream": "stdout",
                  "start_byte": 0, "end_byte": 10, "_archive_digest": "version",
                  "text": "test data!",
              }}

    def examine(visible):
        basis = SimpleNamespace(visible=visible, seen=material, pending=Ranges(), supplement=False)
        return _receipts(None, "case:test", [call], [action], basis,
                         lambda _, _case, _action, prior: material - prior.visible)

    restored, fresh = examine(Ranges())
    assert not fresh and restored[0].blocked and not restored[0].repeat
    assert not short_repeat(restored, restored)
    resident, fresh = examine(material)
    assert not fresh and resident[0].repeat and not resident[0].blocked
    assert short_repeat(restored, resident)

@pytest.mark.parametrize(
    ("case", "expected"),
    [("proper", True), ("too_short", False), ("one_restore", False),
     ("new_material", False), ("changed_gap", False), ("adjacent_only", False)],
)
def test_composite_stall_requires_stable_judgment_and_nonadjacent_revisits(case, expected):
    from anthill.context import pos_wink

    x, y, z = (("span", key, "stdout", 0, 9, "archive", None) for key in "xyz")
    warm = [(None, frozenset({key}), frozenset()) for key in (x, y, z)]
    same = ("path might be blocked", "no return route confirmation")
    rounds = [(same, frozenset({key}), frozenset({key})) for key in (x, y, z, x)]
    if case == "too_short":
        rounds.pop()
    if case == "one_restore":
        rounds = [(same, windows, revisits if i == 3 else frozenset())
                  for i, (_, windows, revisits) in enumerate(rounds)]
    if case == "new_material":
        rounds[2] = (None, frozenset({z}), frozenset())
    if case == "changed_gap":
        rounds[-1] = ((same[0], "return route confirmed"), *rounds[-1][1:])
    if case == "adjacent_only":
        warm = []
        rounds = [(same, frozenset({key}), frozenset({key}) if i in {1, 3} else frozenset())
                  for i, key in enumerate((x, x, y, y))]
    assert pos_wink.stalled_investigation(warm + rounds) is expected


def _mixed_fixture(turn):
    # Deliberately repeat exactly one authenticated window, then a fresh empty
    # observation for the same probe. Only the first item is a span receipt.
    reply = {"content": "<assessment>Undetermined</assessment><gap>Check path</gap>"}
    reply["tool_calls"] = [
        {"id": f"span-{turn}", "function": {
            "name": "read_observation",
            "arguments": json.dumps({"observation": "O1", "purpose": f"Check {turn}"}),
        }},
        {"id": f"empty-{turn}", "function": {
            "name": "read_cli",
            "arguments": json.dumps({"device": "SYNTHETIC", "command": "show probe",
                                     "purpose": f"Probe {turn}", "hypothesis_refs": ["H1@1"]}),
        }},
    ]
    actions = [
        {"ordinal": 0, "actor": "A3", "turn": turn, "name": "read_observation",
         "outcome": "EXECUTED", "result": {"status": "OK", "observation_id": "O1",
                                           "next_byte": 10}},
        {"ordinal": 1, "actor": "A3", "turn": turn, "name": "read_cli",
         "outcome": "EXECUTED", "result": {
             "status": "SUCCEEDED", "cli_status": "EMPTY_OUTPUT", "truncated": False,
             "error_code": "EMPTY_OUTPUT", "raw_delivery": "ARCHIVE_SOURCE_UNAVAILABLE",
             "observation_id": f"O{turn + 10}", "request": {
                 "case_id": "case:test", "request_id": f"probe:{turn}", "task_ref": "Q1",
                 "device": "SYNTHETIC", "command": "show probe",
             },
         }},
    ]
    span = Receipt("read:O1", ("span", "O1", "stdout", 0, 10, "archive", "slice"),
                   repeat=True, complete=True, seen=True)
    return reply, actions, (span, None)


@pytest.mark.parametrize("defect", [
    "only_empty", "unknown_action", "rejected", "timeout", "command_error",
    "adapter_error", "body", "refresh", "unconfirmed", "half_batch", "no_gap",
    "partial", "absent", "restored", "no_source", "not_seen", "wrong_request",
    "changed_authority", "bad_ordinal", "duplicate_call",
])
def test_mixed_investigation_rejects_unproven_round(defect):
    from anthill.host.pos_wink import _investigation_row

    reply, actions, rows = _mixed_fixture(2)
    calls = reply["tool_calls"]
    empty = actions[1]
    result = empty["result"]
    if defect == "only_empty":
        calls.pop(0)
        actions.pop(0)
        empty["ordinal"] = 0
        rows = (None,)
    if defect == "unknown_action":
        calls[1]["function"]["name"] = empty["name"] = "query_unknown"
    if defect in {"rejected", "timeout"}:
        empty["outcome"] = "REJECTED" if defect == "rejected" else "FAILED"
    if defect in {"command_error", "adapter_error"}:
        result["error_code"] = ("COMMAND_ERROR" if defect == "command_error"
                                else "CTBENCH_CLI_ERROR")
    if defect == "body":
        result["text"] = "nonempty"
    if defect == "refresh":
        args = json.loads(calls[1]["function"]["arguments"])
        calls[1]["function"]["arguments"] = json.dumps({**args, "refresh_reason": "explicit"})
    if defect == "unconfirmed":
        result["usage_uncertain"] = True
    if defect == "half_batch":
        calls.pop()
    if defect == "no_gap":
        reply["content"] = "<assessment>Unchanged</assessment>"
    if defect == "partial":
        rows = (replace(rows[0], complete=False), None)
    if defect == "absent":
        rows = (replace(rows[0], repeat=False), None)
    if defect == "restored":
        rows = (replace(rows[0], restored=True), None)
    if defect == "no_source":
        rows = (replace(rows[0], result=(*rows[0].result[:-2], None, "slice")), None)
    if defect == "not_seen":
        rows = (replace(rows[0], seen=False), None)
    if defect == "wrong_request":
        result["request"]["task_ref"] = "Q2"
    if defect == "bad_ordinal":
        empty["ordinal"] = 0
    if defect == "duplicate_call":
        calls[1]["id"] = calls[0]["id"]
    assert _investigation_row(
        reply, actions, rows, defect != "changed_authority",
        mixed_scope=("case:test", "Q1"),
    )[0] is None


@pytest.mark.parametrize("change", [
    None, "gap", "device", "command", "hypothesis", "order", "count", "page", "version", "digest",
])
def test_mixed_investigation_compares_full_ordered_batch(change):
    from anthill.context.pos_wink import stalled_investigation
    from anthill.host.pos_wink import _investigation_row

    history = []
    for turn in range(1, 6):
        reply, actions, rows = _mixed_fixture(turn)
        calls = reply["tool_calls"]
        if turn == 2:
            args = json.loads(calls[1]["function"]["arguments"])
            request = actions[1]["result"]["request"]
            if change == "gap":
                reply["content"] = "<assessment>Undetermined</assessment><gap>Different</gap>"
            if change in {"device", "command"}:
                args[change] = request[change] = "different"
            if change == "hypothesis":
                args["hypothesis_refs"] = ["H2@1"]
            calls[1]["function"]["arguments"] = json.dumps(args)
            if change == "order":
                calls.reverse()
                actions.reverse()
                for ordinal, action in enumerate(actions):
                    action["ordinal"] = ordinal
                rows = rows[::-1]
            if change == "count":
                calls.append({**calls[-1], "id": "another"})
                actions.append({**actions[-1], "ordinal": 2})
                rows = (*rows, None)
            if change in {"page", "version", "digest"}:
                altered = list(rows[0].result)
                index = {"page": 4, "version": 5, "digest": 6}[change]
                altered[index] = 11 if change == "page" else "other"
                rows = (replace(rows[0], result=tuple(altered)), None)
        assert all(receipt(a) is None for a in actions if a["name"] == "read_cli")
        history.append(_investigation_row(
            reply, actions, rows, turn > 1, mixed_scope=("case:test", "Q1"),
        ))
    assert not stalled_investigation(history[:4])
    assert stalled_investigation(history) is (change is None)


@pytest.mark.parametrize("scenario", [
    "complete", "visible_without_flag", "skill_only", "first_skill",
    "directory", "nonselected_skill",
    "wrong_skill", "wrong_section", "digest", "version", "truncated_skill",
    "partial", "restore", "no_span", "refresh", "wrong_range", "source_version",
    "duplicate_call", "wrong_ordinal", "outcome", "reason", "extra_write", "half_batch",
])
def test_visible_skill_read_batch_requires_exact_whole_input_proof(scenario):
    from anthill.host.pos_wink import _visible_skill_read_batch

    full = Ranges([Span(Source("case:test", "O1", "archive", "stdout"), 0, 8)])
    half = Ranges([Span(Source("case:test", "O1", "archive", "stdout"), 0, 4)])
    skill = {
        "status": "ALREADY_VISIBLE", "skill_id": "anonymous", "section_id": "SKILL",
        "skill_version": "1", "content_digest": "digest", "version_verified": False,
    }
    read = {
        "status": "OK", "observation_id": "O1", "stream": "stdout", "start_byte": 0,
        "end_byte": 8, "_archive_digest": "archive", "_slice_digest": "slice",
        "text": "data xyz", "next_byte": 8, "_selection_end_byte": 8,
        "_redelivered": True,
    }
    keys = {"visible_skills": [["anonymous", "SKILL", "1", None, "digest"]]}
    batches = [
        ("load_skill", {"skill_id": "anonymous"}, skill),
        ("read_observation", {"observation": "O1", "purpose": "Check the path"}, read),
    ]
    if scenario == "visible_without_flag":
        read["raw_delivery"] = "ALREADY_VISIBLE"
        del read["text"], read["_redelivered"]
    if scenario == "skill_only":
        batches.pop()
    if scenario == "first_skill":
        skill["status"] = "LOADED"
    if scenario == "directory":
        batches[0][1]["query"] = "lookup"
    if scenario == "nonselected_skill":
        keys.clear()
    if scenario in {"wrong_skill", "wrong_section", "digest", "version"}:
        skill[{
            "wrong_skill": "skill_id", "wrong_section": "section_id",
            "digest": "content_digest", "version": "skill_version",
        }[scenario]] = "different"
    if scenario == "truncated_skill":
        skill["truncated"] = True
    if scenario == "no_span":
        read.pop("_archive_digest")
    if scenario == "refresh":
        batches[1][1]["refresh_reason"] = "recheck"
    if scenario == "wrong_range":
        read["_selection_end_byte"] = 10
    if scenario == "source_version":
        read["_archive_digest"] = "other version"
    if scenario == "extra_write":
        batches.append(("record_claims", {}, {"status": "RECORDED"}))
    calls, actions = [], []
    for ordinal, (name, args, result) in enumerate(batches):
        calls.append({"id": f"call{ordinal}", "function": {
            "name": name, "arguments": json.dumps(args),
        }})
        actions.append({"actor": "V", "turn": "old", "ordinal": ordinal, "name": name,
                        "outcome": "EXECUTED", "result": result})
    if scenario == "duplicate_call":
        calls[1]["id"] = calls[0]["id"]
    if scenario == "wrong_ordinal":
        actions[1]["ordinal"] = 0
    if scenario == "outcome":
        actions[0]["outcome"] = "REJECTED"
    if scenario == "reason":
        actions[0]["reason_code"] = "INVALID_ARGUMENT"
    basis = SimpleNamespace(
        visible=half if scenario == "partial" else Ranges() if scenario == "restore" else full,
        seen=full, pending=Ranges(), supplement=False,
    )
    rows, _ = _receipts(None, "case:test", calls, actions, basis, lambda *args: Ranges())
    assert rows[0] is None
    if scenario == "half_batch":
        calls.pop()
    sign = _visible_skill_read_batch(
        {"tool_calls": calls}, actions, rows, keys, basis, ("case:test", "delegate"),
    )
    assert bool(sign) is (scenario in {"complete", "visible_without_flag"})
