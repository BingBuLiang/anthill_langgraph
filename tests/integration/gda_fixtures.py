"""Encode scripted diagnosis scenarios using the current model-facing contract."""

from json import loads


def validate_scripted_turn(schema, payload, data):
    return data if schema is dict else schema.model_validate(data)


def sdk_feedback(messages):
    """Read the actual current per-call feedback data from the captured SDK request."""
    # Current native feedback is the exchange immediately before the Workbench.
    # Do not let archived tool messages satisfy these current-delivery assertions.
    last_assistant = next(
        (index for index in range(len(messages) - 1, -1, -1)
         if messages[index].get("role") == "assistant"),
        len(messages),
    )
    return {
        message["tool_call_id"]: result
        for message in messages[last_assistant + 1:]
        if message.get("role") == "tool"
        and (result := loads(message["content"])).get("delivery_context") != "HISTORICAL_REQUEST"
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
    return (*({**row, "ref": row["observation_id"]} for row in workbench.get("evidence_summary", ())),
            *(row for row in workbench.get("materials", ()) if row.get("evidence_id")))
