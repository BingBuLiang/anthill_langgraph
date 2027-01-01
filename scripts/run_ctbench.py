"""Run a CTBench question through diagnosis."""
import argparse
import asyncio
import json
import re
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, DecimalException
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseStatus, DiagnosisGoal, TaskContract
from anthill.contracts.errors import DomainError
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.output import benchmark_output
from anthill.ctbench.session import CTBenchEnvironment
from anthill.entrypoints.application import VerificationCaseApplication, finalize_diagnosis
from anthill.entrypoints.input import StartDiagnosisCommand
from anthill.entrypoints.pipeline import (
    config_enabled,
    deepseek_thinking_enabled,
    diagnosis_enabled,
    load_pipeline_config,
)
from anthill.entrypoints.presentation import CaseRunResult
from anthill.entrypoints.replay import export_replay
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.experiments.model_audit import archive_sdk_http
from anthill.host.budget import CASE_MODEL_SECONDS, DEFAULT_QUOTAS, BudgetResource
from anthill.host.policy import HostPolicy, ReadPermissionPolicy
from anthill.infrastructure.agent_trajectory import export_agent_trajectory
from anthill.infrastructure.diagnosis_graph_export import export_graphs
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.infrastructure.topology_export import export_topology
from anthill.network.reads import READ_CLI, ReadRequest

REPLAY_GUIDANCE = (
    "These are static CTBench captures. Use read_cli with the authorized replay catalog. "
    "A missing capture leaves a gap. Limit conclusions to what the observations support."
)
DEFAULT_CASE_CALL_LIMIT = 70


def _positive_int(config: dict[str, str | None], key: str, default: int) -> int:
    if key not in config:
        return default
    value = (config[key] or "").strip()
    if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:
        raise ValueError(f"{key} must be a positive integer.")
    return int(value)


def _configure_case(args: argparse.Namespace, config: dict[str, str | None]) -> None:
    for name in ("archive_sdk", "topology_show"):
        if getattr(args, name) is None:
            setattr(args, name, config_enabled(config, f"CTBENCH_{name.upper()}", False))
    if args.probe:
        return
    args.model = getattr(args, "model", None) or (config.get("OPENAI_MODEL") or "").strip() or None
    if (config.get("CTBENCH_CASE_CALL_LIMIT") or "").strip() == "0":
        args.case_call_limit = 0
    else:
        args.case_call_limit = _positive_int(config, "CTBENCH_CASE_CALL_LIMIT", DEFAULT_CASE_CALL_LIMIT)
    args.max_concurrent_model_calls = _positive_int(config, "ANTHILL_MAX_CONCURRENT_MODEL_CALLS", 1)
    args.pos_wink = (config.get("ANTHILL_POS_WINK") or "off").strip()
    if args.pos_wink not in {"off", "shadow", "assist"}:
        raise ValueError("ANTHILL_POS_WINK must be off, shadow, or assist.")
    args.case_timeout_seconds = _positive_int(config, "CTBENCH_CASE_TIMEOUT_SECONDS", CASE_MODEL_SECONDS)
    key = "CTBENCH_CASE_FINALIZATION_RESERVE_SECONDS"
    value = (config.get(key, "0") or "").strip()
    if not re.fullmatch(r"[0-9]+", value) or int(value) >= args.case_timeout_seconds:
        raise ValueError(f"{key} must be a non-negative integer below CTBENCH_CASE_TIMEOUT_SECONDS.")
    args.finalization_reserve_seconds = int(value)
    args.no_case_call_limit = args.no_case_call_limit or not config_enabled(
        config, "CTBENCH_CASE_CALL_LIMIT_ENABLED", True,
    )
    args.no_case_call_limit = args.no_case_call_limit or args.case_call_limit == 0
    if not config_enabled(config, "CTBENCH_CASE_DEADLINE_ENABLED", True):
        raise ValueError("CTBENCH_CASE_DEADLINE_ENABLED must be true for model execution.")
    if args.no_case_call_limit and not config_enabled(config, "verification_research", False):
        raise ValueError("Open call counts require explicit verification_research=True.")


def _replay_guidance() -> str:
    """Describe static replay and the evidence boundary without using laboratory identifiers."""
    return "\n" + REPLAY_GUIDANCE


