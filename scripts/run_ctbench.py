"""Run a CTBench question through diagnosis."""
import argparse
import asyncio
import json
import re
import sys
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.application import VerificationCaseApplication
from anthill.case.commands import CaseRunResult, StartDiagnosisCommand
from anthill.case.records import CaseStatus, DiagnosisGoal, OutputSpec, TaskContract
from anthill.contracts.errors import DomainError
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.session import CTBenchEnvironment
from anthill.entrypoints.pipeline import (
    config_enabled,
    deepseek_thinking_enabled,
    diagnosis_enabled,
    load_pipeline_config,
)
from anthill.entrypoints.replay import export_replay
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.experiments.cost_guard import guard_case_model_cost
from anthill.experiments.model_audit import archive_sdk_http
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
from anthill.host.structured import CASE_MODEL_SECONDS
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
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
    args.case_call_limit = _positive_int(config, "CTBENCH_CASE_CALL_LIMIT", DEFAULT_CASE_CALL_LIMIT)
    args.case_timeout_seconds = _positive_int(config, "CTBENCH_CASE_TIMEOUT_SECONDS", CASE_MODEL_SECONDS)
    args.no_case_call_limit = args.no_case_call_limit or not config_enabled(
        config, "CTBENCH_CASE_CALL_LIMIT_ENABLED", True,
    )
    if not config_enabled(config, "CTBENCH_CASE_DEADLINE_ENABLED", True):
        raise ValueError("CTBENCH_CASE_DEADLINE_ENABLED must be true for model execution.")
    if args.no_case_call_limit and not config_enabled(config, "verification_research", False):
        raise ValueError("Open call counts require explicit verification_research=True.")


def _replay_guidance() -> str:
    """Describe static replay and the evidence boundary without using laboratory identifiers."""
    return "\n" + REPLAY_GUIDANCE


def _reason_labels(question: str, family: str) -> dict[str, str]:
    section = re.search(
        rf"^{family} fault output format:[^\n]*?Fault root causes include: (.*?)\. If multiple",
        question, flags=re.MULTILINE,
    )
    if section is None:
        raise ValueError(
            f"CTBench question is missing the public {family.lower()} fault categories"
        )
    labels = [item.strip(" ;") for item in re.split(r"\(\d+\)", section[1]) if item.strip(" ;")]
    return {label.casefold(): label for label in labels}


def _ctbench_output_spec(question: str) -> OutputSpec:
    return OutputSpec(
        format="LINE_RECORDS", delimiter=";", one_fault_per_line=True,
        fields=("fault-node", "destination-IP", "fault-reason"),
        alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
        fault_reasons_by_locator={
            "destination-IP": tuple(_reason_labels(question, "Route").values()),
            "fault-port": tuple(_reason_labels(question, "Port").values()),
        },
    )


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
    if args.search and result.usable_stdout:
        [ref] = result.raw_output_refs
        hits = archive.search(
            ref.digest, ref.captured_bytes, args.search.encode(), 0, ref.captured_bytes,
        )
        print(hits)
    return 0 if result.status.value == "SUCCEEDED" else 2


