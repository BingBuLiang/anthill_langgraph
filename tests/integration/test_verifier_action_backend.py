"""Shared structured-model transport and JSON repair behavior."""

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.contracts.enums import BudgetResource
from anthill.infrastructure.agent_backends.structured_openai import (
    OpenAIStructuredModel,
    _parse_model_json,
    _remove_json_trailing_commas,
)


def model_rows(trace: DiagnosisTrace, kind: str) -> list[dict[str, Any]]:
    return [cast("dict[str, Any]", event["payload"]) for event in trace.events
            if event["kind"] == kind]


@pytest.mark.parametrize(("role", "base_url", "config_value", "mode"), [
    ("diagnosis.scoping", "https://api.deepseek.com", "true", "enabled"),
    ("diagnosis.general", "https://api.deepseek.com/v1", None, "enabled"),
    ("diagnosis.verifier", "https://api.deepseek.com", "true", "enabled"),
    ("repair.synthesis", "https://api.deepseek.com", "true", "enabled"),
    ("repair.analysis", "https://api.deepseek.com", "true", "enabled"),
    ("diagnosis.scoping", "https://api.deepseek.com", "false", "disabled"),
    ("repair.synthesis", "https://api.deepseek.com", "0", "disabled"),
    ("diagnosis.general", "https://provider.invalid/v1", "true", None),
])
async def test_structured_model_thinking_request(monkeypatch, role, base_url, config_value, mode):
    import httpx
    from pydantic import BaseModel

    from anthill.diagnosis.agents.registry import AgentRoleRegistry
    from anthill.entrypoints.bootstrap import scoping_seconds_for_model
    from anthill.entrypoints.pipeline import deepseek_thinking_enabled

    openai = pytest.importorskip("openai")
    sdk_client = openai.AsyncOpenAI
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "completion", "object": "chat.completion", "created": 1,
            "model": "fixture", "choices": [{
                "index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": '{"value":1}',
                },
            }],
        })

    def client(**kwargs):
        return sdk_client(**kwargs, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
        ))

    class Proposal(BaseModel):
        value: int

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    trace = DiagnosisTrace("case:thinking", None)
    roles = (
        AgentRoleRegistry.from_package(subdirectory="repair")
        if role.startswith("repair.") else None
    )
    config = {} if config_value is None else {"ANTHILL_DEEPSEEK_THINKING": config_value}
    thinking = deepseek_thinking_enabled(config)
    backend = OpenAIStructuredModel(
        trace, api_key="test", base_url=base_url, model="fixture", roles=roles,
        deepseek_thinking=thinking,
    )
    assert (await backend.propose(role, "Return JSON.", {}, Proposal)).value == 1
    [request] = requests
    [started] = model_rows(trace, "llm_started")
    assert request["response_format"] == {"type": "json_object"}
    assert started["thinking_disabled"] == (mode == "disabled")
    assert started["thinking_mode"] == mode
    assert request["max_tokens"] == started["max_output_tokens"] == (
        16000 if mode == "enabled" else 6000
    )
    assert scoping_seconds_for_model(base_url, thinking) == (180 if mode == "enabled" else 60)
    if mode is None:
        assert "thinking" not in request
    else:
        assert request["thinking"] == {"type": mode}
    if mode == "enabled":
        assert "temperature" not in request
    else:
        assert request["temperature"] == 0


async def test_transport_retry_is_metered_and_bounded(monkeypatch):
    import httpx
    from pydantic import BaseModel

    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.infrastructure.agent_backends import structured_openai

    openai = pytest.importorskip("openai")
    attempts = []
    delays = []
    trace = DiagnosisTrace("case:transport", None)
    backend = OpenAIStructuredModel(trace, api_key="test", base_url=None, model="fixture")

    class Proposal(BaseModel):
        value: int

    class Client:
        def __init__(self, *, timeout, max_retries, **_):
            assert timeout.connect == 20
            assert max_retries == 0
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, **_):
            attempts.append(1)
            if len(attempts) <= 2:
                raise openai.APITimeoutError(request=httpx.Request("POST", "https://test.invalid"))
            return SimpleNamespace(
                _request_id=None, id="response", usage=None,
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                    content='{"value":1}', refusal=None,
                ))],
            )

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    monkeypatch.setattr(structured_openai, "sleep", fake_sleep)
    result = await backend.propose("diagnosis.general", "", {}, Proposal)
    assert result.value == 1
    assert delays == [1, 2]
    assert backend.remaining_calls() == 25
    assert [row["outcome"] for row in model_rows(trace, "llm_finished")] == [
        "APITimeoutError", "APITimeoutError", "VALIDATED",
    ]

    attempts.clear()
    backend.budget.limits[BudgetResource.LLM_CALL] = 4
    with pytest.raises(ModelCallFailed, match="APITimeoutError"):
        await backend.propose("diagnosis.general", "", {}, Proposal)
    assert len(attempts) == 1
    assert backend.remaining_calls() == 0


