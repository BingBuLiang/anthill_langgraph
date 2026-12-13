"""Non-complete terminal outcomes are immutable, recoverable and not mistaken for RCA."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, INSPECT, WAIT, append_observation, diagnose

from anthill.contracts.enums import CaseStatus
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("partial", [False, True])
async def test_terminal_and_recovery_distinguish_partial_from_abstention(
    tmp_path, monkeypatch, partial
):
    store = SQLiteDomainStore(tmp_path / "terminal.db")
    counts = Counter()

    def respond(ctx):
        assert ctx["capability"] == GDA
        counts[GDA] += 1
        n = counts[GDA]
        if n == 1:
            append_observation(store)
            return [INSPECT]
        if n == 2:
            if partial:
                action = {
                    "kind": "PARTIAL",
                    "summary": "An observed state narrows the task.",
                    "basis": [FACT],
                    "unresolved": ["The mechanism is not established."],
                    "limitations": ["No independent mechanism confirmation."],
                    "follow_up": "Inspect the recorded state over time.",
                }
            else:
                action = {
                    "kind": "ABSTAIN",
                    "reason": "Cannot establish even partial knowledge.",
                    "unresolved": ["The mechanism is not established."],
                }
            return [("propose_result", action)]
        assert n == 3
        [candidate] = ctx["workbench"]["feedback"]
        return [
            (
                "finish",
                {
                    "content": "Complete this task as documented.",
                    "references": [candidate["result"]],
                },
            )
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == (CaseStatus.COMPLETED if partial else CaseStatus.ABSTAINED)
    committed = result.diagnosis_result
    assert committed.diagnostic_decision == ("partial" if partial else "abstain")
    assert committed.proposal.unresolved == ("The mechanism is not established.",)
    assert committed.evidence_ids == ((FACT,) if partial else ())
    assert not committed.anchor_bindings and not committed.proposal.evaluation_refs
    recovered = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
    assert recovered["diagnosis_result"] == committed.model_dump(mode="json")
    assert recovered["rendered_answer"] == result.rendered_answer


async def test_unsubstantiated_partial_returns_real_feedback_and_can_be_corrected(
    tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "partial.db")
    attempts = 0

    def respond(ctx):
        nonlocal attempts
        attempts += 1
        feedback = ctx["workbench"]["feedback"]
        if attempts == 1:
            return [
                (
                    "propose_result",
                    {
                        "kind": "PARTIAL",
                        "summary": "An unsupported partial account.",
                        "unresolved": ["The task is unresolved."],
                    },
                )
            ]
        if attempts == 2:
            return [("finish", {"content": "Finish.", "references": [feedback[0]["result"]]}), WAIT]
        if attempts == 3:
            assert feedback[0]["reason_code"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
            return [
                ("propose_result", {"kind": "ABSTAIN", "reason": "No lawful evidentiary basis."})
            ]
        return [
            (
                "finish",
                {
                    "content": "End without a supported finding.",
                    "references": [feedback[0]["result"]],
                },
            )
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert attempts == 4 and result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(event["kind"] == "finished" for event in log) == 1
