"""Encode scripted diagnosis scenarios using the current model-facing contract."""

from json import loads

def validate_scripted_turn(schema, payload, data):
    return data if schema is dict else schema.model_validate(data)


def sdk_feedback(messages):
    """Read the actual current per-call feedback data from the captured SDK request."""
    payload = loads(messages[-1]["content"])
    for row in reversed(payload.get("recent_interactions", ())):
        if row.get("current_feedback"):
            return {item["call_id"]: item["result"] for item in row["actions"]}
    # Current native feedback is the exchange immediately before the Workbench.
    # Do not let archived tool messages satisfy these current-delivery assertions.
    last_assistant = next(
        (index for index in range(len(messages) - 1, -1, -1)
         if messages[index].get("role") == "assistant"),
        len(messages),
    )
    return {
        message["tool_call_id"]: loads(message["content"])
        for message in messages[last_assistant + 1:] if message.get("role") == "tool"
    }


def verifier_evidence_feedback(payload, messages):
    direct = payload.get("evidence_access_feedback")
    if direct is not None:
        return direct
    for result in reversed(tuple(sdk_feedback(messages).values())):
        if feedback := result.get("evidence_access_feedback"):
            return feedback
    return {}


def material_index(workbench):
    """Return all evidence references available for lookup in a model request."""
    return (*workbench.get("evidence_summary", ()), *workbench.get("evidence_catalog", ()))
