"""Run native history through the production SDK without calling a model."""

from copy import deepcopy
from json import dumps, loads
from pathlib import Path

import httpx
import openai
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.contracts.errors import PermissionDenied
from anthill.host.exceptions import ModelCallFailed
from anthill.host.session import RoleSession
from anthill.host.structured import (
    ModelDelivery,
    NativeHistoryBatch,
    invoke_with_delivery,
)
from anthill.infrastructure.agent_backends import structured_openai

ROLE = "diagnosis.general"
ACTOR = "diagnosis.general:offline"
TOOLS = [{"type": "function", "function": {"name": "explore", "parameters": {"type": "object"}}}]
USER = {"role": "user", "content": '{"context_pack":{}}'}


def exchange(content, **result):
    return (
        {"role": "assistant", "content": content, "tool_calls": [{
            "type": "function", "id": "same-provider-id",
            "function": {"name": "explore", "arguments": '{"ref": "authored"}'},
        }]},
        {"role": "tool", "tool_call_id": "same-provider-id", "content": dumps(result)},
    )


@pytest.fixture
def provider(monkeypatch):
    sent = []

    def receive(request):
        sent.append(loads(request.content))
        return httpx.Response(200, json={
            "id": "offline-p2", "object": "chat.completion", "created": 1, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "Public only",
                "reasoning_content": "Not public history",
            }}],
        })

    constructor = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kw: constructor(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(receive)),
    ))
    model = structured_openai.OpenAIStructuredModel(
        DiagnosisTrace("offline-p2", None), api_key="test-private-key",
        base_url="https://test.invalid/v1", model="offline",
        roles=AgentRoleRegistry.from_package(),
    )
    return model, sent


async def send(provider, dialogue, delivery):
    model, _ = provider
    return await invoke_with_delivery(
        model.propose_tools(ROLE, "Offline native dialogue", dialogue, TOOLS),
        delivery, dialogue, managed=True, native=True,
    )


async def test_actual_sdk_replay_hides_raw_payload_and_confirms_only_current(provider):
    old = exchange("The early finding is still relevant.", evidence_access_feedback={
        "windows": [{"observation_id": "obs:1", "stream": "stdout",
                     "start_byte": 1, "end_byte": 4, "text": "abc"}],
    })
    untouched = deepcopy(old)
    history = NativeHistoryBatch("old", old, lambda: None, actor=ACTOR)
    current = exchange("This invocation used the same call ID.", status="REUSED")
    events = []

    def annotate(_, results):
        results[0]["annotated"] = True

    def on_sent(actual):
        assert delivery.sent_history(actual) == (history,)
        events.append("wire")

    def on_response(response):
        assert response == {"role": "assistant", "content": "Public only"}
        events.append("response")

    delivery = ModelDelivery(
        ROLE, "current", lambda _, rows, ref: events.append(("ack", rows)),
        history=(history,), actor=ACTOR, current_tool_ids=("same-provider-id",),
        authorize_current=lambda: None, annotate=annotate, on_sent=on_sent, on_response=on_response,
        on_dispatch=lambda _, rows, ref: events.append(("dispatch", rows)),
    )
    await send(provider, [*current, USER], delivery)
    [wire] = provider[1]
    assert [msg["role"] for msg in wire["messages"]] == [
        "system", "assistant", "tool", "assistant", "tool", "user",
    ]
    assert wire["messages"][1] == untouched[0]
    result = loads(wire["messages"][2]["content"])
    [window] = result["evidence_access_feedback"]["windows"]
    assert result["delivery_context"] == "HISTORICAL_REQUEST"
    assert window["text_omitted"] == "HISTORICAL_RAW_PAYLOAD" and "text" not in window
    assert old == history.messages == untouched
    assert events == [
        "wire", ("dispatch", ({"status": "REUSED", "annotated": True},)),
        "response", ("ack", ({"status": "REUSED", "annotated": True},)),
    ]


