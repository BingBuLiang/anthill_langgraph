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
def test_extra_data_recovers_first_complete_json_with_leading_whitespace(suffix):
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    first = ' \n\t{"action":{"kind":"ABSTAIN","reason":"done"}}'
    recovered, kind = _parse_model_json(first + suffix)
    assert recovered == first
    assert kind == "EXTRA_DATA"
    assert DiagnosisProposal.model_validate_json(recovered).action.reason == "done"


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


def test_extra_data_recovery_keeps_schema_validation():
    from pydantic import ValidationError
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal

    recovered, kind = _parse_model_json('[1, 2] {"action":{"kind":"ABSTAIN","reason":"done"}}')
    assert kind == "EXTRA_DATA"
    with pytest.raises(ValidationError):
        DiagnosisProposal.model_validate_json(recovered)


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
