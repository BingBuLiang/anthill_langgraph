"""Composition root for initialization, scripted verification and live diagnosis."""

from os import environ
from pathlib import Path

from dotenv import dotenv_values

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.application import VerificationCaseApplication
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.host.scoping_budget import DELEGATED_SCOPING_LIMITS, INITIAL_SCOPING_LIMITS, ScopingLimits
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.entrypoints.pipeline import deepseek_thinking_enabled, trace_action_tags_enabled
from anthill.infrastructure.agent_backends.structured_openai import (
    OpenAIStructuredModel,
)
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabEnvironment


def build_application(
    *,
    dotenv_path: str | Path = DEFAULT_DOTENV_PATH,
    state_db: str | Path | None = None,
    live_agents: bool = False,
    model: str | None = None,
    recovery_only: bool = False,
    scoping_only: bool = False,
    scoping_limits: ScopingLimits = INITIAL_SCOPING_LIMITS,
    delegated_scoping_limits: ScopingLimits = DELEGATED_SCOPING_LIMITS,
    trace_action_tags: bool = False,
    llm_call_limit: int | None = None,
    first_action_batch: bool = True,
) -> VerificationCaseApplication:
    r"""装配可运行的 Case Application。

    Args:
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
    app_input_limit = config.get("ANTHILL_MAX_INPUT_BYTES")
    debug_dir = None
    if live_agents and state_db is not None and config.get("ANTHILL_LOCAL_MODEL_DEBUG") == "1":
        db_path = Path(state_db)
        debug_dir = db_path.with_name(f"{db_path.name}.model_debug")

    def model_factory(trace: DiagnosisTrace, roles: AgentRoleRegistry) -> OpenAIStructuredModel:
        return OpenAIStructuredModel(
            trace, api_key=config.get("OPENAI_API_KEY"), base_url=base_url,
            model=model, roles=roles, local_debug_dir=debug_dir, deepseek_thinking=thinking,
            context_limit_tokens=int(context_limit) if context_limit else None,
            max_input_bytes=int(app_input_limit) if app_input_limit is not None else None,
        )

    return VerificationCaseApplication(
        environment=environment,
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
