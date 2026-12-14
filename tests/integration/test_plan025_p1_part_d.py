"""Recover a defensible conclusion after real FINISH and physical-read denials."""

from collections import Counter

import pytest
from test_p4_a_2_vertical_slices import RecordEnvironment, read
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


@pytest.mark.parametrize("correct", [False, True])
async def test_conclusion_correction_does_not_change_authority_or_expand(
    tmp_path, monkeypatch, correct
):
    store = SQLiteDomainStore(tmp_path / "correct.db")
    env = RecordEnvironment()
    counts = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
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
                                "verdict": "SUPPORTED",
                                "references": [FACT],
                                "content": "The observed fact supports this mechanism.",
                            },
                        },
                    )
                ]
            refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
            return [
                ("report", {"request_id": ctx["inbound"][0], "content": "Independent finding.", "references": [refs["evaluation"]]}), WAIT
            ]

        if n == 1:
            append_observation(store)
            return [
                read(device="FOREIGN"),
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "The documented state blocks the task.",
                                "rationale": "The state record is known.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                ),
                INSPECT,
            ]
        if n == 2:
            assert feedback[0]["reason_code"] == "POLICY_DENIED"
            refs["target"] = feedback[1]["result"]["hypotheses"][0]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Independently review this cause.",
                        "references": [refs["target"]],
                    },
                ),
                WAIT,
            ]
        if n in (3, 4) or (n == 5 and not correct):
            action, args = proposal(refs["target"], [refs["evaluation"]])
            if n == 3 or not correct:
                args["basis"] = ["ev:missing"]
            if n > 3:
                assert feedback[0]["reason_code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
                assert any(
                    node.get("version_ref") == refs["target"]
                    for node in ctx["workbench"]["cognition"]["nodes"]
                )
            return [(action, args)]
        if n == 5 and correct:
            return [
                (
                    "finish",
                    {
                        "content": "Use the recorded independent result.",
                        "references": [feedback[0]["result"], refs["evaluation"]],
                    },
                ),
                WAIT,
            ]
        if n == 6:
            assert feedback[0]["reason_code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
            return [
                ("propose_result", {"kind": "ABSTAIN", "reason": "Cannot establish the basis."})
            ]
        return [
            ("finish", {"content": "No lawful conclusion.", "references": [feedback[0]["result"]]})
        ]

    result, _ = await diagnose(store, monkeypatch, respond, environment=env)
    assert result.status == (CaseStatus.COMPLETED if correct else CaseStatus.ABSTAINED)
    assert not env.adapter.calls
    assert result.diagnosis_result.evidence_ids == ((FACT,) if correct else ())
    restored = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
    assert restored["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    failures = [
        e
        for e in restored["events"]
        if e["kind"] == "action" and e.get("name") == "propose_result" and e["outcome"] == "REJECTED"
    ]
    assert len(failures) == (1 if correct else 3)
    for failure in failures:
        [issue] = failure["detail"]
        assert issue["field_path"] == "basis[0]"
        assert "propose_result" in issue["next_step"]
    assert sum(e["kind"] == "result_proposed" for e in restored["events"]) == 1