async def test_withholds_unproven_and_cross_actor_groups_before_preparation(provider):
    def no_longer_authorized():
        raise PermissionDenied("HISTORY_MATERIAL_REVOKED")

    eligible = NativeHistoryBatch(
        "valid", exchange("public legitimate", status="OK"), lambda: None, actor=ACTOR,
    )
    foreign = NativeHistoryBatch(
        "foreign", exchange("wrong receiver", status="OK"), lambda: None, actor="other",
    )
    revoked = NativeHistoryBatch(
        "revoked", exchange("previous lawful secret", status="OK"),
        no_longer_authorized, actor=ACTOR,
    )
    current = exchange("previous pending now protected", status="OK")

    def prepare(dialogue, fits):
        assert dialogue == [USER]
        return dialogue

    def confirm(_, results, ref):
        assert results == ()

    delivery = ModelDelivery(
        ROLE, "current", confirm,
        actor=ACTOR, history=(eligible, foreign, revoked), current_tool_ids=("same-provider-id",),
        authorize_current=no_longer_authorized, prepare=prepare,
    )
    await send(provider, [*current, USER], delivery)
    [wire] = provider[1]
    messages = wire["messages"]
    assert [row["role"] for row in messages] == ["system", "assistant", "tool", "user"]
    assert messages[1]["content"] == "public legitimate"
    assert loads(messages[-1]["content"])["interaction_history_omission"] == {
        "authority_unavailable": 1, "current_exchange_unavailable": 1,
    }


async def test_history_revocation_in_final_hook_aborts_before_transport(provider):
    calls = 0

    def late_revocation():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise PermissionDenied("HISTORY_MATERIAL_REVOKED")

    available = NativeHistoryBatch("old", exchange("revocation canary", status="OK"),
                                   late_revocation, actor=ACTOR)
    delivery = ModelDelivery(
        ROLE, "current", lambda *_: pytest.fail("not admissible"),
        actor=ACTOR, history=(available,), current_tool_ids=(),
    )
    with pytest.raises(ModelCallFailed, match="HISTORY_MATERIAL_REVOKED"):
        await send(provider, [USER], delivery)
    assert calls == 3 and provider[1] == [] and not delivery.confirmed


@pytest.mark.parametrize("large_is_latest", [False, True])
async def test_input_budget_omits_whole_group_not_orphan_tool(provider, monkeypatch, large_is_latest):
    monkeypatch.setattr(structured_openai, "MAX_INPUT_BYTES", 700)
    too_large = NativeHistoryBatch(
        "big", exchange("x" * 1400, status="OK"), lambda: None, actor=ACTOR,
    )
    fits = NativeHistoryBatch("small", exchange("small", status="OK"), lambda: None, actor=ACTOR)
    history = (fits, too_large) if large_is_latest else (too_large, fits)
    delivery = ModelDelivery(
        ROLE, "current", lambda *_: None, history=history, actor=ACTOR, current_tool_ids=(),
    )
    await send(provider, [USER], delivery)
    [wire] = provider[1]
    assert [row["role"] for row in wire["messages"]] == ["system", "assistant", "tool", "user"]
    assert wire["messages"][1]["content"] == "small"
    assert loads(wire["messages"][-1]["content"])["interaction_history_omission"] == {
        "input_capacity": 1, "authorized_ordinals_not_expanded": [[2, 2] if large_is_latest else [1, 1]],
    }
    assert delivery.sent_history(wire["messages"]) == (fits,)


@pytest.mark.parametrize("unsafe", [False, True])
async def test_grouped_replay_uses_lossless_archive_argument_safety(provider, unsafe):
    old = exchange("Previous malformed argument.", status="REJECTED", code="INVALID_TOOL_ARGUMENTS")
    first = "fake sensitive value" if unsafe else "first"
    key = "pas" + "sword" if unsafe else "purpose"
    args = f'{{"{key}": "{first}", "purpose": "second",}}'
    old[0]["tool_calls"][0]["function"]["arguments"] = args
    batch = NativeHistoryBatch("old", old, lambda: None, actor=ACTOR)
    delivery = ModelDelivery(
        ROLE, "current", lambda *_: None, history=(batch,), actor=ACTOR, current_tool_ids=(),
    )
    if unsafe:
        with pytest.raises(ModelCallFailed, match="MODEL_WIRE_HISTORY_UNSAFE"):
            await send(provider, [USER], delivery)
        assert provider[1] == []
    else:
        await send(provider, [USER], delivery)
        [wire] = provider[1]
        assert wire["messages"][1]["tool_calls"][0]["function"]["arguments"] == args


@pytest.mark.parametrize("current_copy", [False, True])
async def test_cognition_body_dedup_only_considers_current_delivery(provider, current_copy):
    version = {
        "ref": "H1", "version_ref": "H1@1", "kind": "hypothesis",
        "mechanism": "Candidate statement",
    }
    feedback = {"cognition_graph": {"nodes": [version]}}
    old = exchange("Previously looked up.", evidence_access_feedback=feedback)
    history = NativeHistoryBatch("old", old, lambda: None, actor=ACTOR)
    current = exchange("Current lookup.", evidence_access_feedback=feedback if current_copy else {})
    workbench = {"role": "user", "content": dumps({
        "context_pack": {"cognition_graph": {"nodes": [version]}},
    })}
    delivery = ModelDelivery(
        ROLE, "current", lambda *_: None, history=(history,), actor=ACTOR,
        current_tool_ids=("same-provider-id",), authorize_current=lambda: None,
    )
    await send(provider, [*current, workbench], delivery)
    [wire] = provider[1]
    [current_node] = loads(wire["messages"][-1]["content"])["context_pack"]["cognition_graph"]["nodes"]
    assert ("mechanism" in current_node) is not current_copy
    assert current_node["version_ref"] == version["version_ref"]