def test_trailing_comma_repair_preserves_strings():
    raw = '{"text":"literal ,} and \\\" quote", "values":[1,],}'
    assert json.loads(_remove_json_trailing_commas(raw)) == {
        "text": 'literal ,} and " quote', "values": [1],
    }
    for invalid in ('{"values":[,]}', '{"values":[1,,]}'):
        with pytest.raises(json.JSONDecodeError):
            json.loads(_remove_json_trailing_commas(invalid))


def test_missing_object_comma_repair_preserves_values_and_validates_schema():
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    repaired, kind = _parse_model_json(
        '{"action":{"kind":"ABSTAIN" "reason":"Retain the literal ,} and the exact value."}}'
    )
    assert kind == "MISSING_MEMBER_COMMA"
    parsed = DiagnosisProposal.model_validate_json(repaired)
    assert parsed.action.reason == "Retain the literal ,} and the exact value."


@pytest.mark.parametrize("suffix", [' {"ignored":true}', ' trailing explanation', ' {broken'])
def test_extra_data_rejects_additional_intent(suffix):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    with pytest.raises(ModelCallFailed, match="json_invalid"):
        _parse_model_json(' \n\t{"action":{"kind":"ABSTAIN","reason":"done"}}' + suffix)


@pytest.mark.parametrize("raw,code", [
    ('{"a":1,"a":2} trailing', "duplicate_json_key"),
    ('{"a":NaN} trailing', "json_invalid"),
    ('{"a": } trailing', "json_invalid"),
    ('\u00a0{"a":1} trailing', "json_invalid"),
])
def test_extra_data_recovery_keeps_existing_json_validation(raw, code):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    with pytest.raises(ModelCallFailed, match=code):
        _parse_model_json(raw)


def test_json_repair_escapes_literal_control_characters_inside_values():
    raw = '{"action":{"kind":"ABSTAIN","reason":"first\nsecond\tthird"}}'
    repaired, kind = _parse_model_json(raw)
    assert kind == "UNESCAPED_STRING_CONTROL"
    assert json.loads(repaired)["action"]["reason"] == "first\nsecond\tthird"


@pytest.mark.parametrize("raw,code", [
    ('{"action":{"kind":"ABSTAIN"', "json_invalid"),
    ('{"action":{"kind":"ABSTAIN" "kind":"CONCLUDE"}}', "duplicate_json_key"),
    ('{"action":{"kind":"ABSTAIN","reason":"an unescaped "quote" here"}}', "json_invalid"),
])
def test_json_repair_rejects_incomplete_or_ambiguous_values(raw, code):
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    with pytest.raises(ModelCallFailed, match=code):
        _parse_model_json(raw)


@pytest.mark.parametrize("role, raw, accepted", [
    ("diagnosis.verifier", '{"value":1,"value":2}', True),
    ("diagnosis.general", '{"value":1,"value":2}', False),
    ("diagnosis.verifier", '{"value":1,"value":"invalid"}', False),
])
async def test_duplicate_key_repair_is_verifier_only_and_schema_checked(monkeypatch, role, raw, accepted):
    from pydantic import BaseModel
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    openai = pytest.importorskip("openai")

    class Proposal(BaseModel):
        value: int

    class Client:
        def __init__(self, **_):
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, **_):
            return SimpleNamespace(
                _request_id=None, id="response", usage=None,
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                    content=raw, refusal=None,
                ))],
            )

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    trace = DiagnosisTrace("case:duplicate", None)
    backend = OpenAIStructuredModel(trace, api_key="test", base_url=None, model="fixture")
    if accepted:
        assert (await backend.propose(role, "", {}, Proposal)).value == 2
    else:
        with pytest.raises(ModelCallFailed):
            await backend.propose(role, "", {}, Proposal)
    [finished] = model_rows(trace, "llm_finished")
    assert finished["json_repaired"] == (role == "diagnosis.verifier")
    assert finished["json_repair_kind"] == (
        "DUPLICATE_KEY_LAST_VALUE" if role == "diagnosis.verifier" else None
    )
    assert (finished["outcome"] == "VALIDATED") == accepted


