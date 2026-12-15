"""The Scoping prompt travels unchanged and does not prescribe native action order."""

import json

from test_interaction_c0_native_wire import diagnose, response
from test_p2_material_visibility import READ, Replay
from test_runtime_evaluation import WAIT

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.resources import BudgetResource

ROLE = "diagnosis.scoping"


async def test_exact_scope_prompt_and_independent_action_order(tmp_path, monkeypatch):
    from anthill.ctbench import CTBenchCase

    definition = AgentRoleRegistry.from_package().get(ROLE)
    prompt = definition.instructions
    assert "actual forwarding" in prompt
    assert ("Ground each assertion in delivered evidence" in prompt
            or "Ground structural knowledge in available evidence and preserve its sources" in prompt)
    assert not any(token in prompt.casefold() for token in ("q37", "core_sw", "vlanif110"))
    replay = Replay()
    turns = []

    async def provider(body, ctx):
        turns.append(ctx)
        assert body["messages"][0] == {"role": "system", "content": prompt}
        roles = [message["role"] for message in body["messages"]]
        if len(turns) == 1:
            assert roles == ["system", "user"]
        if len(turns) == 2:
            assert roles == ["system", "assistant", "tool", "tool", "user"]
            assistant, *results = body["messages"][1:-1]
            assert [call["id"] for call in assistant["tool_calls"]] == [
                result["tool_call_id"] for result in results
            ]
        static = json.dumps([body["messages"][0], body["tools"]]).lower()
        assert not any(token in static for token in ("edge_a ", "vlanif100", "vlanif120", "core_sw_01", "fw_02"))
        schemas = {row["function"]["name"]: row["function"] for row in body["tools"]}
        if len(turns) > 2:
            assert set(schemas) == {"handoff"}
            assert ctx["handoff"]["reason_code"] == "WAIT"
            return response(WAIT)
        assert {"read_cli", "query_topology", "record_topology", "correct_topology", "handoff"} <= schemas.keys()
        assert not {"read_network", "read_network_state"} & schemas.keys()
        assert set(schemas["read_cli"]["parameters"]["properties"]) == {"device", "command", "purpose"}
        named = {"read_cli", "query_topology", "inspect_evidence", "read_observation",
                 "search_observations", "recall_context",
                 "record_topology", "correct_topology"}
        assert all(schemas[name]["description"] for name in named if name in schemas)
        assert "No match does not prove absence" in schemas["query_topology"]["description"]
        query = schemas["query_topology"]["parameters"]
        assert set(query["properties"]) == {"node", "address", "relation", "limit"}
        support = {"sources", "basis", "note"}
        assert set(schemas["record_topology"]["parameters"]["properties"]) == support | {"nodes", "relations"}
        assert set(schemas["correct_topology"]["parameters"]["properties"]) == support | {
            "reason", "replace_properties", "replace_relation_properties",
            "retract_properties", "retract_nodes", "retract_relations",
        }
        assert "why it matters" in schemas["read_cli"]["parameters"]["properties"]["purpose"]["description"]
        assert set(schemas["handoff"]["parameters"]["properties"]) == {
            "receiver", "content", "references",
        }
        if len(turns) == 1:
            return response(READ, ("query_topology", {}))
        if len(turns) == 2:
            batch = ctx["projection"]["feedback"]
            assert [row["name"] for row in batch] == ["read_cli", "query_topology"]
            assert [row["ordinal"] for row in batch] == [0, 1]
            assert all(json.loads(row["content"])["outcome"] == "EXECUTED" for row in results)
        return response(WAIT)

    result, store, wires = await diagnose(
        tmp_path, monkeypatch, replay.environment(),
        CTBenchCase(98, "wire-test", "Destination 192.0.2.10 is unreachable from EXAMPLE."),
        provider,
    )
    assert replay.reads == 1 and len(turns) == 5
    assert all("handoff_readiness" not in json.dumps(body) for body, _ in wires)
    with store.transaction(write=False) as tx:
        budget = tx.budget(result.case_id)[1]
        assert budget.used[BudgetResource.NETWORK_READ] == 1
