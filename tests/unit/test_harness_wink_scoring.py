"""DSH decisions use bounded receipt comparisons without retaining tool bodies."""

from hashlib import sha256

import pytest

from anthill.context.wink_guidance import harness_guidance
from anthill.host.harness_wink import HarnessWink


def check(wink, output, *, command="inspect", snapshot="one", verifier=False,
          truncated=False, stderr="", accessed=None):
    event = dict(
        name="bash", outcome="EXECUTED",
        feedback=dict(status="COMPLETED", snapshot_id=snapshot, output=output, exit_code=0,
                      truncated=truncated, timed_out=False),
        runtime_facts=dict(stdout=sha256(output.encode()).hexdigest(), nonempty=bool(output),
                           stderr=sha256(stderr.encode()).hexdigest(), accessed=accessed),
    )
    return wink.evaluate([("bash", dict(command=command), "id")], [event],
                         pending=frozenset({"R1"}) if verifier else frozenset(), verifier=verifier)


def test_pos_detects_cycle_then_recovers_on_fresh_material():
    wink = HarnessWink()
    marks = [check(wink, value) for value in "ABABABAB"]
    assert all("trigger" not in mark for mark in marks[:7])
    assert marks[-1]["trigger"] == "Cycle"
    assert marks[-1]["lag"] == 2 and marks[-1]["s"] == 0.75
    assert marks[-1]["h"] == 0 and marks[-1]["valid"] == 8
    fresh = check(wink, "C")
    assert fresh["valid"] == 8 and "trigger" not in fresh
    assert fresh["last_sample"] == "CONFIRMED_PROGRESS"
    wink.reset()
    assert "trigger" not in check(wink, "C")


def test_verifier_nonadjacent_revisits_require_the_same_assignment():
    wink = HarnessWink()
    marks = [check(wink, value, verifier=True) for value in "ABAB"]
    assert marks[-1]["trigger"] == "stalled_investigation"
    wink.reset()
    assert "trigger" not in check(wink, "B", verifier=True)


@pytest.mark.parametrize("change", [dict(snapshot="two"), dict(accessed=["another.txt"]),
                                    dict(truncated=True), dict(stderr="error")])
def test_different_or_incomplete_results_do_not_trigger(change):
    wink = HarnessWink()
    check(wink, "same")
    assert "trigger" not in check(wink, "same", **change)


def test_empty_scopes_are_distinct_and_cannot_prove_absence():
    wink = HarnessWink()
    for command in ["a", "b", "c", "d"]:
        assert "trigger" not in check(wink, "", command=command)
    assert check(wink, "", command="d")["trigger"] == "short_repeat"


def test_current_error_only_and_no_echo_of_untrusted_values():
    args = {"kind": "CONCLUDE", "summary": "untrusted text"}
    result = dict(status="FAILED", errors=[dict(path="locations", message="untrusted text")])
    batch = [("save_diagnosis", args, result)]
    hint = harness_guidance(batch, {"save_diagnosis": {}}, None, scoping=False, verifier=False)
    assert "locations" in hint and "summary" in hint and "untrusted" not in hint
    assert hint.isascii()
    hidden = harness_guidance(batch, {}, None, scoping=False, verifier=False)
    assert hidden is None
