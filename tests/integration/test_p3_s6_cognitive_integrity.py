"""A complete evidence-grounded decision preserves its adopted causal comparisons."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
    proposal,
)

from anthill.case.records import CaseStatus
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("adverse", [True, False])
async def test_adverse_causal_comparison_cannot_be_hidden_by_a_supportive_evaluation(
    tmp_path, monkeypatch, adverse
):
    store = SQLiteDomainStore(tmp_path / "counter.db")
    calls = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        calls[cap] += 1
        n = calls[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == HVA:
            if n == 1:
                return [INSPECT]
            if n == 2:
                return [
                    (
                        "evaluate_independently",
                        {
                            "request_id": ctx["inbound"][0],
                            "evaluation": {
                                "target_ref": refs["target"],
                                "coverage": "FULL_MECHANISM",
                                "references": [FACT],
                                "verdict": "SUPPORTED",
                                "content": "Independently support the target from the state record.",
                            },
                        },
                    )
                ]
            refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
            return [("report", {"request_id": ctx["inbound"][0], "content": "Review finished.", "references": [refs["evaluation"]]}), WAIT]
        if n == 1:
            append_observation(store)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": mechanism,
                                "rationale": "A distinct account, not yet verified.",
                                "fault_targets": ["EXAMPLE"],
                            }
                            for mechanism in (
                                "A local state prevents the operation.",
                                "A missing input acts upstream.",
                            )
                        ]
                    },
                ),
                INSPECT,
            ]
        if n == 2:
            refs["target"], refs["alternative"] = feedback[0]["result"]["hypotheses"]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Check the local account.",
                        "references": [refs["target"]],
                    },
                ),
                WAIT,
            ]
        if n == 3:
            name, args = proposal(refs["target"], [refs["evaluation"]])
            args["alternatives"] = [
                {
                    "hypothesis_ref": refs["alternative"],
                    "disposition": "SAME_RCA",
                    "evidence_refs": [FACT],
                    "rationale": "The direct record covers the comparison.",
                }
            ]
            args["contradictions"] = [
                {
                    "disposition": "DECISIVE" if adverse else "NON_DECISIVE",
                    "evidence_refs": [FACT],
                    "rationale": "The observation defines this limitation.",
                }
            ]
            args["limitations"] = ["Only this observation was formally adopted."]
            return [(name, args)]
        if n == 4:
            return [
                (
                    "finish",
                    {
                        "content": "Use a defensible causal account.",
                        "references": [feedback[0]["result"], refs["evaluation"]],
                    },
                ),
                WAIT,
            ]
        if n == 5:
            assert feedback[0]["reason_code"] == "RCA_DECISIVE_CONTRADICTION"
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == (CaseStatus.STOPPED if adverse else CaseStatus.COMPLETED)
    if adverse:
        assert result.diagnosis_result is None
    else:
        committed = result.diagnosis_result
        assert (
            committed.proposal.alternatives[0].hypothesis_ref == refs["alternative"].split("@")[0]
        )
        assert committed.proposal.contradictions[0].disposition == "NON_DECISIVE"
        assert committed.proposal.limitations and committed.evidence_ids == (FACT,)
        restored = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
        assert restored["diagnosis_result"] == committed.model_dump(mode="json")


async def test_independent_instance_cannot_overwrite_shared_claim_statement(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "claim-authority.db")
    turns = Counter()
    shared = {}

    def respond(ctx):
        cap = ctx["capability"]
        turns[cap] += 1
        n = turns[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == HVA:
            if n == 1:
                assert shared["claim"] in ctx["workbench"]["material_refs"]
                return [
                    (
                        "submit_claims",
                        {"claims": [{"ref": shared["claim"], "statement": "Attempted overwrite."}]},
                    ),
                    (
                        "propose_hypotheses",
                        {
                            "hypotheses": [
                                {
                                    "mechanism": "An unauthorized overwrite.",
                                    "rationale": "No provenance.",
                                    "fault_targets": ["EXAMPLE"],
                                }
                            ]
                        },
                    ),
                    (
                        "submit_claims",
                        {"claims": [{"ref": "local:separate", "statement": "A separate finding."}]},
                    ),
                ]
            assert [row["outcome"] for row in feedback] == ["REJECTED", "REJECTED", "EXECUTED"]
            return [("report", {"request_id": ctx["inbound"][0], "content": "Shared claim identity was preserved."}), WAIT]
        if n == 1:
            return [
                (
                    "submit_claims",
                    {
                        "claims": [
                            {
                                "ref": "local:original",
                                "statement": "The original producer's statement.",
                            }
                        ]
                    },
                )
            ]
        if n == 2:
            shared["claim"] = feedback[0]["result"]["claims"][0]
            return [("request", {"receiver": HVA, "content": "Supply an independent view."}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        original, separate = [
            row["payload"]["claims"][0] for row in log if row["kind"] == "cognition_committed"
        ]
        assert original["ref"] + "@1" == shared["claim"]
        assert original["statement"] == "The original producer's statement."
        assert separate["statement"] == "A separate finding."
        assert original["producer"] != separate["producer"]
