"""Real native menu contracts: no hidden role work order and no optional read authorization."""

from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.observations import ContextEpochs
from anthill.host.executor import runtime_hooks
from anthill.host.tools import action_tools



def test_independent_hva_menu_reuses_four_primitive_shapes_without_identity_fields():
    roles = AgentRoleRegistry.from_package()
    verifier = roles.get("diagnosis.verifier")
    hooks = runtime_hooks(
        roles=roles,
        read_gateway=None,

        epochs=ContextEpochs(),
    )
    tools = {
        row["function"]["name"]: row["function"]["parameters"] for row in action_tools()
    }
    assert {"request", "report", "inform", "handoff"} <= tools.keys()
    assert set(tools["request"]["properties"]) == {"receiver", "hypothesis", "instruction", "targets", "references"}
    assert set(tools["report"]["properties"]) == {"request_id", "reason", "coverage", "verdict", "references"}
    assert set(tools["report"]["required"]) == {"request_id"}
    assert tools["request"]["additionalProperties"] is False
    assert tools["report"]["additionalProperties"] is False
    assert "evaluate_independently" not in verifier.tool_tags
    assert "evaluate_independently" not in hooks["tools"]
    assert not set(verifier.tool_tags) & {"verify", "report", "request_discovery", "conclude"}
