from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisProposal,
    GeneralDiagnosisAgent,
)


async def test_correction_history_is_bounded_and_reset_after_acceptance():
    payloads = []
    recorded = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            payloads.append(payload)
            revision = payload["diagnosis_revision"]
            if revision == 0:
                raise ModelCallFailed("INVALID_MODEL_OUTPUT: invalid action", detail=({
                    "stage": "MODEL_SCHEMA_VALIDATION", "error_type": "invalid_action",
                    "field_path": "action.kind", "message": "Choose an action.",
                },))
            if revision == 3:
                return DiagnosisProposal.model_validate({"action": {
                    "kind": "REVISE_SCOPE", "base_revision": 0,
                    "proposed_targets": [{"device": "router-1"}],
                    "rationale": "Revise the scope.",
                }})
            return DiagnosisProposal(action=AbstainAction(reason="Insufficient evidence."))

    def review(turn, revision, stop_code):
        if revision in (1, 2, 4):
            return {"code": f"REJECT_{revision}", "reason": f"Problem {revision}",
                    "field_path": f"field.{revision}"}
        return None

    class Pack:
        finding_summary = ()
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    async def revise_scope(action):
        return "Scope revised."

    async def verify(action):
        raise AssertionError("Unexpected verification")

    result = await GeneralDiagnosisAgent(Model(), max_turns=8).run(
        context_pack=Pack, verify_hypothesis=verify, revise_scope=revise_scope,
        review_turn=review, required_stop=lambda: None, verification_operations=frozenset(),
        record_correction=recorded.append,
    )

    assert result.code == "ABSTAIN"
    assert payloads[0]["admission_correction"] is None
    assert payloads[0]["admission_correction_history"] == []
    assert [entry["diagnosis_revision"] for entry in
            payloads[1]["admission_correction_history"]] == [0]
    history = payloads[2]["admission_correction_history"]
    assert [entry["detail"][0]["stage"] for entry in history] == [
        "MODEL_SCHEMA_VALIDATION", "HOST_ADMISSION",
    ]
    assert history[0]["detail"][0]["field_path"] == "action.kind"
    assert history[1]["detail"][0]["message"] == "Problem 1"
    assert payloads[2]["admission_correction"] == history[-1]
    assert [entry["diagnosis_revision"] for entry in
            payloads[3]["admission_correction_history"]] == [1, 2]
    assert payloads[3]["admission_correction"] == payloads[3]["admission_correction_history"][-1]
    assert payloads[4]["admission_correction"] is None
    assert payloads[4]["admission_correction_history"] == []
    assert [entry["diagnosis_revision"] for entry in
            payloads[5]["admission_correction_history"]] == [4]
    assert payloads[5]["admission_correction"]["consecutive_rejections"] == 1
    assert [entry.get("accepted") for entry in recorded].count(True) == 2
