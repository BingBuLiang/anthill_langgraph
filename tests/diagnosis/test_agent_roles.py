import re
from pathlib import Path

import pytest

from anthill.agents.models import InvalidRoleConfiguration
from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import BODY_GUIDANCE, GUIDANCE, SUMMARY_GUIDANCE, WorkspaceConfig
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
    source = (prompts / PROMPT_FILES[role_id]).read_text("utf-8")
    assert AgentRoleRegistry.from_directory(prompts).get(role_id).instructions == source
    assert definition.instructions == source + SUMMARY_GUIDANCE + BODY_GUIDANCE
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
    registry = AgentRoleRegistry.from_package()
    instructions = registry.blueprint(role_id).instructions
    for field in ("observation_summary", "observation_id", "visible_ranges", "delivered_ranges"):
        assert field in instructions
    for leaked_detail in HOST_LEAKS:
        assert leaked_detail not in instructions
    tools = {tag for role in registry.ids() for tag in registry.get(role).tool_tags}
    mentioned = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", instructions)) & tools
    assert mentioned <= set(registry.get(role_id).tool_tags)
    for key in ("native_tool_call_id", "target_ref"):
        assert key not in instructions
    if role_id == "diagnosis.scoping":
        assert "新观测推翻旧认识时及时修正" in instructions
    if role_id == "diagnosis.general":
        assert "update_ledger" in mentioned and "record_claims" not in instructions
        assert "update_claim" not in mentioned
        assert all(field in instructions for field in ("item_id", "context", "question", "observation_refs"))
        assert "每个 `device + feature` 仅出现一次" not in instructions
        assert "不能代 HVA 创建或修订 Claim" in instructions
    if role_id == "diagnosis.verifier":
        assert "update_claim" in mentioned and "update_ledger" not in instructions
        assert "不代替 GDA 修改假设、账本或结果" in instructions
    scoring = "For a task with explicit scoring categories,"
    for paragraph in instructions.split("\n\n"):
        if role_id != "diagnosis.general" or not paragraph.startswith(scoring):
            assert "fault_port" not in paragraph and "fault_reason" not in paragraph


def test_diagnosis_prompt_separates_grounded_locations_from_task_output() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.general").instructions

    assert set(FaultLocation.model_fields) == {"device", "object", "fault_kind", "references"}
    assert "每个报告的故障位置都要有直接支持它的证据" in instructions
    assert "覆盖全部相关配置范围的原文或能直接确认缺失的专项查询" in instructions
    assert "搜索一页未命中、命令失败、回显为空或未识别到功能，都不足以单独证明漏配" in instructions
    assert "报告的故障位置和因果过程不得超出证据及当前版本独立验证支持的范围" in instructions
    assert "READ_DEVICE_CONFIG" not in instructions


def test_scoping_preserves_minimal_subgraph_demo_and_incremental_decisions():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get("diagnosis.scoping").instructions
    demo, flow = system.split("### 1.4 ", 1)[1].split("### 2.1 ", 1)
    assert "仅示意，不作本案证据或固定顺序" in demo
    assert "同一台 C 的两个不同接口" in demo and "不沿 C–D 支路继续扩查" in demo
    assert "A–B–C–E–F" in demo and "不断言业务请求/响应实际经过这些节点" in demo
    assert "physical_scope" in demo and "无需等整条路径查明" in demo
    assert "已有信息足以交付时直接进入第 7 步" in flow
    assert re.findall(r"^(\d\. \[.+?\])", flow, re.MULTILINE) == [
        "1. [消息优先]",
        "2. [确定物理范围]",
        "3. [认知更新]",
        "4. [判断交付条件]",
        "5. [针对缺口补查]",
        "6. [记录与修正]",
        "7. [交接或回复]",
    ]
    assert "初始探索用 handoff" in flow and "用 report 回复原请求" in flow


def test_scoping_prompt_requires_direct_evidence_without_q1_specific_example() -> None:
    instructions = AgentRoleRegistry.from_package().blueprint("diagnosis.scoping").instructions

    assert "不开展故障诊断，不生成 Claim 或 Hypothesis" in instructions
    assert "增量记录有依据的拓扑，引用相应 Evidence 保留来源" in instructions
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


@pytest.mark.parametrize("role_id", PROMPT_FILES)
def test_workspace_keeps_demo_and_decisions_without_legacy_projection(role_id):
    config = WorkspaceConfig.load({
        "ANTHILL_WORKSPACE_ENABLED": "true",
        "ANTHILL_BASH_ENABLED": "true",
        "ANTHILL_LEGACY_SEARCH_TOOLS_ENABLED": "false",
    })
    packaged = AgentRoleRegistry.from_package().get(role_id).instructions
    system = AgentRoleRegistry.from_package(workspace=config).get(role_id).instructions
    prompts = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    source = (prompts / PROMPT_FILES[role_id]).read_text("utf-8")
    demo = source.split("### 1.4 ", 1)[1].split("## 2. ", 1)[0]
    assert "仅示意，不作本案证据或固定顺序" in demo
    flow = source.split("### 2.1 ", 1)[1].split("##", 1)[0]
    assert re.findall(r"^(\d+)\. \[", flow, re.MULTILINE) == list("1234567")
    assert system == source + GUIDANCE
    assert "observation_summary" in packaged
    for field in (
        "cognition.focus", "other_claims", "other_hypotheses", "continuations",
        "unavailable_dependencies_of", "repetition_feedback", "search_evidence",
        "projection-only", "observation_summary", "observation_bodies", "visible_ranges",
        "delivered_ranges", "last_assessment_and_gap", "search_observations", "recall_context",
    ):
        assert field not in system
    for field in ("observation_index.json", "/workspace/evidence/evidence.json", "read_evidence"):
        assert field in system
    assert system.count("## Diagnostic Workspace") == 1
    for field in ("observations[ID].path", "cat -n", "line_ranges", "snapshot_id", "list_commands"):
        assert field in system
    if role_id == "diagnosis.verifier":
        for field in ("graph.json", "history", "relations", "source", "target", "REQUEST"):
            assert field in system
        assert "直接用 Evidence 支撑/反驳 Claim 或假设前，你必须已收到对应的完整证据片段" in system


def test_gda_traces_dependencies_and_tests_independent_failures():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get("diagnosis.general").instructions
    for field in (
        "/workspace/cognition/graph.md", "graph.json", "hypotheses", "claims", "relations",
        "history", "pending", "reports", "applicable", "/workspace/ledger/ledger.json",
    ):
        assert field in system
    assert "逐层追溯 Claim" in system and "只算一份依据" in system
    assert "配置存在或部分条件匹配不足以证明功能正常" in system
    assert "其他故障修复后该偏差仍会独立妨碍业务" in system
    assert "分别证明必要性和缺失事实" in system
    assert "与在途假设冲突时保留反证" in system
    assert "从原阻断点继续推演" in system and "下一步的输入" in system
    assert "重新核对报告适用性" in system


def test_scoping_preserves_port_context_and_selects_only_needed_references():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get("diagnosis.scoping").instructions
    assert "本端接口标题、邻居条目边界" in system
    assert "不凭同名接口或邻接关系猜测" in system
    assert "未知连接留空" in system and "不同端口的并行链路分别保留" in system
    assert "若省略某设备或连接" in system and "不改变读取权限" in system
    assert "直接交接已有拓扑 ID 无需重复取证" in system
