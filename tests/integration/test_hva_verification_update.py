"""A genuinely shared Claim can ground independent assessment without another report store."""

from collections import Counter
import json

import pytest

from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)

from anthill.host.report_authority import formal_reports
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("revoked", [False, True])
async def test_independent_judgment_can_use_a_delivered_exact_claim_basis(tmp_path, monkeypatch, revoked):
    from anthill.host.history import delivered_messages
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    wires = []
    original = DomainTransaction.enqueue

    def enqueue(tx, case_id, actor, seq):
        original(tx, case_id, actor, seq)
        if actor == GDA and dict(tx.pending(case_id, actor))[seq].get("outcome") == "REPORTED":
            tx.mark_evidence_invalid(case_id, FACT, "Withdrawn after submission.")

    if revoked:
        monkeypatch.setattr(DomainTransaction, "enqueue", enqueue)

    store = SQLiteDomainStore(tmp_path / "claims.db")
    counts = Counter()
    refs = {}

    def respond(ctx):
        for event in ctx["events"]:
            if "reviews" in event.get("message", {}):
                refs["report"] = event["message"]["message_id"]
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == GDA:
            if n == 1:
                append_observation(store)
                return [
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": "The observed state explains the fixture.",
                                    "rationale": "Use the recorded condition.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                            ]
                        },
                    ),
                    INSPECT,
                ]
            if n == 2:
                refs["hypothesis"] = feedback[0]["result"]["hypotheses"][0]
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Check the mechanism.",
                            "targets": [refs["hypothesis"]],
                        },
                    ),
                    WAIT,
                ]
            if revoked:
                assert "The claim grounds it." not in json.dumps(wires[-1])
                if n == 3:
                    [review] = ctx["events"][0]["message"]["reviews"]
                    assert review["body_withheld"] and "reason" not in review
                return [WAIT]
            if n == 3:
                return [proposal(refs["hypothesis"], [refs["report"]])]
            assert n == 4
            return [
                (
                    "finish",
                    {
                        "content": "Close with the actual independent judgment.",
                        "references": [feedback[0]["result"]],
                    },
                )
            ]
        assert cap == HVA
        if n == 1:
            return [INSPECT]
        if n == 2:
            return [
                (
                    "submit_claims",
                    {
                        "claims": [
                            {
                                "ref": "local:basis",
                                "statement": "The observed state was not open.",
                                "basis_refs": [FACT],
                            }
                        ]
                    },
                )
            ]
        if n == 3:
            assert feedback[0]["outcome"] == "EXECUTED", feedback[0]
            claim = refs["claim"] = feedback[0]["result"]["claims"][0]
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "reviews": [{
                            "target_ref": refs["hypothesis"],
                            "coverage": "FULL_MECHANISM",
                            "verdict": "SUPPORTED",
                            "references": [claim],
                            "reason": "The claim grounds it.",
                        }],
                    },
                ),
                WAIT,
            ]

    result, _ = await diagnose(store, monkeypatch, respond, submitted=wires)
    if revoked:
        assert result.diagnosis_result is None
        with store.transaction(write=False) as tx:
            assert dict(delivered_messages(tx, CASE, GDA))[refs["report"]] == []
    else:
        assert result.status == CaseStatus.COMPLETED
        assert result.diagnosis_result.evidence_ids == (FACT,)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        [judgment] = formal_reports(tx, CASE)
        assert judgment["reviews"][0]["references"] == [refs["claim"]]
        assert judgment["claim_basis"][refs["claim"]]["claims"] == [refs["claim"]]
