"""Encode scripted diagnosis scenarios using the current model-facing contract."""

from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal


def diagnosis_response(payload, data):
    """Translate authored scenario fields to ordinary candidate updates."""
    response = {**data}
    if response.get("hypotheses"):
        updates = []
        for original in response["hypotheses"]:
            update = {**original}
            assessment = update.pop("assessment", None)
            update.pop("evidence_assessment", None)
            update.pop("assessment_basis_refs", None)
            if assessment == "WEAKENED":
                update.setdefault("investigation_priority", "DEPRIORITIZED")
            if update.get("explanation_status") == "CONTRADICTED":
                update["explanation_status"] = "CHALLENGED"
            updates.append(update)
        response["hypotheses"] = updates
    if response.get("critical_unknowns"):
        response["critical_unknowns"] = [
            {key: value for key, value in question.items() if key != "observation_operation"}
            for question in response["critical_unknowns"]
        ]
    if (reason := response.pop("abstain", None)) is not None:
        versions = {
            key: payload["decision_input"][key]
            for key in ("case_revision", "scope_revision", "evidence_version")
        }
        response["proposal"] = {
            **versions, "decision": "ABSTAIN", **(response.get("proposal") or {}),
            "abstain": reason,
        }
    result = payload.get("context_pack", {}).get("question_result")
    if result and "question_dispositions" not in response:
        response["question_dispositions"] = [{
            "question_ref": result["link"]["question_ref"],
            "outcome": "NO_CHANGE",
            "reason": "Record the delivered investigation result and preserve the existing question disposition.",
        }]
    return response


def validate_scripted_turn(schema, payload, data):
    if schema is DiagnosisProposal:
        data = diagnosis_response(payload, data)
    return schema.model_validate(data)