async def test_verifier_wire_schema_and_json_parser_use_the_same_four_states(monkeypatch):
    import httpx

    from anthill.contracts.goals import VerificationTurnProposal
    from anthill.diagnosis.agents.registry import AgentRoleRegistry

    openai = pytest.importorskip("openai")
    sdk_client = openai.AsyncOpenAI
    requests = []
    states = ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
    assessments = [
        item
        for state in states
        for item in (
            {"assessment": state, "explanation": "Whole proposition."},
            {"assessment": state, "statement": "A premise.", "explanation": "Local judgment."},
        )
    ]

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "completion", "object": "chat.completion", "created": 1,
            "model": "fixture", "choices": [{
                "index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps({
                        "action": {"kind": "EVALUATE", "assessments": assessments},
                    }),
                },
            }],
        })

    def client(**kwargs):
        return sdk_client(**kwargs, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
        ))

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    roles = AgentRoleRegistry.from_package()
    role = roles.blueprint("diagnosis.verifier")
    model = OpenAIStructuredModel(
        DiagnosisTrace("case:wire-schema", None), api_key="test", base_url=None, model="fixture",
    )
    parsed = await model.propose("diagnosis.verifier", role.instructions, {"goal": "A scoped proposition."}, VerificationTurnProposal)
    assert [item.assessment for item in parsed.action.assessments] == [
        item["assessment"] for item in assessments
    ]
    [request] = requests
    system = request["messages"][0]["content"]
    prompt, _, schema = system.partition("\nOutput JSON Schema:\n")
    wire = json.loads(schema)["$defs"]
    for form in ("AssessmentPremise", "DirectAssessment"):
        assert wire[form]["properties"]["assessment"]["enum"] == states
    assert all(f"**{state}**" in prompt for state in states)
    assert "DirectAssessment" in wire
    assert "assessment" in wire["StopAction"]["properties"]
    for old_field in ("necessity", "alternative_group", "coverage_explanation"):
        assert old_field not in wire["AssessmentPremise"]["properties"]


async def test_general_wire_receives_verification_basis_and_uses_own_hypothesis_state(monkeypatch):
    from anthill.contracts.goals import GoalAssessment, VerificationReport
    from anthill.diagnosis.agents.registry import AgentRoleRegistry
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    openai = pytest.importorskip("openai")
    requests = []

    class Client:
        def __init__(self, **_):
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def create(self, **request):
            requests.append(request)
            content = json.dumps({
                "hypotheses": [{"ref": "H1", "evidence_assessment": "UNDETERMINED",
                                "unknowns": ["Which device applied the policy?"], "rivals": ["H2"]}],
                "action": {"kind": "ABSTAIN", "reason": "The broader hypothesis remains open."},
            })
            return SimpleNamespace(
                _request_id=None, id="response", usage=None,
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
                    content=content, refusal=None,
                ))],
            )

    assessment = GoalAssessment(
        case_id="case:wire-gda", goal_id="goal:1", assignment_ref="assignment:1",
        diagnosis_revision=1, scope_revision=0, statement="Does the local route exist?",
        status="SUPPORTED", plan_revision=1, basis_assessment_refs=("assess:1",),
        explanation="The captured table contains the route.", limitations=("CE only",),
    )
    feedback = VerificationReport(
        case_id=assessment.case_id, goal_id=assessment.goal_id,
        assignment_ref=assessment.assignment_ref, status="UNRESOLVED",
        answer=assessment.explanation, decision_impact="Check another hop",
        goal_question=assessment.statement, stop_reason="AGENT_STOPPED", rounds=2,
        evidence_refs=("ev:route",), agent_assessment=assessment,
    )
    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    role = AgentRoleRegistry.from_package().blueprint("diagnosis.general")
    model = OpenAIStructuredModel(
        DiagnosisTrace(assessment.case_id, None), api_key="test", base_url=None, model="fixture",
    )
    proposal = await model.propose("diagnosis.general", role.instructions, {
        "context_pack": {
            "epistemic_state": {"hypotheses": [
                {"ref": "H1", "assessment": "RETAINED", "mechanism": "The broader fault.",
                 "unresolved_preconditions": ["Which device applied the policy?"], "alternative_to": ["H2"]},
            ]},
        },
        "decision_input": {"hypotheses": [{"ref": "H1", "assessment": "RETAINED"}]},
        "feedback": feedback,
    }, DiagnosisProposal)
    assert proposal.hypotheses[0].evidence_assessment == "UNDETERMINED"
    [request] = requests
    system, user = request["messages"]
    _, _, schema_json = system["content"].partition("\nOutput JSON Schema:\n")
    wire = json.loads(schema_json)["$defs"]
    assert "Null clears" in wire["HypothesisUpdate"]["properties"]["evidence_assessment"]["description"]
    assert "delivered Evidence" in wire["HypothesisBasis"]["properties"]["basis_ids"]["description"]
    assert "investigate_question" not in wire["ReadNetworkDiagnosisAction"]["properties"]
    delivered = json.loads(user["content"])
    [hypothesis] = delivered["context_pack"]["epistemic_state"]["hypotheses"]
    assert {"assessment", "unresolved_preconditions", "alternative_to"}.isdisjoint(hypothesis)
    assert hypothesis["unknowns"] == list(proposal.hypotheses[0].unknowns)
    assert hypothesis["rivals"] == list(proposal.hypotheses[0].rivals)
    assert "Hypothesis Verification Agent" in wire["VerifyOpenAction"]["properties"]["kind"]["description"]
    assert delivered["decision_input"]["hypotheses"] == [{"ref": "H1"}]
    assert delivered["feedback"]["goal_question"] == assessment.statement
    assert delivered["feedback"]["status"] == "UNRESOLVED"
    assert delivered["feedback"]["evidence_refs"] == ["ev:route"]
    assert delivered["feedback"]["agent_assessment"]["status"] == "SUPPORTED"
    assert delivered["feedback"]["agent_assessment"]["limitations"] == ["CE only"]
