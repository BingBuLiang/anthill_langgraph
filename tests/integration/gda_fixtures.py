"""Encode scripted diagnosis scenarios using the current model-facing contract."""

from json import loads

def validate_scripted_turn(schema, payload, data):
    return data if schema is dict else schema.model_validate(data)


def verifier_evidence_feedback(payload, messages):
    direct = payload.get("evidence_access_feedback")
    if direct is not None:
        return direct
    for message in reversed(messages):
        if message.get("role") == "tool":
            if feedback := loads(message["content"]).get("evidence_access_feedback"):
                return feedback
    return {}


def material_index(workbench):
    """Return all evidence references available for lookup in a model request."""
    return (*workbench.get("evidence_summary", ()), *workbench.get("evidence_catalog", ()))
