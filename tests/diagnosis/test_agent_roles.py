from pathlib import Path

import pytest

from anthill.agents.models import InvalidRoleConfiguration
from anthill.agents.registry import AgentRoleRegistry

PROMPT_FILES = {
    "diagnosis.scoping": "scoping.md",
    "diagnosis.general": "diagnosis.md",
    "diagnosis.verifier": "verifier.md",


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


}


@pytest.mark.parametrize("role_id", PROMPT_FILES)
def test_packaged_role_uses_full_prompt(role_id: str) -> None:
    registry = AgentRoleRegistry.from_package()
    definition = registry.blueprint(role_id)
    prompts = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    assert definition.description == ROLE_DUTIES[role_id]
    assert definition.instructions == (prompts / PROMPT_FILES[role_id]).read_text("utf-8")
    override = registry.blueprint(role_id, model="custom-model")
    assert override.model == "custom-model"
    assert override.configuration_fingerprint != definition.configuration_fingerprint
    assert registry.blueprint(role_id) is definition
    reloaded = AgentRoleRegistry.from_package().get(role_id)
    assert reloaded.configuration_fingerprint == definition.configuration_fingerprint


def test_unknown_role_cannot_be_created_by_model_override() -> None:
    with pytest.raises(InvalidRoleConfiguration, match="Unknown agent role"):
        AgentRoleRegistry.from_package().blueprint("unknown.role", model="custom-model")


def test_role_resources_must_stay_in_their_directory(tmp_path: Path) -> None:
    with pytest.raises(InvalidRoleConfiguration, match="single directory name"):
        AgentRoleRegistry.from_package(subdirectory="../outside")
    prompts = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    config = (prompts / "diagnosis.toml").read_text("utf-8")
    (tmp_path / "diagnosis.toml").write_text(config.replace("diagnosis.md", "../outside.md"))
    with pytest.raises(InvalidRoleConfiguration, match="sibling Markdown file"):
        AgentRoleRegistry.from_directory(tmp_path)


@pytest.mark.parametrize("role_id", PROMPT_FILES)
def test_role_prompt_is_methodology_not_host_contract(role_id: str) -> None:
    instructions = AgentRoleRegistry.from_package().blueprint(role_id).instructions
    for leaked_detail in HOST_LEAKS:
        assert leaked_detail not in instructions


def test_diagnosis_prompt_allows_scoped_config_fallback_with_real_anchor() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    assert "`observe`" in instructions
    assert "configuration anchors" in instructions
    assert "independent, applicable full-mechanism support" in instructions
    assert "READ_DEVICE_CONFIG" not in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "structure_update" in instructions
    assert "Leave incident-level causation to diagnosis" in instructions
    assert "Configured membership, physical adjacency, and actual forwarding" in instructions
    assert all(field in instructions for field in ("handoff_readiness", "unresolved_premises", "limitations"))
    assert "record_lead" not in instructions and "record_unknown" not in instructions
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
async def test_scoping_scope_interpretation_and_investigation_have_distinct_instructions() -> None:
    from anthill.entrypoints.interpretation import draft_interpretation
    from anthill.agents.scoping.agent import ModelScopingAgent
    from anthill.agents.scoping.merge import TaskInterpretationProposal, propose_task_interpretation

    captured: list[str] = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            captured.append(instructions)
            assert set(payload) == {"question", "draft", "gaps", "readable_devices"}
            return TaskInterpretationProposal()

        async def propose_tools(self, role, instructions, messages, tools):
            captured.append(instructions)
            return {"role": "assistant", "tool_calls": []}

    roles = AgentRoleRegistry.from_package()
    agent = ModelScopingAgent(Model(), roles=roles)
    await propose_task_interpretation(
        Model(), draft_interpretation("VRRP dual master on CORE_SW_01"), (), frozenset({"CORE_SW_01"}),
    )
    await agent.propose_tools([{"role": "user", "content": "What adjacent devices share VLAN 120?"}], [])
    packaged = roles.blueprint("diagnosis.scoping").instructions
    assert "unresolved_constraint_quotes" in captured[0]
    assert "submit_topology_update" not in captured[0]
    assert captured[1] == packaged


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
    monkeypatch.setattr("anthill.agents.registry.files", lambda _: tmp_path)

    with pytest.raises(InvalidRoleConfiguration, match="No agent roles configured"):
        AgentRoleRegistry.from_package()

    registry = AgentRoleRegistry.from_package(subdirectory="proposed_repair")
    assert registry.blueprint("diagnosis.repair").instructions == "Repair proposal instructions."

    (repair / "duplicate.toml").write_text(config, encoding="utf-8")
    with pytest.raises(InvalidRoleConfiguration, match="Duplicate role ID"):
        AgentRoleRegistry.from_package(subdirectory="proposed_repair")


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


@pytest.mark.parametrize("value", ["0", "-1", "true", "0.5", '"90"'])
def test_scoping_handoff_timeout_requires_positive_seconds(tmp_path, value):
    source = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    config = (source / "scoping.toml").read_text()
    (tmp_path / "scoping.md").write_text("Scoping test")
    path = tmp_path / "scoping.toml"
    path.write_text("\n".join(
        f"handoff_timeout_seconds = {value}" if line.startswith("handoff_timeout_seconds") else line
        for line in config.splitlines()
    ))
    with pytest.raises(InvalidRoleConfiguration, match="handoff_timeout_seconds"):
        AgentRoleRegistry.from_directory(tmp_path)
