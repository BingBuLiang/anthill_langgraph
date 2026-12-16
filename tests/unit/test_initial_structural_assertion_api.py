"""Native structural assertion grammar and offline private recording safeguards."""

import json
from types import SimpleNamespace

import httpx
import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.observations import ContextEpochs
from anthill.topology.pool import UpsertNode
from anthill.topology.proposals import RecordTopology, compile_record_topology
from anthill.host.exceptions import ModelCallFailed
from anthill.host.executor import runtime_hooks
from anthill.host.tools import native_action, native_actions, tool_arguments, tool_result
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel


OBSERVED = {"id": "example/port", "type": "interface"}
PROPOSAL = {"sources": ["span:sample"], "basis": "observed", "nodes": [OBSERVED]}


def _write_tool(roles):
    tools = runtime_hooks(
        roles=roles, read_gateway=None,  epochs=ContextEpochs(),
    )["tools"]
    return tools["record_topology"][0]


async def test_common_native_assertion_menu_and_provider_argument_identity(monkeypatch):
    roles = AgentRoleRegistry.from_package()
    role = roles.get("diagnosis.scoping")
    tools = [_write_tool(roles)]
    replies = []
    raw = json.dumps(PROPOSAL, ensure_ascii=False, indent=2)
    trace = SimpleNamespace(case_id="case:offline", append=lambda *_: None)

    async def receive(request):
        replies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "completion-offline", "object": "chat.completion", "created": 1, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "tool_calls": [{
                    "id": "record", "type": "function",
                    "function": {"name": "record_topology", "arguments": raw},
                }],
            }}],
        })

    class OfflineClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(receive)})

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    backend = OpenAIStructuredModel(
        trace, roles=roles, api_key="offline-test-key", base_url="https://offline.invalid/v1",
        model="offline", context_limit_tokens=1000, provider_input_token_count=lambda *_: 100,
    )
    for actor in ("i:one", "i:two"):
        answer, finish, _, _, _ = await backend.invoke(role, {"instance_handle": actor}, tools, 1000)
        [call] = native_actions(answer, finish)
        assert call["function"]["arguments"] == raw
        assert native_action(call, {"record_topology"})[1] == PROPOSAL
        assert replies[-1]["tools"] == tools
        assert replies[-1]["messages"][0] == {"role": "system", "content": role.instructions}


def test_actual_max_batch_respects_wire_bound_and_provider_identity():
    raw = json.dumps({**PROPOSAL, "nodes": [OBSERVED] * 4}).encode()
    call_id = "provider-" + "r" * 5000
    proposal = {
        "id": call_id,
        "type": "function",
        "function": {"name": "record_topology", "arguments": raw.decode().ljust(65_536)},
    }
    _, args = tool_arguments(proposal, {"record_topology"})
    parsed = RecordTopology.model_validate(args)
    compiled = compile_record_topology(parsed)
    assert len(compiled) == 4
    assert all(isinstance(item.operation, UpsertNode) for item in compiled)
    assert tool_result(call_id, {"status": "ok"})["tool_call_id"] == call_id
    proposal["function"]["arguments"] += " "
    with pytest.raises(ModelCallFailed) as rejected:
        native_action(proposal, {"record_topology"})
    assert rejected.value.code == "TOOL_ARGUMENTS_TOO_LARGE"
