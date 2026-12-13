"""Compose Case initialization, execution and recovery."""

from pathlib import Path

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.application import VerificationCaseApplication
from anthill.host.resources import BudgetResource
from anthill.entrypoints.pipeline import deepseek_thinking_enabled, load_pipeline_config, workbench_enabled
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabEnvironment


def build_application(
    *, dotenv_path: str | Path = DEFAULT_DOTENV_PATH, state_db: str | Path | None = None,
    live_agents: bool = False, model: str | None = None, llm_call_limit: int | None = None,
) -> VerificationCaseApplication:
    """Load actual Host configuration, without connecting until execution."""
    environment = LabEnvironment.from_env(dotenv_path=dotenv_path)
    config = load_pipeline_config(Path(dotenv_path))
    if live_agents:
        if not config.get("OPENAI_API_KEY"):
            raise ValueError("OPENAI_API_KEY is required for model-backed execution")
        if state_db is None:
            raise ValueError("model-backed execution requires --state-db")
        if not config.get("ANTHILL_MODEL_CONTEXT_TOKENS"):
            raise ValueError("set ANTHILL_MODEL_CONTEXT_TOKENS to the deployed provider bound")

    def model_factory(trace: DiagnosisTrace, roles: AgentRoleRegistry) -> OpenAIStructuredModel:
        context_limit = config.get("ANTHILL_MODEL_CONTEXT_TOKENS")
        input_limit = config.get("ANTHILL_MAX_INPUT_BYTES")
        debug_dir = None
        if config.get("ANTHILL_LOCAL_MODEL_DEBUG") == "1":
            path = Path(state_db)
            debug_dir = path.with_name(f"{path.name}.model_debug")
        return OpenAIStructuredModel(
            trace, api_key=config.get("OPENAI_API_KEY"), base_url=config.get("OPENAI_BASE_URL"),
            model=model, roles=roles, local_debug_dir=debug_dir,
            deepseek_thinking=deepseek_thinking_enabled(config),
            context_limit_tokens=int(context_limit) if context_limit else None,
            max_input_bytes=int(input_limit) if input_limit is not None else None,
        )

    return VerificationCaseApplication(
        environment=environment,
        quotas=DEFAULT_QUOTAS if llm_call_limit is None else {
            **DEFAULT_QUOTAS, BudgetResource.LLM_CALL: llm_call_limit,
        },
        model_factory=model_factory if live_agents else None,
        workbench_enabled=workbench_enabled(config),
        allow_model_raw_output=(
            live_agents and config.get("ANTHILL_ALLOW_MODEL_RAW_OUTPUT", "1") == "1"
        ),
        domain_store=SQLiteDomainStore(state_db) if state_db is not None else None,
    )
