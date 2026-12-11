"""K3 native assertion grammar and private record shape, all exchanges offline."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
from pydantic import ValidationError

from anthill.contracts.topology_update import (
    MAX_STRUCTURAL_ITEM_BYTES,
    StructuralAssertionOutcome,
    StructuralLocator,
    structural_assertion_result,
    validate_structural_assertion,
)
from anthill.diagnosis.agents.native_tools import tool_arguments, tool_result
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.scoping.agent import ModelScopingAgent
from anthill.diagnosis.scoping.native_tools import (
    ScopingToolAvailability,
    scoping_native_action,
    scoping_native_tools,
)
from anthill.infrastructure.agent_backends.model_debug import (
    MAX_RECORD_BYTES,
    MAX_RUN_BYTES,
    LocalModelDebugArchive,
    scoping_assertion_private_bound,
)
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

AVAILABLE = ScopingToolAvailability({}, evidence_available=True, relations_available=True)
OBSERVED = {
    "kind": "attribute",
    "subject": {"device": "CORE_SW_01", "type": "interface", "name": "Vlanif202"},
    "attributes": {"reported_route": {"prefix": "0.0.0.0/0", "next_hop": "10.1.200.5"}},
    "basis_refs": ["span:" + "a" * 64],
}


def _write_tool(tools):
    return next(row for row in tools if row["function"]["name"] == "structure_update")


def _item_schema(parameters):
    items = parameters["properties"]["assertions"]["items"]
    return parameters["$defs"][items["$ref"].rsplit("/", 1)[-1]] if "$ref" in items else items


def test_initial_tool_is_closed_and_directed_keeps_legacy_fields():
    initial = scoping_native_tools(AVAILABLE, initial_assertions=True)
    old = scoping_native_tools(AVAILABLE)
    assert [t["function"]["name"] for t in initial] == [t["function"]["name"] for t in old]
    schema = _write_tool(initial)["function"]["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["assertions"]
    assert set(schema["properties"]) == {"assertions"}
    assert schema["properties"]["assertions"]["minItems"] == 1
    assert schema["properties"]["assertions"]["maxItems"] == 4
    choices = _item_schema(schema)["oneOf"]
    assert len(choices) == 3
    defs = [schema["$defs"][choice["$ref"].rsplit("/", 1)[-1]] for choice in choices]
    assert {definition["properties"]["kind"]["const"] for definition in defs} == {
        "object",
        "attribute",
        "relation",
    }
    assert all(definition["additionalProperties"] is False for definition in defs)
    assert set(_write_tool(old)["function"]["parameters"]["properties"]) == {
        "basis_refs",
        "objects",
        "relations",
        "removals",
    }
    assert [
        t["function"]["name"]
        for t in scoping_native_tools(
            ScopingToolAvailability({}, topology_update_available=False, skills_available=False),
            initial_assertions=True,
        )
    ] == ["handoff"]


def test_good_items_survive_bad_siblings_only_after_strict_outer_admission():
    admitted = scoping_native_action(
        "structure_update",
        {"assertions": [OBSERVED, {**OBSERVED, "legacy_field": 3}, 98]},
        AVAILABLE,
        initial_assertions=True,
    )
    assert admitted.kind == "SUBMIT_STRUCTURAL_ASSERTIONS"
    validated = validate_structural_assertion(admitted.assertions[0])
    assert isinstance(validated.subject, StructuralLocator)
    assert validated.subject.device == "CORE_SW_01"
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
            scoping_native_action("structure_update", wrong, AVAILABLE, initial_assertions=True)
    with pytest.raises(ValidationError):
        scoping_native_action("structure_update", {"assertions": [OBSERVED]}, AVAILABLE)


def test_route_alias_and_bounded_nesting_are_schema_checked():
    route = {"reported_route": {"prefix": "0.0.0.0/0"}}
    for key in ("REPORTED_ROUTE", "observed_route"):
        assert (
            validate_structural_assertion({**OBSERVED, "attributes": {key: route}}).kind
            == "attribute"
        )
    for invalid in (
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
async def test_initial_and_directed_prompt_contracts_on_real_sdk_wire(monkeypatch):
    seen = []
    old_client = openai.AsyncOpenAI
    raw_argument = json.dumps({"assertions": [OBSERVED]}, ensure_ascii=False, indent=2)
    directed_argument = '{ "objects": [] }'

    async def respond(request):
        assert str(request.url) == "https://offline-assertions.invalid/chat/completions"
        seen.append(json.loads(request.content))
        parameters = _write_tool(seen[-1]["tools"])["function"]["parameters"]
        supplied = raw_argument if "assertions" in parameters["properties"] else directed_argument
        return httpx.Response(
            200,
            json={
                "id": "completion-offline",
                "object": "chat.completion",
                "created": 1,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "assertions-1",
                                    "type": "function",
                                    "function": {
                                        "name": "structure_update",
                                        "arguments": supplied,
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
        )

    def mock_client(**kwargs):
        return old_client(
            **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        )

    monkeypatch.setattr(openai, "AsyncOpenAI", mock_client)
    backend = OpenAIStructuredModel(
        SimpleNamespace(case_id="case:k3-offline", append=lambda *_: None),
        api_key="offline-assertions-test",
        base_url="https://offline-assertions.invalid",
        model="deepseek-flash",
        deepseek_thinking=False,
    )
    for target in (False, False, True):
        agent = ModelScopingAgent(backend, initial_assertions=target)
        tools = scoping_native_tools(AVAILABLE, initial_assertions=target)
        reply = await agent.propose_tools([{"role": "user", "content": "{}"}], tools)
        assert reply["tool_calls"][0]["function"]["arguments"] == (
            raw_argument if target else directed_argument
        )
        assert seen[-1]["tools"] == tools
        assert seen[-1]["messages"][0]["role"] == "system"
    directed = AgentRoleRegistry.from_package().get("diagnosis.scoping").instructions
    assert seen[0]["messages"][0]["content"] == seen[1]["messages"][0]["content"] == directed
    assert "`node_ref`" in directed
    assert "`node_ref`" not in seen[2]["messages"][0]["content"]
    initial = seen[2]["messages"][0]["content"]
    assert all(f"## {part}\n" in initial for part in (
        "Mission", "Investigation", "Knowledge construction", "Handoff",
    ))
    assert "A rejected item is not committed" in initial
    assert set(_write_tool(seen[2]["tools"])["function"]["parameters"]["properties"]) == {"assertions"}
    assert tool_arguments(reply["tool_calls"][0], {"structure_update"})[1] == {
        "assertions": [OBSERVED],
    }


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
def test_item_private_records_share_real_archive_count_and_are_not_tool_messages(tmp_path, cap):
    root = tmp_path / "private"
    archive = LocalModelDebugArchive(
        root, "case:k3-offline", "fixture-archive-private-key", max_records=cap
    )
    bind = {
        "invocation": "scoping:offline:2",
        "item_index": 1,
        "tool_call_id": "actual-provider-call",
    }
    payload = {"result": {"index": 1, "outcome": "INVALID_ARGUMENTS", "code": "INVALID_ARGUMENTS"}}
    assert archive.scoping_interaction_room() == (cap, MAX_RUN_BYTES)
    assert archive.write_scoping_interaction(
        "structure_item_outcome",
        bind,
        {
            "result": {**payload["result"], "detail": "fixture-archive-private-key"},
        },
    ) == {"status": "SENSITIVE_CONTENT"}
    assert archive.write_scoping_interaction(
        "structure_item_outcome", {**bind, "item_index": 0}, payload
    ) == {
        "status": "UNSAFE_ENVELOPE",
    }
    first = archive.write_scoping_interaction("structure_item_outcome", bind, payload)
    path = root / Path(first["ref"])
    assert archive.scoping_interaction_room() == (cap - 1, MAX_RUN_BYTES - path.stat().st_size)
    stored = json.loads(path.read_bytes())
    assert stored == {"kind": "structure_item_outcome", "binding": bind, "payload": payload}
    assert "role" not in stored["payload"]
    for _ in range(cap - 1):
        assert (
            archive.write_scoping_interaction("structure_item_outcome", bind, payload)["status"]
            == "SAVED"
        )
    assert archive.scoping_interaction_room()[0] == 0
    assert archive.write_scoping_interaction("structure_item_outcome", bind, payload) == {
        "status": "RUN_LIMIT"
    }


def test_actual_max_batch_private_preflight_uses_real_call_id_and_binding(tmp_path):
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
        "function": {"name": "structure_update", "arguments": raw.decode().ljust(65_536)},
    }
    _, args = tool_arguments(proposal, {"structure_update"}, allow_trailing_comma=False)
    parsed = scoping_native_action("structure_update", args, AVAILABLE, initial_assertions=True)
    assert all(
        validate_structural_assertion(item).kind == "attribute" for item in parsed.assertions
    )
    bind = {"invocation": "scoping:case:run:2", "delegation_id": "scoping:case:run", "round": 2}
    archive = LocalModelDebugArchive(tmp_path / "private", "case:k3-offline", None, max_records=96)
    assistant = {"role": "assistant", "tool_calls": [proposal]}
    first = archive.write_scoping_interaction("assistant_received", bind, assistant)
    assert first["status"] == "SAVED"
    upper = scoping_assertion_private_bound(bind, call_id, 4)
    assert upper is not None
    assert scoping_assertion_private_bound(bind, "b" * MAX_RECORD_BYTES, 4) is None
    assert scoping_assertion_private_bound(bind, call_id, 5) is None

    outcomes = [
        StructuralAssertionOutcome(
            index=index,
            outcome="WRITTEN",
            refs=["topology:node:" + str(n) * 82 for n in range(3)],
            changes=["STRUCTURE", "ATTRIBUTES", "SOURCE"],
            assurance="GROUNDED_INTERPRETATION",
            code="C" * 64,
            field_path="a" * 128,
            detail='"' * 512,
            basis_indices=list(range(8)),
        )
        for index in range(4)
    ]
    before = archive.scoping_interaction_room()
    for result in outcomes:
        saved = archive.write_scoping_interaction(
            "structure_item_outcome",
            {**bind, "tool_call_id": call_id, "item_index": result.index},
            {"result": result.model_dump(mode="json", exclude_none=True)},
        )
        assert saved["status"] == "SAVED"
    aggregate = tool_result(call_id, structural_assertion_result("COMPLETED", outcomes))
    assert archive.write_scoping_interaction("tool_outcome", bind, aggregate)["status"] == "SAVED"
    after = archive.scoping_interaction_room()
    assert before[0] - after[0] == 5 and 0 < before[1] - after[1] <= upper
