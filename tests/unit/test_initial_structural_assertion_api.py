"""Native structural assertion grammar and offline private recording safeguards."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.topology_update import (
    MAX_STRUCTURAL_ITEM_BYTES,
    ScopingStructuralAssertions,
    StructuralAssertionOutcome,
    structural_assertion_result,
    validate_structural_assertion,
)
from anthill.host.exceptions import ModelCallFailed
from anthill.host.executor import runtime_hooks
from anthill.host.native_tools import native_action, native_actions, tool_arguments, tool_result
from anthill.infrastructure.agent_backends.model_debug import LocalModelDebugArchive
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import CapabilityRegistry

OBSERVED = {
    "subject": "CORE_SW_01 interface Vlanif202",
    "attributes": {"reported_route": {"prefix": "0.0.0.0/0", "next_hop": "10.1.200.5"}},
    "basis_refs": ["span:" + "a" * 64],
}


def _write_tool(roles):
    tools = runtime_hooks(
        roles=roles, read_gateway=None, capabilities=CapabilityRegistry(()), epochs=ContextEpochs(),
    )["tools"]
    return tools["assert_structure"][0]


def _item_schema(parameters):
    items = parameters["properties"]["assertions"]["items"]
    return parameters["$defs"][items["$ref"].rsplit("/", 1)[-1]] if "$ref" in items else items


def test_structural_discovery_has_one_typed_schema_without_internal_authority():
    schema = _write_tool(AgentRoleRegistry.from_package())["function"]["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["assertions"]
    assert schema["properties"]["assertions"]["maxItems"] == 4
    item = _item_schema(schema)
    assert item["properties"]["subject"]["type"] == "string"
    assert set(item["required"]) == {"subject", "basis_refs"}
    assert "StructuralLocator" not in str(schema)
    assert not {"sender", "role", "delegation_id"} & set(item["properties"])


def test_good_items_survive_bad_siblings_only_after_strict_outer_admission():
    admitted = ScopingStructuralAssertions.model_validate({
        "assertions": [OBSERVED, {**OBSERVED, "legacy_field": 3}, 98],
    })
    assert admitted.kind == "SUBMIT_STRUCTURAL_ASSERTIONS"
    validated = validate_structural_assertion(admitted.assertions[0])
    assert validated.subject == "CORE_SW_01 interface Vlanif202"
    for wrong in admitted.assertions[1:]:
        with pytest.raises(ValidationError):
            validate_structural_assertion(wrong)
    for wrong in (
        {"assertions": []},
        {"assertions": {}},
        {"assertions": [OBSERVED] * 5},
        {"assertions": [OBSERVED], "objects": []},
        {"kind": "object", "assertions": [OBSERVED]},
    ):
        with pytest.raises(ValidationError):
            ScopingStructuralAssertions.model_validate(wrong)
    with pytest.raises(ValidationError):
        ScopingStructuralAssertions.model_validate({"objects": []})


def test_route_alias_and_bounded_nesting_are_schema_checked():
    route = {"reported_route": {"prefix": "0.0.0.0/0"}}
    for key in ("REPORTED_ROUTE", "observed_route"):
        assert (
            validate_structural_assertion({**OBSERVED, "attributes": {key: route}}).kind
            == "attribute"
        )
    assert validate_structural_assertion({
        **OBSERVED, "attributes": {"Master IP": "192.0.2.1"},
    }).attributes == {"master_ip": "192.0.2.1"}
    for invalid in (
        {**OBSERVED, "attributes": {"Master IP": "192.0.2.1", "master_ip": "192.0.2.2"}},
        {**OBSERVED, "attributes": {"arbitrary:key": 6}},
        {**OBSERVED, "attributes": {"route_hints:default": route}},
        {**OBSERVED, "attributes": {"name": "网" * 172}},
        {**OBSERVED, "attributes": {"integer_must_not_round_into_float": 2**100}},
        {**OBSERVED, "attributes": {"too_deep": [[[1]]]}},
        {**OBSERVED, "basis_refs": ["same", "same"]},
        {
            **OBSERVED,
            "attributes": {
                "value": ["a" * 510] * 8,
                "another": ["b" * 510] * 8,
                "third": ["c" * 510] * 8,
            },
        },
    ):
        with pytest.raises(ValidationError):
            validate_structural_assertion(invalid)
    long = {**OBSERVED, "attributes": {"too_deep": [["yes"]], "ok": ["d" * 510] * 8}}
    assert len(json.dumps(long, ensure_ascii=False, separators=(",", ":")).encode()) < (
        MAX_STRUCTURAL_ITEM_BYTES
    )
    assert validate_structural_assertion(long).kind == "attribute"


@pytest.mark.asyncio
async def test_common_native_assertion_menu_and_provider_argument_identity(monkeypatch):
    roles = AgentRoleRegistry.from_package()
    role = roles.get("diagnosis.scoping")
    tools = [_write_tool(roles)]
    replies = []
    raw = json.dumps({"assertions": [OBSERVED]}, ensure_ascii=False, indent=2)
    trace = SimpleNamespace(case_id="case:offline", append=lambda *_: None)

    async def receive(request):
        replies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "completion-offline", "object": "chat.completion", "created": 1, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "tool_calls": [{
                    "id": "assertions", "type": "function",
                    "function": {"name": "assert_structure", "arguments": raw},
                }],
            }}],
        })

    class OfflineClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(receive)})

    monkeypatch.setattr(httpx, "AsyncClient", OfflineClient)
    backend = OpenAIStructuredModel(
        trace, roles=roles, api_key="offline-test-key", base_url="https://offline.invalid/v1",
        model="offline", context_limit_tokens=1000,
    )
    for actor in ("i:one", "i:two"):
        answer, finish, _, _, _ = await backend.invoke(role, {"instance_handle": actor}, tools, 1000)
        [call] = native_actions(answer, finish)
        assert call["function"]["arguments"] == raw
        assert native_action(call, {"assert_structure"})[1] == {"assertions": [OBSERVED]}
        assert replies[-1]["tools"] == tools
        assert replies[-1]["messages"][0] == {"role": "system", "content": role.instructions}


def test_aggregate_is_one_real_result_and_mixed_status_cannot_claim_success():
    committed = StructuralAssertionOutcome(
        index=0,
        outcome="WRITTEN",
        changes=["ATTRIBUTES"],
        assurance="DETERMINISTIC",
        refs=["topology:node:c0"],
        basis_indices=[0],
    )
    rejected = StructuralAssertionOutcome(
        index=1,
        outcome="INSUFFICIENT_BASIS",
        code="ROUTE_RECORD_NOT_PRESENT",
    )
    result = structural_assertion_result("PARTIAL", [committed, rejected])
    reply = tool_result("actual-provider-call", result)
    assert reply["role"] == "tool" and reply["tool_call_id"] == "actual-provider-call"
    assert [row["outcome"] for row in json.loads(reply["content"])["results"]] == [
        "WRITTEN",
        "INSUFFICIENT_BASIS",
    ]
    with pytest.raises(ValidationError):
        structural_assertion_result("COMPLETED", [committed, rejected])
    with pytest.raises(ValidationError):
        structural_assertion_result("PARTIAL", [rejected, committed])


@pytest.mark.parametrize("cap", [96, 216])
def test_private_archive_enforces_count_and_never_becomes_a_tool_message(tmp_path, cap):
    root = tmp_path / "private"
    secret = "fixture-archive-private-key"
    archive = LocalModelDebugArchive(root, "case:offline", secret, max_records=cap)
    tool = _write_tool(AgentRoleRegistry.from_package())["function"]
    schema = json.dumps(tool["parameters"])
    assert archive.write_call({"actor": secret}, "", b"{}", schema, None, ()) == {
        "status": "SENSITIVE_CONTENT",
    }
    bind = {"actor": "i:fixture", "turn": "fixture-turn"}
    raw = json.dumps({"assertions": [{**OBSERVED, "reason": secret}]})
    for _ in range(cap):
        result = archive.write_call(bind, "", b"{}", schema, raw, ())
        assert result["status"] == "SAVED"
        path = root / Path(result["ref"])
        saved = json.loads(path.read_bytes())
        assert not saved["replayable"] and "tool_call_id" not in saved
        assert secret not in json.dumps(saved)
    assert archive.write_call(bind, "", b"{}", schema, raw, ()) == {"status": "RUN_LIMIT"}


def test_actual_max_batch_respects_wire_bound_and_provider_identity():
    value = {
        **OBSERVED,
        "attributes": {"one": ["a" * 512] * 8, "two": ["b" * 512] * 8, "three": ["c" * 512] * 8},
    }

    def encode(item):
        return json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()

    lists = tuple(value["attributes"].values())
    while len(encode(value)) > MAX_STRUCTURAL_ITEM_BYTES:
        row, index = next(
            (row, index)
            for row in reversed(lists)
            for index in reversed(range(len(row)))
            if len(row[index]) > 1
        )
        row[index] = row[index][:-1]
    assert len(encode(value)) == MAX_STRUCTURAL_ITEM_BYTES
    raw = encode({"assertions": [value] * 4})
    assert len(raw) == 49_172
    call_id = "provider-" + "r" * 5000
    proposal = {
        "id": call_id,
        "type": "function",
        "function": {"name": "assert_structure", "arguments": raw.decode().ljust(65_536)},
    }
    _, args = tool_arguments(proposal, {"assert_structure"}, allow_trailing_comma=False)
    parsed = ScopingStructuralAssertions.model_validate(args)
    assert all(validate_structural_assertion(item).kind == "attribute" for item in parsed.assertions)
    assert tool_result(call_id, {"status": "ok"})["tool_call_id"] == call_id
    proposal["function"]["arguments"] += " "
    with pytest.raises(ModelCallFailed) as rejected:
        native_action(proposal, {"assert_structure"})
    assert rejected.value.code == "TOOL_ARGUMENTS_TOO_LARGE"
