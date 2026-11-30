from pathlib import Path

import pytest

from anthill.diagnosis.agents.exceptions import InvalidRoleConfiguration
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.openai_agents import OpenAIAgentsFactory

ROLES = {
    "diagnosis.scoping": "scoping",
    "diagnosis.general": "diagnosis",
}


@pytest.mark.parametrize(("role_id", "prompt_name"), ROLES.items())
def test_packaged_role_uses_full_prompt(role_id: str, prompt_name: str) -> None:
    registry = AgentRoleRegistry.from_package()
    definition = registry.blueprint(role_id)
    prompts = Path(__file__).resolve().parents[2] / "src/anthill/diagnosis/agents/definitions"

    assert definition.instructions == (prompts / f"{prompt_name}.md").read_text("utf-8")
    override = registry.blueprint(role_id, model="custom-model")
    assert override.model == "custom-model"
    assert override.configuration_fingerprint != definition.configuration_fingerprint
    assert registry.blueprint(role_id) is definition


def test_scoping_prompt_lists_only_candidate_domain_enum_values() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    expected = {
        "CONNECTIVITY",
        "L2_CONNECTIVITY",
        "INTERFACE_STATE",
        "FIRST_HOP_REDUNDANCY",
        "ROUTE_PROPAGATION",
        "ROUTING_POLICY",
        "ROUTE_SELECTION_INSTALLATION",
        "FORWARDING",
    }
    for domain in expected:
        assert domain in instructions
    assert "omit the field when no listed mechanism fits" in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "Do not infer an unobserved required property" in instructions
    for leaked_detail in (
        "two peers",
        "peer's real interface address",
        "virtual address",
        "address conflict",
    ):
        assert leaked_detail not in instructions


def test_nested_roles_load_separately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    definitions = tmp_path / "definitions"
    repair = definitions / "proposed_repair"
    repair.mkdir(parents=True)
    (repair / "prompt.md").write_text("Repair proposal instructions.", encoding="utf-8")
    config = """\
id = "diagnosis.repair"
version = 1
name = "Repair"
description = "Propose a repair"
model = "test-model"
capabilities = []
tool_tags = []
max_turns = 1
max_seconds = 10
prompt_file = "prompt.md"
"""
    (repair / "repair.toml").write_text(config, encoding="utf-8")
    monkeypatch.setattr("anthill.diagnosis.agents.registry.files", lambda _: tmp_path)

    with pytest.raises(InvalidRoleConfiguration, match="No agent roles configured"):
        AgentRoleRegistry.from_package()

    registry = AgentRoleRegistry.from_package(subdirectory="proposed_repair")
    assert registry.blueprint("diagnosis.repair").instructions == "Repair proposal instructions."

    (repair / "duplicate.toml").write_text(config, encoding="utf-8")
    with pytest.raises(InvalidRoleConfiguration, match="Duplicate role ID"):
        AgentRoleRegistry.from_package(subdirectory="proposed_repair")


def test_factory_builds_all_registered_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("agents")
    from agents import Agent, OpenAIChatCompletionsModel

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    registry = AgentRoleRegistry.from_package()
    factory = OpenAIAgentsFactory()

    for role_id in ROLES:
        blueprint = registry.blueprint(role_id)
        agent = factory.build(blueprint)
        assert isinstance(agent, Agent)
        assert agent.name == blueprint.name
        assert agent.instructions == blueprint.instructions
        assert isinstance(agent.model, OpenAIChatCompletionsModel)
        assert agent.model.model == blueprint.model
        assert agent.tools == []
