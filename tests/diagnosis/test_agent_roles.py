from pathlib import Path

import pytest

from anthill.diagnosis.agents.exceptions import InvalidRoleConfiguration
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.openai_agents import OpenAIAgentsFactory

ROLE_VERSIONS = {
    "diagnosis.scoping": 10,
    "diagnosis.general": 31,
    "diagnosis.verifier": 21,
}

REPAIR_ROLE_VERSIONS = {
    "repair.synthesis": 4,
    "repair.analysis": 4,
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
    "constraint_source_quotes",
    "requested_constraints",
    "verification_capabilities",
    "POLICY_EVALUATES_TO",
    "covering_prefixes",
    "reconstruct_path",
    "refresh_reason",
    "raw_window",
)


ROLE_DUTIES = {
    "diagnosis.scoping": "Discover and refine network context, structural relationships, and dependencies relevant to diagnosis",
    "diagnosis.general": "Generate and refine fault hypotheses through evidence-grounded causal reasoning and progressive fault localization",
    "diagnosis.verifier": "Investigate assigned hypotheses through evidence acquisition, condition analysis, and counterevidence exploration",
    "repair.synthesis": "Determine the local configuration changes needed to resolve the diagnosed failure",
    "repair.analysis": "Evaluate the consequences and remaining requirements of a candidate revision",
}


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
    assert definition.description == ROLE_DUTIES[role_id]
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


def test_diagnosis_prompt_allows_scoped_config_fallback_with_real_anchor() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    assert "`UNRESOLVED` or `BLOCKED`" in instructions
    assert "`READ_DEVICE_CONFIG`" in instructions
    assert "granted scope, authorization, and budget" in instructions
    assert "exact `subject_key` and evidence ID from the same current evidence record" in instructions
    assert "Never invent a subject or infer runtime causal contribution from configuration alone" in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "what additional structural knowledge" in instructions.lower()
    assert "without inventing path segments" in instructions
    for leaked_detail in (
        "two peers",
        "peer's real interface address",
        "virtual address",
        "address conflict",
        "constraint_source_quotes",
        "candidate_domains",
    ):
        assert leaked_detail not in instructions


@pytest.mark.asyncio
async def test_scoping_runtime_uses_packaged_instructions_only() -> None:
    from anthill.case.interpretation import draft_interpretation
    from anthill.diagnosis.scoping.agent import (
        ModelScopingAgent,
        ScopingAgentProposal,
        ScopingAgentRequest,
    )

    captured: list[str] = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            captured.append(instructions)
            return ScopingAgentProposal()

        async def propose_tools(self, role, instructions, messages, tools):
            captured.append(instructions)
            return {"role": "assistant", "tool_calls": []}

    agent = ModelScopingAgent(Model())
    await agent.interpret(ScopingAgentRequest(
        case_id="case:1",
        question="VRRP dual master on CORE_SW_01",
        draft=draft_interpretation("VRRP dual master on CORE_SW_01"),
        known_devices=("CORE_SW_01",),
        readable_devices=("CORE_SW_01",),
    ))
    await agent.propose_tools([{"role": "user", "content": "What adjacent devices share VLAN 120?"}], [])
    packaged = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions
    assert captured == [packaged, packaged]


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


def test_static_knowledge_routes_are_rejected(tmp_path: Path) -> None:
    definitions = tmp_path / "definitions"
    definitions.mkdir()
    (definitions / "prompt.md").write_text("Instructions.", encoding="utf-8")
    (definitions / "role.toml").write_text(
        """\
id = "diagnosis.general"
version = 1
name = "General"
description = "Explain symptoms"
model = "test-model"
capabilities = []
tool_tags = []
max_turns = 1
max_seconds = 10
prompt_file = "prompt.md"

[[knowledge_routes]]
skill_id = "diagnostic.ospf"
next_agent = "diagnosis.ospf"
""",
        encoding="utf-8",
    )
    with pytest.raises(InvalidRoleConfiguration, match="unknown fields.*knowledge_routes"):
        AgentRoleRegistry.from_directory(definitions)
