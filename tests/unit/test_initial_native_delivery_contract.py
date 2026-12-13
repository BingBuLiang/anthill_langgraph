"""Production SDK checks for the Initial-only history delivery boundary."""

from json import dumps, loads

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.contracts.errors import PermissionDenied
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import ModelDelivery, invoke_with_delivery
from anthill.infrastructure.agent_backends import structured_openai

ROLE = "diagnosis.scoping"


def exchange(address, status):
    # A provider can reuse a raw ID on a later response; pairing is per exchange.
    return [
        {"role": "assistant", "content": "Investigate the reported address.",
         "tool_calls": [{"id": "one", "type": "function", "function": {
             "name": "explore", "arguments": dumps({"mode": "FIND_ADDRESS", "address": address})}}]},
        {"role": "tool", "tool_call_id": "one", "content": dumps({"status": status})},
    ]


@pytest.fixture
def case(monkeypatch):
    wire = []

    def receive(request):
        wire.append(loads(request.content))
        return httpx.Response(200, json={
            "id": "offline-result", "object": "chat.completion", "created": 1, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Public reply."}}],
        })

    constructor = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: constructor(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(receive)),
    ))
    model = structured_openai.OpenAIStructuredModel(
        DiagnosisTrace("offline-delivery", None),
        api_key="offline-private-test-key", base_url="https://test.invalid/v1", model="offline",
        roles=AgentRoleRegistry.from_package(),
    )
    old, current = exchange("192.0.2.10", "OK"), exchange("192.0.2.20", "REUSED_QUERY")
    messages = [
        {"role": "user", "content": '{"mode":"INITIAL_SCOPE","scoping_goal":{}}'},
        *old, *current, {"role": "user", "content": '{"context_pack":{}}'},
    ]
    return model, messages, wire


async def send(case, delivery):
    model, messages, _ = case
    tools = [{"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}}]
    return await invoke_with_delivery(
        model.propose_tools(ROLE, "Offline Initial", messages, tools),
        delivery, messages, managed=True, native=True,
    )


async def test_final_wire_keeps_repeated_id_but_only_current_result_is_delivered(case):
    _, messages, wire = case
    original_history = messages[2]["content"]
    disclosed, dispatched, confirmed, trace = [], [], [], []

    def annotate(_, results):
        results[0]["annotated"] = True

    delivery = ModelDelivery(
        ROLE, "new-request",
        lambda view, results, ref: (trace.append("ack"), confirmed.extend(results)),
        current_tool_ids=("one",), current_assistant_index=3,
        validate_history=lambda _: None,
        validate_material=lambda _, results: disclosed.extend(results),
        on_dispatch=lambda view, results, ref: dispatched.extend(results),
        on_response=lambda _: trace.append("record"),
        annotate=annotate,
    )
    await send(case, delivery)
    [actual] = wire
    result_messages = [row for row in actual["messages"] if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in result_messages] == ["one", "one"]
    assert result_messages[0]["content"] == original_history == messages[2]["content"]
    assert loads(result_messages[1]["content"]) == {"status": "REUSED_QUERY", "annotated": True}
    assert confirmed == dispatched == [{"status": "REUSED_QUERY", "annotated": True}]
    assert {row["status"] for row in disclosed} == {"OK", "REUSED_QUERY"}
    assert trace == ["record", "ack"]


async def test_late_historical_revocation_prevents_actual_http_send(case):
    _, _, wire = case
    validations = []

    def history_authority(messages):
        validations.append(messages)
        if len(validations) == 2:
            raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")

    delivery = ModelDelivery(
        ROLE, "possibly-revoked", lambda *unused: pytest.fail("never confirm"),
        current_tool_ids=("one",), current_assistant_index=3, validate_history=history_authority,
    )
    with pytest.raises(ModelCallFailed, match="SCOPING_HISTORY_SOURCE_UNAUTHORIZED"):
        await send(case, delivery)
    assert len(validations) == 2 and wire == [] and not delivery.confirmed


async def test_native_capacity_does_not_fall_back_to_recent_history(case, monkeypatch):
    _, _, wire = case
    monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 200)
    delivery = ModelDelivery(
        ROLE, "full-history-too-large", lambda *unused: pytest.fail("never confirm"),
        current_tool_ids=("one",), current_assistant_index=3, validate_history=lambda _: None,
    )
    with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT"):
        await send(case, delivery)
    assert wire == [] and not delivery.confirmed



async def test_failed_final_wire_archive_neither_sends_nor_debits(case):
    model, _, wire = case
    records = []

    def fail_on_write(messages):
        records.append(messages)
        raise ModelCallFailed(
            "SCOPING_INTERACTION_RECORD_FAILED",
            code="SCOPING_INTERACTION_RECORD_FAILED", stage="HOST_RECORD",
        )

    delivery = ModelDelivery(
        ROLE, "not-sent", lambda *unused: pytest.fail("never confirm"),
        current_tool_ids=("one",), current_assistant_index=3, validate_history=lambda _: None,
        on_sent=fail_on_write,
        on_dispatch=lambda *unused: pytest.fail("never reserve delivery"),
    )
    used = dict(model.budget.used)
    with pytest.raises(ModelCallFailed, match="SCOPING_INTERACTION_RECORD_FAILED"):
        await send(case, delivery)
    assert len(records) == 1 and wire == [] and not delivery.confirmed
    assert dict(model.budget.used) == used


@pytest.mark.parametrize(("available_calls", "bound"), [(0, 0), (1, 12), (8, 96), (18, 216)])
def test_initial_record_limit_is_derived_from_effective_starting_calls(available_calls, bound):
    from anthill.case.orchestration.dynamic_scoping import scoping_archive_record_limit

    assert scoping_archive_record_limit(available_calls) == bound
