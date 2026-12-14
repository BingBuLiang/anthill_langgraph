from pathlib import Path

import pytest

from anthill.agents.models import InvalidRoleConfiguration
from anthill.agents.registry import AgentRoleRegistry
from anthill.case.result_contract import FaultLocation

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
    tags = set(AgentRoleRegistry.from_package().get(role_id).tool_tags)
    assert {"query_topology", "record_topology", "correct_topology"} <= tags
    if role_id == "diagnosis.scoping":
        guidance = (
            "Record useful network discoveries incrementally with record_topology. "
            "Correct earlier knowledge with correct_topology when new observations invalidate it. "
            "Do not wait until the entire topology is understood."
        )
        assert instructions.count(guidance) == 1
        instructions = instructions.replace(guidance, "")
    assert not any(name in instructions for name in (*tags, "native_tool_call_id", "request_id", "target_ref"))
    if role_id == "diagnosis.verifier":
        assert "After completing a REPORT, WAIT" in instructions
    scoring = "For a task with explicit scoring categories,"
    for paragraph in instructions.split("\n\n"):
        if role_id != "diagnosis.general" or not paragraph.startswith(scoring):
            assert "fault_port" not in paragraph and "fault_reason" not in paragraph


def test_diagnosis_prompt_separates_grounded_locations_from_task_output() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    assert set(FaultLocation.model_fields) == {"device", "object", "fault_kind", "references"}
    assert "Ground every fault location" in instructions
    assert "complete relevant coverage of one capture" in instructions
    assert "task scoring categories" in instructions
    assert "independent HVA assessment" in instructions
    assert "Premise support alone" in instructions
    assert "coexisting and interacting faults" in instructions
    assert "READ_DEVICE_CONFIG" not in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert ("Topology Pool only for network structure, configuration facts and operational state" in instructions
            or ("Keep causal explanations separate from topology" in instructions
                and "Record the underlying configuration and state" in instructions))
    assert ("Ground each assertion in delivered evidence" in instructions
            or "Ground structural knowledge in available evidence and preserve its sources" in instructions)
    assert "actual forwarding" in instructions
    assert ("anomalies and candidate causal explanations through HANDOFF or REPORT" in instructions
            or ("communicate the diagnostic significance of anomalies and possible causes as leads for diagnosis"
                in instructions and "Hand off when GDA has a grounded starting point" in instructions))
    assert ("Remain available for later requests" in instructions
            or ("Answer delegated questions" in instructions and "wait when no useful work remains" in instructions))
    assert not any(f"`{name}`" in instructions for name in ("observe", "look", "explore", "structure_update"))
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
    from anthill.agents.scoping.merge import TaskInterpretationProposal, propose_task_interpretation

    captured: list[str] = []

    class Model:
        async def invoke_proposal(self, role, instructions, payload, schema, *, max_tokens):
            captured.append(instructions)
            assert set(payload) == {"question", "draft", "gaps", "readable_devices"}
            assert role == "diagnosis.scoping" and max_tokens == 256
            return TaskInterpretationProposal(), 20

    roles = AgentRoleRegistry.from_package()
    proposal, tokens = await propose_task_interpretation(
        Model(), draft_interpretation("Path to EXAMPLE unavailable"), (), frozenset({"EXAMPLE"}),
        token_bound=256,
    )
    packaged = roles.blueprint("diagnosis.scoping").instructions
    assert isinstance(proposal, TaskInterpretationProposal) and tokens == 20
    assert "flag ambiguous restrictions" in captured[0]
    assert "record_topology" not in captured[0] and "correct_topology" not in captured[0]
    assert captured[0] != packaged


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
prompt_file = "prompt.md"

[[knowledge_routes]]
skill_id = "diagnostic.ospf"
next_agent = "diagnosis.ospf"
""",
        encoding="utf-8",
    )
    with pytest.raises(InvalidRoleConfiguration, match="unknown fields.*knowledge_routes"):
        AgentRoleRegistry.from_directory(definitions)


@pytest.mark.parametrize(
    ("key", "declaration"),
    [
        ("max_turns", "max_turns = 12"),
        ("max_seconds", "max_seconds = 240"),
        ("handoff_timeout_seconds", "handoff_timeout_seconds = 120"),
        ("initial_limits", "[initial_limits]\nllm_calls = 8"),
        ("delegated_limits", "[delegated_limits]\nllm_calls = 12"),
    ],
)
def test_obsolete_role_resource_fields_are_rejected(tmp_path, key, declaration):
    source = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    config = (source / "scoping.toml").read_text(encoding="utf-8")
    (tmp_path / "scoping.md").write_text("Scoping test", encoding="utf-8")
    (tmp_path / "scoping.toml").write_text(f"{config}\n{declaration}\n", encoding="utf-8")
    with pytest.raises(InvalidRoleConfiguration, match=rf"unknown fields.*{key}"):
        AgentRoleRegistry.from_directory(tmp_path)
