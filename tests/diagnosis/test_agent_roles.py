from pathlib import Path

import pytest

from anthill.diagnosis.agents.exceptions import InvalidRoleConfiguration
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.openai_agents import OpenAIAgentsFactory

ROLE_VERSIONS = {
    "diagnosis.scoping": 8,
    "diagnosis.general": 27,
    "diagnosis.verifier": 18,
}

REPAIR_ROLE_VERSIONS = {
    "repair.synthesis": 3,
    "repair.analysis": 3,
}

PROMPT_FILES = {
    "diagnosis.scoping": "scoping.md",
    "diagnosis.general": "diagnosis.md",
    "diagnosis.verifier": "verifier.md",
    "repair.synthesis": "repair/synthesis.md",
    "repair.analysis": "repair/analysis.md",
}

HOST_LEAKS = (
    "Production contracts",
    "candidate_domains[].domain",
    "protocol_domains",
    "scope_prior",
    "fault_port",
    "fault_reason",
    "line-record",
    "question_dispositions",
    "admission_correction_history",
    "already_available_read",
    "FormalClaim",
    "allow_decisive_claims",
    "finding_refs",
    "verification_capabilities",
    "POLICY_EVALUATES_TO",
    "covering_prefixes",
    "reconstruct_path",
    "refresh_reason",
    "raw_window",
)


def _registry(role_id: str) -> AgentRoleRegistry:
    if role_id.startswith("repair."):
        return AgentRoleRegistry.from_package(subdirectory="repair")
    return AgentRoleRegistry.from_package()


@pytest.mark.parametrize("role_id", tuple(ROLE_VERSIONS) + tuple(REPAIR_ROLE_VERSIONS))
def test_packaged_role_uses_full_prompt(role_id: str) -> None:
    registry = _registry(role_id)
    definition = registry.blueprint(role_id)
    prompts = Path(__file__).resolve().parents[2] / "src/anthill/diagnosis/agents/definitions"
    expected = {**ROLE_VERSIONS, **REPAIR_ROLE_VERSIONS}[role_id]

    assert definition.definition_version == expected
    assert definition.instructions == (prompts / PROMPT_FILES[role_id]).read_text("utf-8")
    override = registry.blueprint(role_id, model="custom-model")
    assert override.model == "custom-model"
    assert override.configuration_fingerprint != definition.configuration_fingerprint
    assert registry.blueprint(role_id) is definition


@pytest.mark.parametrize("role_id", tuple(ROLE_VERSIONS) + tuple(REPAIR_ROLE_VERSIONS))
def test_role_prompt_is_methodology_not_host_contract(role_id: str) -> None:
    instructions = _registry(role_id).blueprint(role_id).instructions
    for leaked_detail in HOST_LEAKS:
        assert leaked_detail not in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "what additional knowledge about the network environment" in instructions.lower()
    assert "Do not complete it by conjecture" in instructions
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

    for role_id in ROLE_VERSIONS:
        blueprint = registry.blueprint(role_id)
        agent = factory.build(blueprint)
        assert isinstance(agent, Agent)
        assert agent.name == blueprint.name
        assert agent.instructions == blueprint.instructions
        assert isinstance(agent.model, OpenAIChatCompletionsModel)
        assert agent.model.model == blueprint.model
        assert agent.tools == []