def _replay_environment(args: argparse.Namespace, case: CTBenchCase) -> CTBenchEnvironment:
    endpoint = urlsplit(args.server)
    if endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("CTBench replay must use a loopback endpoint")
    client = CTBenchClient(args.server, timeout=args.timeout)
    capture_root = args.input.parent / str(case.question_number)
    return CTBenchEnvironment.from_captures(client, case.question_number, capture_root)


async def _probe(
    args: argparse.Namespace, directory: Path, environment: CTBenchEnvironment, case_prefix: str,
) -> int:
    device, command = args.probe
    case_id = case_prefix + uuid4().hex
    archive = RawOutputStore(directory / "outputs", case_id)
    session = (await environment.connect()).with_raw_outputs(archive)
    task = TaskContract(
        question="Offline CLI probe", goal=DiagnosisGoal.single_symptom("Inspect replay capture"),
        readable_devices=frozenset(session.command_catalog), allowed_operations={READ_CLI},
    )
    gateway = session.gateway(
        case_id=case_id, observations=InMemoryObservationStore(),
        authorize=partial(ReadPermissionPolicy.for_task(task).check, task), initiator="probe",
    )
    result = await gateway.read(ReadRequest(
        request_id=f"probe:{uuid4().hex}", case_id=case_id, device=device.upper(),
        command=command,
    ))
    print(result.model_dump_json(indent=2))
    ref = next((item for item in result.outputs if item.stream == "stdout" and item.captured_bytes), None)
    if args.search and result.status.value == "SUCCEEDED" and ref is not None:
        hits = archive.search(
            ref.digest, ref.captured_bytes, args.search.encode(), 0, ref.captured_bytes,
        )
        print(hits)
    return 0 if result.status.value == "SUCCEEDED" else 2


def _local_counter(directory, *, thinking):
    """Use only an operator-supplied local chat template for the selected deployment."""
    if not Path(directory).is_dir():
        raise ValueError("ANTHILL_TOKENIZER_DIR must be a local tokenizer directory")
    try:
        from transformers import AutoTokenizer
    except ImportError as exc:
        raise ValueError("ANTHILL_TOKENIZER_DIR requires transformers") from exc
    tokenizer = AutoTokenizer.from_pretrained(
        str(directory), local_files_only=True, trust_remote_code=False,
    )

    def count(messages, tools):
        options = {"tokenize": True, "add_generation_prompt": True, "return_dict": False,
                   "enable_thinking": thinking}
        ids = tokenizer.apply_chat_template(messages, tools=tools, **options)
        if tools and ids == tokenizer.apply_chat_template(messages, **options):
            raise ValueError("Configured chat template ignores tool definitions")
        return len(ids)

    count.method = "local_chat_template"
    return count


def _gpt_counter(model: str):
    """Estimate chat input including tool schemas, keeping the routed model ID on the wire."""
    import tiktoken

    name = model.removeprefix("openai/").split(":", 1)[0]
    try:
        try:
            encoding = tiktoken.encoding_for_model(name)
        except KeyError as exc:
            if name != "gpt-6.3-astra":
                raise ValueError(
                    f"No tiktoken encoding for {model}. Set ANTHILL_TOKENIZER_DIR."
                ) from exc
            # Approximate only while tiktoken lacks a native Astra mapping.
            encoding = tiktoken.get_encoding("o200k_base")
    except OSError as exc:
        raise ValueError(f"Cannot load {name} vocabulary. Check network/cache.") from exc

    def count(messages, tools):
        payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
        return len(encoding.encode_ordinary(payload))

    count.method = "tiktoken_estimate"
    return count


