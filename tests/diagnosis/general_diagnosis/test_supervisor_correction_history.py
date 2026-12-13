from types import SimpleNamespace

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.session import RoleSession
from anthill.host.exceptions import ModelCallFailed
from anthill.agents.general_diagnosis.supervisor import (
    GeneralDiagnosisAgent,
)


async def test_latest_correction_is_projected_and_full_history_is_audited():
    payloads = []
    recorded = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_call, native_payload
            payload = native_payload(messages)
            payloads.append(payload)
            revision = payload["diagnosis_revision"]
            if revision == 0:
                raise ModelCallFailed("INVALID_MODEL_OUTPUT: invalid action", detail=({
                    "stage": "MODEL_SCHEMA_VALIDATION", "error_type": "invalid_action",
                    "field_path": "action.kind", "message": "Choose an action.",
                },))
            if revision == 3:
                return native_call("request_scope", {
                    "proposed_targets": [{"device": "router-1"}],
                    "rationale": "Revise the scope.",
                })
            return native_call("abstain", {"reason": "Insufficient evidence."})

    def review(turn, revision, stop_code, tool_call):
        assert all(tool_call)
        if revision in (1, 2, 4):
            return {"code": f"REJECT_{revision}", "reason": f"Problem {revision}",
                    "field_path": f"field.{revision}"}
        return None

    class Pack:
        investigation_scope = SimpleNamespace(scope_id="scope:fixture", revision=1)
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    async def revise_scope(action):
        return "Scope revised."

    async def verify(action):
        raise AssertionError("Unexpected verification")

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=8,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=verify, revise_scope=revise_scope,
        review_native_action=review, required_stop=lambda: None,
        record_correction=recorded.append,
    )

    assert result.code == "ABSTAIN"
    assert payloads[0]["admission_correction"] is None
    assert all("admission_correction_history" not in payload for payload in payloads)
    assert payloads[1]["admission_correction"]["detail"][0]["field_path"] == "action.kind"
    assert payloads[2]["admission_correction"]["detail"][0]["message"] == "Problem 1"
    assert payloads[3]["admission_correction"]["diagnosis_revision"] == 2
    assert payloads[4]["admission_correction"] is None
    assert payloads[5]["admission_correction"]["diagnosis_revision"] == 4
    assert recorded[0]["detail"][0]["stage"] == "MODEL_SCHEMA_VALIDATION"
    assert payloads[5]["admission_correction"]["consecutive_rejections"] == 1
    assert [entry.get("accepted") for entry in recorded].count(True) == 2


async def test_reference_details_survive_correction_and_distinct_ids_do_not_repeat():
    payloads = []
    recorded = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_call, native_payload
            payload = native_payload(messages)
            payloads.append(payload)
            return native_call("abstain", {"reason": "Insufficient evidence."})

    class Pack:
        investigation_scope = SimpleNamespace(scope_id="scope:fixture", revision=1)
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    def review(turn, revision, stop_code, tool_call):
        assert all(tool_call)
        if revision == 2:
            return None
        return {
            "stage": "HOST_ADMISSION", "code": "INVALID_SPAN_REFERENCE",
            "field_path": "hypotheses[0].span_refs", "owner_ref": "h1",
            "invalid_refs": ["bad-0"], "committed": False,
            "invalid_fields": [
                {"field_path": "hypotheses[0].span_refs", "invalid_refs": ["bad-0"]},
                {"field_path": "hypotheses[1].span_refs", "invalid_refs": [f"other-{revision}"]},
            ],
            "reference_status": "NOT_ACCESSIBLE", "reason": "Invalid span.",
        }

    async def unused(action):
        raise AssertionError("Unexpected action")

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=4,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=unused, revise_scope=unused,
        review_native_action=review, required_stop=lambda: None,
        record_correction=recorded.append,
    )
    assert result.code == "ABSTAIN"
    assert len(payloads) == 3
    for revision, entry in enumerate(recorded[:2]):
        detail = entry["detail"][0]
        assert detail["value"] == ["bad-0"]
        assert detail["invalid_refs"] == ["bad-0"]
        assert detail["invalid_fields"][1]["invalid_refs"] == [f"other-{revision}"]
        assert detail["owner_ref"] == "h1"
        assert detail["committed"] is False
        assert "repeated" not in entry


async def test_missing_access_is_reported_until_real_limit():
    calls = []
    recorded = []

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_call, native_payload
            payload = native_payload(messages)
            calls.append(payload)
            return native_call("abstain", {"reason": "Insufficient evidence."})

    class Pack:
        investigation_scope = SimpleNamespace(scope_id="scope:fixture", revision=1)
        case_id = "case:test"
        available_capabilities = ()

        def model_dump(self, **kwargs):
            return {}

    async def unused(action):
        raise AssertionError("Unexpected action")

    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=4,
    ).run(
        role_session=RoleSession(),
        context_pack=Pack, verify_hypothesis=unused, revise_scope=unused,
        review_native_action=lambda *args: {
            "code": "INVALID_SPAN_REFERENCE", "reason": "Access unavailable",
            "responsibility": "HOST", "reference_status": "ACCESS_UNAVAILABLE",
            "retryable": False, "invalid_refs": ["span-1"], "committed": False,
        },
        required_stop=lambda: None,
        record_correction=recorded.append,
    )
    assert result.code == "SUPERVISOR_TURN_LIMIT"
    assert len(calls) > 1
    assert recorded[0]["retryable"] is False
    assert recorded[0]["detail"][0]["reference_status"] == "ACCESS_UNAVAILABLE"
