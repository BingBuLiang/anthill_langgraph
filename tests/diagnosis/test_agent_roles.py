import re
from pathlib import Path

import pytest

from anthill.agents.models import InvalidRoleConfiguration
from anthill.agents.registry import AgentRoleRegistry
from anthill.case.result import FaultLocation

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
    if role_id == "diagnosis.scoping":
        assert instructions.count("增量记录拓扑") == 1
        assert "新观测推翻旧认识时及时修正" in instructions
    # A role may name its tools, but must not teach parameters or suggest hidden actions.
    mentioned = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", instructions))
    if role_id in {"diagnosis.general", "diagnosis.verifier"}:
        assert "observed_features" in mentioned
        mentioned.remove("observed_features")  # Node property, not a tool.
    assert mentioned <= tags
    for key in ("native_tool_call_id", "request_id", "target_ref"):
        assert key not in instructions
    if role_id == "diagnosis.general":
        assert "逐项分析" in instructions
        assert "每次" in instructions and "仅委托一个 Hypothesis 的明确版本" in instructions
        assert "`targets`" in instructions and "已知设备、接口或连接" in instructions
        assert "局部横向调查的实际范围" in instructions and "更新 Diagnostic Ledger" in instructions
        assert "update_ledger" in mentioned and "record_claims" not in instructions
        assert "不创建或修订 Claim" in instructions and "再次确认结案" in instructions
        assert "重新打开" in instructions and "不为结案" in instructions
    if role_id == "diagnosis.verifier":
        assert "受托假设直接涉及的候选故障设备" in instructions
        assert "`query_topology`" in instructions and "未识别某项功能不能证明该功能不存在" in instructions
        assert "分别说明独立验证和局部横向调查" in instructions
        assert "不生成或修改 Hypothesis" in instructions
        assert "报告获接受且没有待处理工作时再等待" in instructions
        assert "独立判断和理由" in instructions and "自己有证据支持的 Claim" in instructions
        assert "覆盖范围只针对受托机制" in instructions and "不维护诊断账本" in instructions
        assert "无需强行关联" in instructions and "只修订自己创建的当前版本" in instructions
        assert "INFORM" in instructions and "原委托保持开放" in instructions
    scoring = "For a task with explicit scoring categories,"
    for paragraph in instructions.split("\n\n"):
        if role_id != "diagnosis.general" or not paragraph.startswith(scoring):
            assert "fault_port" not in paragraph and "fault_reason" not in paragraph


def test_diagnosis_prompt_separates_grounded_locations_from_task_output() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    assert set(FaultLocation.model_fields) == {"device", "object", "fault_kind", "references"}
    assert "每个故障位置都要有证据支撑" in instructions
    assert "覆盖相关配置范围的充分观测或直接缺失依据" in instructions
    assert "读取失败、局部无匹配或观测范围不足不能证明配置缺失" in instructions
    assert "若任务限定分类，选择与已确认故障相匹配的类别" in instructions
    assert "当前假设版本的 HVA 独立验证支持" in instructions
    assert "或转向其他候选设备及故障机制" in instructions
    assert "局部前提得到支持，不代表完整因果机制已经成立" in instructions
    assert "同时存在或相互作用的故障机制" in instructions
    assert "不按设备、网络功能或配置项的数量拆分" in instructions
    assert "可独立检验的不同故障机制分别建立 Hypothesis" in instructions
    assert "跨设备配置不一致" in instructions and "一个整体 Hypothesis" in instructions
    assert "READ_DEVICE_CONFIG" not in instructions


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "不开展故障诊断，不生成 Claim 或 Hypothesis" in instructions
    assert "依据已送达的观测增量记录拓扑并保留来源" in instructions
    assert "结构路径不能证明实际转发" in instructions
    assert "HANDOFF 只提交选定的相关拓扑引用" in instructions
    assert "接口节点的 `device` 属性" in instructions
    assert "同时引用接口所属设备的节点 ID" in instructions
    assert "交接前复核" in instructions and "不因读取过配置就纳入交接" in instructions
    assert "交接后继续接受追加探索 REQUEST" in instructions
    assert "REPORT 返回拓扑引用" in instructions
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
    from anthill.agents.scoping.merge import TaskInterpretationProposal, propose_task_interpretation
    from anthill.entrypoints.interpretation import draft_interpretation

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