async def _diagnose(
    args: argparse.Namespace, case: CTBenchCase, store: SQLiteDomainStore,
    config: dict[str, str | None], environment: CTBenchEnvironment, case_prefix: str,
    *, quotas=DEFAULT_QUOTAS, case_timeout_seconds=None, roles=None, provider_input_token_count=None,
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    native = getattr(args, "runtime", "anthill") in ("dsh-mock", "dsh")
    if not native and not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")
    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    readable_devices = frozenset(environment.command_catalog)
    from anthill.agents.workspace import WorkspaceConfig
    workspace = WorkspaceConfig.load(config)
    if native:
        if args.runtime == "dsh-mock" and case.question_number != 81:
            raise ValueError("The offline model fixture covers Q81 only")
        workspace = WorkspaceConfig(workspace_enabled=True, bash_enabled=True,
            observation_body_projection=False, observation_summary_projection=False)
    registered = roles or AgentRoleRegistry.from_package(workspace=workspace)

    def configure(role):
        instructions = role.instructions
        if native:
            # The SDK owns history. Its menu has no legacy projection checkpoint.
            instructions = "\n".join(
                line for line in instructions.split("\n") if not line.startswith("**观测索引**")
            ).replace("，用 `recall_context` 恢复历史上下文", "").replace(
                "（内容不全时用 `recall_context` 恢复）", "（缺少必要信息时向委托方确认）"
            )
            instructions = re.sub(
                r"`observation_bodies` 展示原始观测片段，.*?用 `read_evidence` 补读。",
                "在工作区按原始文件和行号定位观测。若缺少原文，用 `read_evidence` 补读。",
                instructions,
            )
            instructions += (
                "\nIndependent calls may share a turn. Put any control transfer last. "
                "Check Bash exit codes and output. A grep miss alone does not prove absence. "
                "Only yield via an accepted handoff, request, report or finish_diagnosis. "
                "Exact original lines shown by cat or cat -n can satisfy evidence checks. "
                "Use read_evidence only for missing spans or to recheck. "
                "Use the original relative path without ./ for record_evidence."
            )
        return replace(role, instructions=instructions + _replay_guidance())

    roles = AgentRoleRegistry(configure(registered.get(name)) for name in registered.ids())
    context_limit = 1000000 if native else _positive_int(config, "ANTHILL_MODEL_CONTEXT_TOKENS", 0)
    if context_limit < 1:
        raise ValueError("ANTHILL_MODEL_CONTEXT_TOKENS is required for model execution.")
    max_output_tokens = _positive_int(config, "ANTHILL_MAX_OUTPUT_TOKENS", 0) or None
    app_input_limit = config.get("ANTHILL_MAX_INPUT_BYTES")
    if not native and provider_input_token_count is None and (directory := config.get("ANTHILL_TOKENIZER_DIR")):
        if not args.model:
            raise ValueError("Set --model or OPENAI_MODEL to match ANTHILL_TOKENIZER_DIR")
        provider_input_token_count = _local_counter(directory, thinking=thinking)
    if not native and provider_input_token_count is None and (args.model or "").startswith(
        ("gpt-", "openai/gpt-")
    ):
        provider_input_token_count = _gpt_counter(args.model)

    def backend(trace: DiagnosisTrace, roles: AgentRoleRegistry):
        if native:
            from anthill.infrastructure.agent_backends.harness import HarnessBackend
            if args.runtime == "dsh":
                if not api_key or (base_url or "").rstrip("/") != "https://api.deepseek.com":
                    raise ValueError("Live DSH requires DeepSeek credentials")
                from anthill.infrastructure.agent_backends.deepseek_live import LiveHarness
                return LiveHarness(config.get("DSH_BIN") or "", api_key, args.run_dir)
            from anthill.ctbench.mock_q81 import Q81Model
            return HarnessBackend(config.get("DSH_BIN") or "", Q81Model(),
                                  args.run_dir / "dsh.jsonl" if args.archive_sdk else None)
        from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
        return OpenAIStructuredModel(
            trace, api_key=api_key, base_url=base_url, model=args.model, deepseek_thinking=thinking,
            roles=roles, context_limit_tokens=context_limit, max_output_tokens=max_output_tokens,
            reasoning_effort=config.get("ANTHILL_REASONING_EFFORT", "").strip() or None,
            provider_context_tokens=_positive_int(config, "ANTHILL_PROVIDER_CONTEXT_TOKENS", 0) or None,
            provider_input_token_count=provider_input_token_count,
            max_input_bytes=int(app_input_limit) if app_input_limit is not None else None,
        )

    app = VerificationCaseApplication(
        environment=environment,
        host_policy=HostPolicy(
            readable_devices=readable_devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend, roles=roles, workspace=workspace,
        quotas=quotas,
        case_timeout_seconds=case_timeout_seconds,
        finalization_reserve_seconds=getattr(args, "finalization_reserve_seconds", 0),
        max_concurrent_model_calls=args.max_concurrent_model_calls,
        pos_wink=getattr(args, "pos_wink", "off"),
        topology_mode=getattr(args, "topology_mode", "adaptive"),
    )
    return await app.start(StartDiagnosisCommand(
        case_id=case_prefix + uuid4().hex, question=case.question,
        requested_read_devices=set(readable_devices),
        output_spec=benchmark_output(case.question),
    ))


def _export_cost(directory: Path, config, events) -> None:
    """Estimate uncached spend from completed calls without touching the SDK."""
    rates = (config.get("CTBENCH_INPUT_USD_PER_MTOK"), config.get("CTBENCH_OUTPUT_USD_PER_MTOK"))
    if not any(rates):
        return
    try:
        incoming, outgoing = (Decimal(rate or "") for rate in rates)
        if any(not rate.is_finite() or rate < 0 for rate in (incoming, outgoing)):
            raise ValueError("invalid token price")
        spent = Decimal(0)
        with (directory / "case-cost.jsonl").open("x", encoding="utf-8") as log:
            print(json.dumps({"event": "configured", "input_rate": str(incoming),
                              "output_rate": str(outgoing)}), file=log)
            for event in events:
                if event["kind"] != "provider_response":
                    continue
                usage = event["payload"]
                prompt, total = usage.get("prompt_tokens"), usage.get("usage_tokens")
                if type(prompt) is not int or type(total) is not int or not 0 <= prompt <= total:
                    print(json.dumps({"event": "unknown", "turn": usage.get("turn")}), file=log)
                    continue
                completion = total - prompt
                spent += (prompt * incoming + completion * outgoing) / 1_000_000
                print(json.dumps({
                    "event": "settled", "turn": usage.get("turn"), "attempt": usage.get("attempt"),
                    "prompt_tokens": prompt, "completion_tokens": completion,
                    "spent_uncached_usd": str(spent),
                }), file=log)
    except (DecimalException, ValueError, OSError) as exc:
        print(f"ctbench: cost export: {exc}", file=sys.stderr)


def _export_diagnosis_graphs(db_path: Path, case_id: str, directory: Path) -> None:
    try:
        errors = export_graphs(db_path, case_id, directory)
    except (DomainError, OSError) as exc:
        print(f"ctbench: diagnosis graphs: {exc}", file=sys.stderr)
        return
    for view, error in errors.items():
        print(f"ctbench: {view} graph: {error}", file=sys.stderr)


def _export_trajectory(
    db_path: Path, directory: Path, case_id: str, diagnosis_events: tuple[dict[str, JsonValue], ...],
) -> None:
    try:
        path = export_agent_trajectory(
            directory, case_id, diagnosis_events, db_path=db_path,
        )
    except (DomainError, OSError) as exc:
        print(f"ctbench: agent trajectory: {exc}", file=sys.stderr)
        return
    print(f"agent_trajectory={path.resolve()}", file=sys.stderr, flush=True)


def recover_interrupted_run(directory: Path, reason: str) -> CaseRunResult:
    """Called by the surviving batch runner after the per-question process has exited."""
    store = SQLiteDomainStore(directory / "state.sqlite3")
    with store.transaction(write=False) as tx:
        case_id, = tx.case_ids()
    from anthill.host.loop import recover_terminal
    recover_terminal(store, case_id, external_reason=reason)
    result = finalize_diagnosis(store, case_id, allow_model_raw_output=True)
    _write_result(directory, result)
    return result


def _write_result(directory, result):
    (directory / f"{directory.name}.json").write_text(
        result.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )


def _print_result(result: CaseRunResult, case: CTBenchCase) -> None:
    print(
        f"case_id={result.case_id} status={result.status.value} decision={result.diagnostic_decision or 'none'}",
        flush=True,
    )
    if result.rendered_answer and result.diagnostic_decision in {"complete", "partial"}:
        print(result.rendered_answer, flush=True)


async def run(
    args: argparse.Namespace, case: CTBenchCase, directory: Path, config: dict[str, str | None],
    *, roles: AgentRoleRegistry | None,
) -> int:
    case_prefix = f"case:ctbench-q{case.question_number}:"
    environment = _replay_environment(args, case)
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if args.probe:
        return await _probe(args, directory, environment, case_prefix)

    db_path = directory / "state.sqlite3"
    quotas = dict(DEFAULT_QUOTAS)
    quotas[BudgetResource.LLM_CALL] = None if args.no_case_call_limit else args.case_call_limit
    store = SQLiteDomainStore(db_path)
    try:
        result = await _diagnose(
            args, case, store, config, environment, case_prefix,
            roles=roles, quotas=quotas, case_timeout_seconds=args.case_timeout_seconds,
        )
    except asyncio.CancelledError:
        # The scheduler commits a stop before propagating cancellation. Never stop a live prefix here.
        with store.transaction(write=False) as tx:
            ids = tx.case_ids()
            terminal = len(ids) == 1 and tx.get(ids[0]).status in {
                CaseStatus.COMPLETED, CaseStatus.ABSTAINED, CaseStatus.STOPPED,
            }
        if terminal:
            result = finalize_diagnosis(store, ids[0], allow_model_raw_output=True)
            _write_result(directory, result)
            _print_result(result, case)
        raise
    _write_result(directory, result)
    _print_result(result, case)
    diagnosis_events = result.diagnosis_trace
    _export_cost(directory, config, diagnosis_events)
    _export_diagnosis_graphs(db_path, result.case_id, directory)
    _export_trajectory(db_path, directory, result.case_id, diagnosis_events)
    export_replay(config, db_path, result.case_id, directory, sdk_root=directory)
    if getattr(args, "topology_show", False):
        try:
            artifact = export_topology(db_path, result.case_id, directory)
            print(f"topology_pool_json={artifact.resolve()}", file=sys.stderr)
        except (DomainError, OSError, SQLiteError, ValueError) as exc:
            print(f"ctbench: topology export: {exc}", file=sys.stderr)
            return 2
    if getattr(args, "runtime", "anthill") in ("dsh-mock", "dsh") and result.status != CaseStatus.COMPLETED:
        return 2
    return 2 if result.status is CaseStatus.FAILED or result.presentation_error else 0


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, help="Optional public question JSON path")
    parser.add_argument("--question", type=int, help="CTBench question number (default: 1)")
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--topology-mode", choices=("disabled", "passive", "adaptive"),
                        default="adaptive", help="Static logical topology collection mode")
    parser.add_argument("--topology-show", action=argparse.BooleanOptionalAction,
                        help="Export the committed Topology Pool as JSON in the run directory")
    parser.add_argument("--archive-sdk", action=argparse.BooleanOptionalAction,
                        help="Keep private, redacted SDK HTTP samples in the fresh run directory")
    parser.add_argument("--no-case-call-limit", action="store_true",
                        help="Disable the call-count cap with verification_research=True.")
    parser.add_argument("--runtime", choices=("anthill", "dsh-mock", "dsh"), default="anthill")
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"))
    parser.add_argument("--search", help="Search the archived stdout in probe mode")
    args = parser.parse_args(argv)
    try:
        config = load_pipeline_config(args.dotenv)
        _configure_case(args, config)
        if args.probe and args.topology_show:
            parser.error("--topology-show requires a diagnosis run, not --probe")
        if args.no_case_call_limit and args.probe:
            raise ValueError("Open call counts require end-to-end CTBench diagnosis.")
        if not args.probe and not diagnosis_enabled(config):
            print("CTBench diagnosis is disabled.")
            return 0
        if args.question is not None and args.question < 1:
            raise ValueError("--question must be positive")
        if args.input is None:
            number = args.question or 1
            args.input = root / "CTBench_question" / f"q{number}_full_question_information.json"
        case = CTBenchCase.load(args.input)
        if args.question is not None and args.question != case.question_number:
            raise ValueError("--question does not match the supplied question JSON")
        return _run_in_directory(args, root, config, case=case)
    except (DomainError, OSError, ValueError, SQLiteError) as exc:
        print(f"ctbench: {exc}", file=sys.stderr)
        return 2


def _run_in_directory(
    args: argparse.Namespace, root: Path, config: dict[str, str | None],
    *, case: CTBenchCase,
) -> int:
    directory = args.run_dir
    if args.runtime == "dsh" and not directory:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        directory = root / ".workspace" / f"{stamp}-Q{case.question_number}"
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    if directory is None:
        directory = root / ".anthill/ctbench" / f"{run_id}-Q{case.question_number}"
    try:
        directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    except FileExistsError:
        if args.run_dir is not None:
            raise
        directory = Path(mkdtemp(
            prefix=f"{run_id}-", suffix=f"-Q{case.question_number}", dir=directory.parent,
        ))
    print(f"ctbench_run_dir={directory.resolve()}", flush=True)
    args.run_dir = directory
    archive = (archive_sdk_http(directory, config.get("OPENAI_API_KEY"))
               if args.archive_sdk and not args.probe and args.runtime == "anthill" else nullcontext())
    with archive:
        return asyncio.run(run(args, case, directory, config, roles=None))

if __name__ == "__main__":
    raise SystemExit(main())
