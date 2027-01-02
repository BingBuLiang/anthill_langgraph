"""Q81 dsh.jsonl 3340/3348, A4 completed calls and the corresponding original spans."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from anthill.host import harness
from anthill.host.history import GENERAL, VERIFIER


@pytest.fixture
def capture():
    return json.loads((Path(__file__).parents[1] / "fixtures/q81/verification.json").read_text())


def verifier():
    tools = harness.HarnessTools(None, "case", None, {}, None)
    tools.role = VERIFIER
    tools.exploration_rounds = tools.new_spans = 0
    tools.yielded = False
    return tools


def decision(tools, *events):
    tools.diagnosis_advanced = False
    for i, event in enumerate(events):
        tools.reminder = None
        tools.verification_feedback(event, i == len(events) - 1)
        if i < len(events) - 1:
            assert tools.reminder is None
    return tools.reminder


def test_q81_exploration_remains_advisory_despite_distinct_reads(capture):
    tools = verifier()
    notices = {}
    for step in range(1, capture["steps"] + 1):
        if registration := capture["registrations"].get(str(step)):
            status, refs = registration
            action = dict(
                name="record_evidence",
                outcome="EXECUTED",
                feedback=dict(status=status),
                runtime_facts=dict(created_refs=refs if status == "RECORDED" else []),
            )
        else:
            action = dict(name="bash", outcome="EXECUTED", runtime_facts=dict(stdout=str(step)))
        if notice := decision(tools, action):
            notices[step] = notice
    assert list(notices) == [8, *range(16, 144, 16)]
    assert "update_claim" in notices[8] and "counterexample" in notices[8]
    assert all("cited Evidence supports every factual detail of each Claim" in text
               for text in notices.values())
    assert "new spans" in notices[112] and "report" in notices[128]
    assert all(text.isascii() for text in notices.values())
    assert tools.new_spans == 33 and tools.exploration_rounds == 143
    assert not tools.yielded


def test_verification_resets_only_on_real_progress_and_counts_batches_once():
    tools = verifier()
    tools.exploration_rounds, tools.new_spans = 7, 4
    read = dict(name="bash", outcome="EXECUTED")
    claim = dict(name="update_claim", outcome="EXECUTED", feedback=dict(status="PARTIAL_SUCCESS"))
    assert decision(tools, claim, read)
    assert tools.exploration_rounds == 8
    assert not decision(tools, dict(claim, runtime_facts=dict(cognition_changed=True)), read)
    assert tools.exploration_rounds == tools.new_spans == 0
    tools.exploration_rounds = 7
    assert decision(tools, dict(name="report", outcome="REJECTED"))
    assert not decision(tools, dict(name="report", outcome="ACCEPTED"))
    assert tools.exploration_rounds == 0
    tools.yielded = True
    tools.exploration_rounds = 7
    assert not decision(tools, read)


def test_q81_request_and_ledger_scope(capture):
    assert "与 H2 无关" in capture["request"]
    task = SimpleNamespace(question="ping", goal=SimpleNamespace(symptoms=[]))
    general = harness.assignment(task, GENERAL, [], False)["assignment"]
    assert "one hypothesis version" in general and "independent faults" in general
    hva = harness.assignment(task, VERIFIER, [capture["request"]], False)["assignment"]
    assert "INFORM" in hva and "extra tasks" in hva
    rows = capture["ledger"]
    hypothesis = SimpleNamespace(**capture["hypothesis"])
    assert set(harness.ledger_candidates(rows, hypothesis)) == {
        "L1525", "L1526", "L1527", "L1528"
    }
    assert all(row["status"] == "PENDING" for row in rows)
    rows[0]["status"] = "INVESTIGATED"
    assert rows[0]["item_id"] not in harness.ledger_candidates(rows, hypothesis)
    hypothesis.fault_targets = ["Site3-FW-01"]
    assert not harness.ledger_candidates(rows, hypothesis)


def test_q81_registration_checks_overlap_object_and_negative_claim(capture):
    entries = capture["entries"]

    def review(ref, lines):
        return harness.evidence_review(entries, ref, capture["purposes"][ref], lines)

    assert review("E217", 8)["overlaps"] == {"E216": [5, 8]}
    route = review("E218", 14)
    assert route["overlaps"] == {"E205": [9, 9]}
    assert route["missing_ranges"] == [[1, 3], [10, 14]]
    assert "absence" in route["guidance"]
    assert {"Vbdif10", "40.1.1.1"} <= set(review("E238", 504)["unmatched_literals"])
    assert not review("E239", 504)
    entries["E216"]["stream"] = "stderr"
    assert not review("E217", 8)