async def _diagnose(
    args: argparse.Namespace, case: CTBenchCase, store: SQLiteDomainStore,
    config: dict[str, str | None], environment: CTBenchEnvironment, case_prefix: str,
    *, quotas=DEFAULT_QUOTAS, case_timeout_seconds=None, roles=None,
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")
    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    readable_devices = frozenset(environment.command_catalog)
    registered = roles or AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry(
        replace(registered.get(name), instructions=registered.get(name).instructions + _replay_guidance())
        for name in registered.ids()
    )
    context_limit = _positive_int(config, "ANTHILL_MODEL_CONTEXT_TOKENS", 0)
    if context_limit < 1:
        raise ValueError("ANTHILL_MODEL_CONTEXT_TOKENS is required for model execution.")
    app_input_limit = config.get("ANTHILL_MAX_INPUT_BYTES")

    def backend(trace: DiagnosisTrace, roles: AgentRoleRegistry) -> OpenAIStructuredModel:
        return OpenAIStructuredModel(
            trace, api_key=api_key, base_url=base_url, model=args.model, deepseek_thinking=thinking,
            roles=roles, context_limit_tokens=context_limit,
            max_input_bytes=int(app_input_limit) if app_input_limit is not None else None,
        )

    app = VerificationCaseApplication(
        environment=environment,
        host_policy=HostPolicy(
            readable_devices=readable_devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend, roles=roles,
        quotas=quotas,
        case_timeout_seconds=case_timeout_seconds,
    )
    return await app.start(StartDiagnosisCommand(
        case_id=case_prefix + uuid4().hex, scenario_id=case.scenario_id, question=case.question,
        requested_read_devices=set(readable_devices),
        output_spec=_ctbench_output_spec(case.question),
    ))


def _export_diagnosis_graphs(db_path: Path, case_id: str, directory: Path) -> None:
    try:
        errors = export_graphs(db_path, case_id, directory)
    except OSError as exc:
        print(f"ctbench: diagnosis graphs: {exc}", file=sys.stderr)
        return
    for view, error in errors.items():
        print(f"ctbench: {view} graph: {error}", file=sys.stderr)


def _export_trajectory(
    directory: Path, case_id: str, diagnosis_events: tuple[dict[str, JsonValue], ...],
) -> None:
    try:
        svg = export_agent_trajectory(
            directory, case_id, diagnosis_events,
        )
    except OSError as exc:
        print(f"ctbench: agent trajectory: {exc}", file=sys.stderr)
        return
    print(f"agent_trajectory={svg.resolve()}", file=sys.stderr, flush=True)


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
    result = await _diagnose(
        args, case, SQLiteDomainStore(db_path), config, environment, case_prefix,
        roles=roles, quotas=quotas, case_timeout_seconds=args.case_timeout_seconds,
    )
    answer = result.rendered_answer if result.diagnostic_decision == "complete" else None
    (directory / f"{directory.name}.json").write_text(
        result.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )
    print(
        f"case_id={result.case_id} status={result.status.value} decision={result.diagnostic_decision or 'none'}",
        flush=True,
    )
    if answer is not None:
        print(answer, flush=True)
    diagnosis_events = result.diagnosis_trace
    _export_diagnosis_graphs(db_path, result.case_id, directory)
    _export_trajectory(directory, result.case_id, diagnosis_events)
    export_replay(config, db_path, result.case_id, directory, sdk_root=directory)
    if getattr(args, "topology_show", False):
        try:
            for artifact in export_topology(db_path, result.case_id, directory):
                print(f"topology_pool_{artifact.suffix[1:]}={artifact.resolve()}", file=sys.stderr)
        except (DomainError, OSError, SQLiteError, ValueError) as exc:
            print(f"ctbench: topology export: {exc}", file=sys.stderr)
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
    parser.add_argument("--topology-show", action=argparse.BooleanOptionalAction,
                        help="Export the committed Topology Pool as JSON and SVG in the run directory")
    parser.add_argument("--archive-sdk", action=argparse.BooleanOptionalAction,
                        help="Keep private, redacted SDK HTTP samples in the fresh run directory")
    parser.add_argument("--no-case-call-limit", action="store_true",
                        help="Disable the call-count cap only with the explicit cost guard.")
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
    with ExitStack() as stack:
        if args.archive_sdk and not args.probe:
            stack.enter_context(archive_sdk_http(directory, config.get("OPENAI_API_KEY")))
        if not args.probe and (args.no_case_call_limit or "CTBENCH_MAX_MODEL_COST_USD" in config):
            stack.enter_context(guard_case_model_cost(directory, config))
        return asyncio.run(run(args, case, directory, config, roles=None))

if __name__ == "__main__":
    raise SystemExit(main())
