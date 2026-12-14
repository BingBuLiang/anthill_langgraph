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
    scoring = "For a task with explicit scoring categories,"
    for paragraph in instructions.split("\n\n"):
        if role_id != "diagnosis.general" or not paragraph.startswith(scoring):
            assert "fault_port" not in paragraph and "fault_reason" not in paragraph


def test_diagnosis_prompt_separates_grounded_locations_from_task_output() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    location_guidance = next(p for p in instructions.split("\n\n") if p.startswith("As Case owner"))
    assert set(FaultLocation.model_fields) == {"device", "object", "fault_kind", "references"}
    for field in ("device", "object", "references"):
        assert f"`{field}`" in location_guidance
    for fault_kind in ("MISSING", "INCORRECT", "EXTRANEOUS", "OPERATIONAL"):
        assert f"`{fault_kind}`" in location_guidance
    assert "delivered Evidence, exact raw Spans, or exact-version grounded Claims" in location_guidance
    assert "Reuse lawful Claim citations" in location_guidance
    assert "without trying to read evidence outside your permissions" in location_guidance
    assert "one proven complete configuration capture" in location_guidance
    assert "fault_port" not in location_guidance and "fault_reason" not in location_guidance

    output_guidance = next(
        p for p in instructions.split("\n\n") if p.startswith("For a task with explicit scoring categories")
    )
    for field in ("output_selections", "location_index", "fault_reason", "destination", "fault_port"):
        assert f"`{field}`" in output_guidance
    assert "In `targets` list each exact delivered version once" in instructions
    assert "Claim for a local proposition or a Hypothesis for a mechanism" in instructions
    assert "`references` for background only" in instructions
    assert "does not establish a complete mechanism" in instructions
    assert "READ_DEVICE_CONFIG" not in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "`assert_structure`" in instructions and "delivered facts or spans" in instructions
    assert "physical adjacency, and actual forwarding each require supporting material" in instructions
    assert "Leave incident-level causation to diagnosis." in instructions
    assert "within authorized devices, operations, and selectors" in instructions
    assert "Do not wait to resolve every unknown." in instructions
    assert "You can accept later REQUESTs for supplementary investigation." in instructions
    assert "`report(request_id, content, references)`" in instructions
    assert "`native_tool_call_id`" in instructions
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
    assert "unresolved_constraint_quotes" in captured[0]
    assert "assert_structure" not in captured[0]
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
