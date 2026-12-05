"""Encode scripted diagnosis scenarios using the current model-facing contract."""

from json import loads

from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal


def diagnosis_response(payload, data):
    """Translate authored scenario fields to ordinary candidate updates."""
    response = {**data}
    if response.get("hypotheses"):
        updates = []
        for original in response["hypotheses"]:
            update = {**original}
            assessment = update.pop("assessment", None)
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
    result = payload.get("context_pack", {}).get("question_result")
    if result and "question_dispositions" not in response:
        response["question_dispositions"] = [{
            "question_ref": result["link"]["question_ref"],
            "outcome": "NO_CHANGE",
            "reason": "Record the delivered investigation result and preserve the existing question disposition.",
        }]
    return response


def validate_scripted_turn(schema, payload, data):
    if schema is dict:
        return data
    if schema is DiagnosisProposal:
        data = diagnosis_response(payload, data)
    return schema.model_validate(data)


def native_reasoning_delta(payload, proposal):
    """Convert a scripted semantic turn into a native delta using the fixture's named refs."""
    state = payload.get("context_pack", {}).get("epistemic_state", {})
    names = ("hypotheses", "critical_unknowns", "candidate_interpretations")
    fresh = {
        row["ref"]: "local:" + row["ref"].replace(":", ".")
        for field, current in zip(names, (*names[:2], "interpretations"), strict=True)
        for row in proposal.get(field, ())
        if row["ref"] not in {entity["ref"] for entity in state.get(current, ())}
    }

    def alias(ref):
        return fresh.get(ref, ref) if isinstance(ref, str) else ref

    delta = {}
    for source, target in zip(
        (*names, "question_dispositions"),
        ("hypotheses", "questions", "interpretations", "question_updates"),
        strict=True,
    ):
        for raw in proposal.get(source, ()):
            row = dict(raw)
            for field in ("ref", "question_ref", "supersedes_ref"):
                if row.get(field):
                    row[field] = alias(row[field])
            for field in ("hypothesis_refs", "rivals", "basis_refs", "necessary_question_refs"):
                if field in row:
                    row[field] = [alias(ref) for ref in row[field]]
            if target == "interpretations":
                row["statement"] = row.pop("claim_text")
                row["basis_refs"] = [
                    alias(ref)
                    for key in ("evidence_refs", "span_refs", "depends_on_interpretations")
                    for ref in row.pop(key, ())
                ]
                row.pop("kind", None)
            delta.setdefault(target, []).append(row)
    return delta


def verifier_evidence_feedback(payload, messages):
    direct = payload.get("evidence_access_feedback")
    if direct is not None:
        return direct
    for message in reversed(messages):
        if message.get("role") == "tool":
            if feedback := loads(message["content"]).get("evidence_access_feedback"):
                return feedback
    return {}
