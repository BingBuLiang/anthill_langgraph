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


def native_action(action: dict, payload: dict | None = None) -> dict:
    name = action["kind"].lower()
    if name in {"read_network", "load_skill"}:
        return native_call(name, action["request"])
    if name == "report_verification":
        return native_call("report", {key: value for key, value in action.items() if key != "kind"})
    if name == "evaluate" and action.get("claims") and not action.get("assessments"):
        return native_call("check_claims", {"claims": action["claims"]})
    if name in {"evaluate", "stop"} and action.get("assessments") and payload is not None:
        conditions = []
        judgments = []
        for index, row in enumerate(action["assessments"]):
            subject = None
            if row.get("statement"):
                subject = f"local:condition-{index}"
                conditions.append({
                    "ref": subject, "statement": row["statement"], "role": "SUPPORTING",
                })
            for gap in row.get("unresolved_conditions", ()):
                conditions.append({
                    "ref": f"local:gap-{len(conditions)}",
                    "statement": gap, "role": "DISCRIMINATING",
                })
            judgments.append(
                {
                    "ref": f"local:judgment-{index}",
                    **({"subject": subject} if subject else {}),
                    "judgment": row["assessment"],
                    "rationale": row["explanation"],
                    "basis_refs": [
                        loads(value)
                        for value in dict.fromkeys(
                            dumps(ref, sort_keys=True)
                            for field in (
                                "basis_refs",
                                "span_refs",
                                "evidence_refs",
                                "finding_refs",
                                "interpretation_refs",
                                "knowledge_refs",
                            )
                            for ref in row.get(field, ())
                        )
                    ],
                    **(
                        {"absence_domain": row["absence_domain"]}
                        if row.get("absence_domain")
                        else {}
                    ),
                }
            )
        message = native_call("submit_verification_update", {
            "conditions": conditions, "assessments": judgments,
        })
        if name == "stop":
            summary = action.get("decision_impact") or action.get("reason")
            message["tool_calls"].extend(native_call("report", {
                "assessment_refs": [row["ref"] for row in judgments],
                **({"summary": summary} if summary else {}),
            }, call_id="fixture-report")["tool_calls"])
        return message
    if name == "stop":
        if payload is None:
            return native_call("report", {"summary": action.get("reason")})
        return native_call("report", {
            "summary": action.get("reason"),
            "assessment_refs": [
                row["assessment_id"] for row in payload["progress"].get("admitted_assessments", ())
                if row["assessment_id"] in
                (payload["progress"].get("agent_assessment") or {}).get("applicable_assessment_refs", ())
            ],
        })
    return native_call(name, {
        key: value for key, value in action.items() if key != "kind"
    })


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
                return native_action(value["action"], payload)

        return await self.propose(role, instructions, payload, Script)
