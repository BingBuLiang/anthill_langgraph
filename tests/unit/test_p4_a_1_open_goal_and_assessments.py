"""Real native menu contracts: no hidden role work order and no optional read authorization."""

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.epochs import ContextEpochs
from anthill.host.executor import runtime_hooks
from anthill.host.native_tools import communication_tools
from anthill.network.capabilities import containerlab_capabilities


def test_independent_hva_menu_reuses_four_primitive_shapes_without_identity_fields():
    roles = AgentRoleRegistry.from_package()
    verifier = roles.get("diagnosis.verifier")
    hooks = runtime_hooks(
        roles=roles,
        read_gateway=None,
        capabilities=containerlab_capabilities(),
        epochs=ContextEpochs(),
    )
    tools = {
        row["function"]["name"]: row["function"]["parameters"] for row in communication_tools(capability="diagnosis.verifier")
    }
    assert {"request", "report", "inform", "handoff"} <= tools.keys()
    assert set(tools["request"]["properties"]) == {"receiver", "content", "references"}
    assert set(tools["report"]["properties"]) == {"request_id", "content", "references", "reviews"}
    assert set(tools["report"]["required"]) == {"request_id"}
    assert tools["request"]["additionalProperties"] is False
    assert tools["report"]["additionalProperties"] is False
    assert "evaluate_independently" not in verifier.tool_tags
    assert "evaluate_independently" not in hooks["tools"]
    nested = tools["report"]["properties"]["reviews"]["items"]
    assert nested["additionalProperties"] is False
    assert set(nested["properties"]) == set(nested["required"]) == {
        "target_ref", "coverage", "verdict", "references", "reason",
    }
    assert not set(verifier.tool_tags) & {"verify", "report", "request_discovery", "conclude"}
