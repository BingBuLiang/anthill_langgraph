"""Composition root for initialization, scripted verification and live diagnosis."""

from collections.abc import Callable, Sequence
from os import environ
from pathlib import Path

from dotenv import dotenv_values

from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.dynamic_scoping import DELEGATED_SCOPING_LIMITS, ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.contracts.goals import VerificationTurnProposal
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.entrypoints.pipeline import deepseek_thinking_enabled, trace_action_tags_enabled
from anthill.infrastructure.agent_backends.structured_openai import (
    OpenAIStructuredModel,
)
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabEnvironment
from anthill.repair.workflow import RepairAudit


def build_application(
    *,
    plans: Sequence[VerificationTurnProposal] = (),
    dotenv_path: str | Path = DEFAULT_DOTENV_PATH,
    state_db: str | Path | None = None,
    live_agents: bool = False,
    model: str | None = None,
    recovery_only: bool = False,
    scoping_only: bool = False,
    scoping_limits: ScopingLimits = ScopingLimits(),
    delegated_scoping_limits: ScopingLimits = DELEGATED_SCOPING_LIMITS,
    trace_action_tags: bool = False,
    llm_call_limit: int | None = None,
    first_action_batch: bool = True,
) -> VerificationCaseApplication:
    r"""装配可运行的 Case Application。

    Args:
        plans: 可选的开发用验证提案序列（来自 ``--plan`` 文件）；为空时只做 L1 初始化。
        dotenv_path: ``.env`` 路径；进程环境变量始终优先于文件值。
        state_db: 可选的 SQLite 文件路径，用于保存 Case 的领域状态。

    Returns:
        已装配的 `DiagnosisApplication`；此时尚未连接任何 Docker Engine。

    Raises:
        LabConfigurationError: ``.env`` 缺少必需键、模式不是 ``containerlab``，
            或 endpoint / 实验名非法。
    """
    environment = LabEnvironment.from_env(dotenv_path=dotenv_path)
    trace_config = {**dotenv_values(dotenv_path), **environ}
    config = trace_config if live_agents or recovery_only else {}
    if live_agents and not config.get("OPENAI_API_KEY"):
        raise ValueError("OPENAI_API_KEY is required for live diagnosis")
    if live_agents and state_db is None:
        raise ValueError("live diagnosis requires --state-db for the audit trace")

    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    context_limit = config.get("ANTHILL_MODEL_CONTEXT_TOKENS")
    debug_dir = None
    if live_agents and state_db is not None and config.get("ANTHILL_LOCAL_MODEL_DEBUG") == "1":
        db_path = Path(state_db)
        debug_dir = db_path.with_name(f"{db_path.name}.model_debug")

    def model_factory(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        return OpenAIStructuredModel(
            trace, api_key=config.get("OPENAI_API_KEY"), base_url=base_url,
            model=model, local_debug_dir=debug_dir, deepseek_thinking=thinking,
            context_limit_tokens=int(context_limit) if context_limit else None,
        )

    return VerificationCaseApplication(
        environment=environment,
        plans=plans,
        quotas=DEFAULT_QUOTAS if llm_call_limit is None else {
            **DEFAULT_QUOTAS, BudgetResource.LLM_CALL: llm_call_limit,
        },
        model_factory=model_factory if live_agents else None,
        allow_model_raw_output=config.get("ANTHILL_ALLOW_MODEL_RAW_OUTPUT", "1") == "1",
        domain_store=(
            SQLiteDomainStore(state_db, read_only=recovery_only) if state_db is not None else None
        ),
        scoping_only=scoping_only,
        scoping_limits=scoping_limits,
        delegated_scoping_limits=delegated_scoping_limits,
        trace_action_tags=trace_action_tags or trace_action_tags_enabled(trace_config),
        first_action_batch=first_action_batch,
    )


def build_repair_model(
    dotenv_path: Path, model: str | None,
) -> tuple[Callable[[RepairAudit, AgentRoleRegistry], OpenAIStructuredModel], bool]:
    config = {**dotenv_values(dotenv_path), **environ}
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model-backed repair")
    thinking = deepseek_thinking_enabled(config)

    def factory(audit: RepairAudit, roles: AgentRoleRegistry) -> OpenAIStructuredModel:
        return OpenAIStructuredModel(
            audit, api_key=api_key, base_url=config.get("OPENAI_BASE_URL"),
            model=model, roles=roles, deepseek_thinking=thinking,
        )

    return factory, config.get("ANTHILL_ALLOW_MODEL_RAW_OUTPUT", "1") == "1"