async def test_q37_g11_original_candidate_survives_four_newer_groups_on_wire(provider):
    sdk = Path(__file__).resolve().parents[2] / ".anthill/ctbench/20261210-005347-Q37/sdk"
    needed = [
        sdk / f"{index + offset:04d}-{kind}.json"
        for index in range(19, 24)
        for offset, kind in ((0, "response"), (1, "request"))
    ]
    if not all(path.is_file() for path in needed):
        pytest.skip("Traced local Q37 G11–G15 SDK archive unavailable")

    def source(index, kind):
        return loads((sdk / f"{index:04d}-{kind}.json").read_bytes())["body"]

    groups = []
    originals = []
    for index in range(19, 24):
        assistant = source(index, "response")["choices"][0]["message"]
        next_user = loads(source(index + 1, "request")["messages"][-1]["content"])
        [current] = [
            row for row in next_user["recent_interactions"] if row.get("current_feedback")
        ]
        outcomes = {item["call_id"]: item["result"] for item in current["actions"]}
        originals.append((assistant, outcomes))
        pair = (
            assistant,
            *(
                {"role": "tool", "tool_call_id": call["id"], "content": dumps(outcomes[call["id"]])}
                for call in assistant["tool_calls"]
            ),
        )
        groups.append(NativeHistoryBatch(
            f"historical-q37:G{index - 8}", pair, lambda: None, actor=ACTOR,
        ))
    initial, initial_outcomes = originals[0]
    assert len(initial["tool_calls"]) == 2 and "FW_02" in initial["content"]
    assert {item["status"] for item in initial_outcomes.values()} == {"OK", "REUSED_QUERY"}
    effects = []
    delivery = ModelDelivery(
        ROLE, "current", lambda _, results, ref: effects.append(("confirm", results, ref)),
        history=tuple(groups), actor=ACTOR, current_tool_ids=(),
        on_dispatch=lambda _, results, ref: effects.append(("dispatch", results, ref)),
    )
    await send(provider, [USER], delivery)
    [wire] = provider[1]
    messages = wire["messages"]
    assert [row for row in messages if row["role"] == "assistant"] == [
        assistant for assistant, _ in originals
    ]
    assert [row["tool_call_id"] for row in messages[2:4]] == list(initial_outcomes)
    for projected in messages[2:4]:
        result = loads(projected["content"])
        assert result["delivery_context"] == "HISTORICAL_REQUEST"
        expected = initial_outcomes[projected["tool_call_id"]]
        assert result["status"] == expected["status"]
        assert result["executed"] == expected["executed"]
    assert effects == [("dispatch", (), "current"), ("confirm", (), "current")]
    assert delivery.sent_history(messages) == tuple(groups)
    [started] = [event["payload"] for event in provider[0]._trace.events if event["kind"] == "llm_started"]
    assert started["historical_invocations"] == [group.invocation for group in groups]


def test_history_source_requires_current_grant_invocation_and_call():
    active = True

    def authorize():
        if not active:
            raise PermissionDenied("REVOKED")

    role = RoleSession()
    role.native_history.append(NativeHistoryBatch("old", exchange("early"), authorize, ACTOR))
    role.native_history.append(NativeHistoryBatch("new", exchange("late"), lambda: None, ACTOR))
    commit = {"invocation": "old", "tool_call_id": "same-provider-id"}
    assert role.permits_history_source(ACTOR, commit)
    assert not role.permits_history_source(ACTOR, {"tool_call_id": "same-provider-id"})
    assert not role.permits_history_source("other", commit)
    assert not role.permits_history_source(ACTOR, {**commit, "tool_call_id": "wrong"})
    active = False
    assert not role.permits_history_source(ACTOR, commit)
    assert [item.invocation for item in role.authorized_history(ACTOR)] == ["new"]
    role.native_history.append(NativeHistoryBatch("old", exchange("duplicate"), lambda: None, ACTOR))
    assert not role.permits_history_source(ACTOR, commit)
    role.release_grant()
    assert not list(role.authorized_history(ACTOR))
