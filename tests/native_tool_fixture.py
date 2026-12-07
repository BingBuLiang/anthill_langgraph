"""Provider-shaped completions for scripted model doubles."""

from json import dumps, loads


def native_call(name: str, arguments: dict | str, *, call_id: str = "fixture-call") -> dict:
    return {
        "role": "assistant",
        "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments if isinstance(arguments, str) else dumps(arguments)},
        }],
    }


def native_feedback(messages: list[dict]) -> dict:
    return next((loads(row["content"]) for row in reversed(messages) if row["role"] == "tool"), {})


def native_payload(messages: list[dict]) -> dict:
    return loads(messages[-1]["content"])


def native_action(action: dict) -> dict:
    name = action["kind"].lower()
    if name in {"read_network", "load_skill"}:
        return native_call(name, action["request"])
    if name == "report_verification":
        return native_call("report", {key: value for key, value in action.items() if key != "kind"})
    if name == "evaluate" and action.get("claims") and not action.get("assessments"):
        return native_call("check_claims", {"claims": action["claims"]})
    if name == "stop":
        return native_call("report", {
            "status": None, "rationale": action.get("reason") or action.get("decision_impact"),
        })
    return native_call(name, {
        key: value for key, value in action.items() if key != "kind"
    })


def report_material(payload: dict, needle: str) -> str:
    """Select a fact or receipt actually supplied to this scripted verifier."""
    feedback = payload.get("evidence_access_feedback") or payload.get("tool_feedback", {}).get(
        "evidence_access_feedback", {},
    )
    if fact := feedback.get("normalized_evidence"):
        assert needle in dumps(fact) and fact["fact"]["kind"] != "raw_cli"
        return fact["evidence_id"]
    window = next(row for row in payload.get("evidence_working_set", ()) if needle in row["text"])
    return "receipt:" + window["receipt_id"]


class ScriptedVerificationFixture:
    """Keep old GDA fixture scripts while sending verifier responses over native tools."""

    supports_native_tools = False

    async def propose_tools(self, role, instructions, messages, tools):
        assert role == "diagnosis.verifier"
        payload = native_payload(messages)
        if feedback := native_feedback(messages):
            payload["tool_feedback"] = feedback

        class Script:
            @staticmethod
            def model_validate(value):
                return native_action(value["action"])

        return await self.propose(role, instructions, payload, Script)
