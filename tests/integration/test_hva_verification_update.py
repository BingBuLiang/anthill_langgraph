"""A genuinely shared Claim can ground independent assessment without another report store."""

from collections import Counter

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

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_independent_judgment_can_use_a_delivered_exact_claim_basis(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "claims.db")
    counts = Counter()
    refs = {}

    def respond(ctx):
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
                            "references": [refs["hypothesis"]],
                        },
                    ),
                    WAIT,
                ]
            if n == 3:
                return [proposal(refs["hypothesis"], [refs["evaluation"]])]
            assert n == 4
            return [
                (
                    "finish",
                    {
                        "content": "Close with the actual independent judgment.",
                        "references": [feedback[0]["result"], refs["evaluation"]],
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
                                "status": "SUPPORTED",
                                "rationale": "The source states it directly.",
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
                    "evaluate_independently",
                    {
                        "request_id": ctx["inbound"][0],
                        "evaluation": {
                            "target_ref": refs["hypothesis"],
                            "coverage": "FULL_MECHANISM",
                            "verdict": "SUPPORTED",
                            "references": [claim],
                            "content": "The claim grounds it.",
                        },
                    },
                )
            ]
        assert n == 4 and feedback[0]["outcome"] == "EXECUTED", feedback
        refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
        return [
            (
                "report",
                {
                    "request_id": ctx["inbound"][0],
                    "content": "Confirmed basis.",
                    "references": [refs["evaluation"]],
                },
            ),
            WAIT,
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.COMPLETED
    assert result.diagnosis_result.evidence_ids == (FACT,)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        [judgment] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "independent_evaluation"]
        assert judgment["evaluation"]["references"] == [refs["claim"]]
        assert judgment["claim_basis"][refs["claim"]]["claims"] == [refs["claim"]]
