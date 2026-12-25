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
