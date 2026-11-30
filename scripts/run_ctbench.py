"""Run a CTBench question through diagnosis, advisory repair, or both."""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp
from typing import cast
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, JsonValue

from anthill.case.agent_trajectory import export_agent_trajectory
from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_graph_export import export_graphs
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.decision_admission import validate_conclusion_selection
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.session import Q1_COMMANDS, CTBenchEnvironment, capture_commands
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.entrypoints.bootstrap import build_repair_model, scoping_seconds_for_model
from anthill.entrypoints.pipeline import (
    configured_repair_task,
    deepseek_thinking_enabled,
    load_pipeline_config,
    pipeline_stages,
    trace_action_tags_enabled,
)
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore
from anthill.repair.workflow import run_repair

# Explicit proposal scope of this benchmark runner, independent of model-selected fault targets.
Q1_CHANGE_DEVICES = frozenset({"CORE_SW_01"})

Q1_REPLAY_GUIDANCE = (
    "\nCTBench Q1 returns static Huawei VRP captures over HTTP. "
    "READ_CLI is the only observation operation. The permitted command strings are "
    + ", ".join(Q1_COMMANDS)
    + ". The interface configuration command projects one interface block from the captured "
    "configuration. The full capture is not available as an agent command. "
    "Reuse current observations through EvidenceAccess rather than reissuing a static replay. "
    "For search use stdout, current observation_ids and a literal query. For read specify "
    "stdout and exactly one of line (1-based) or byte_range ([start, end)). "
    "For a long runtime capture, locate the named interface or instance with a literal search "
    "and inspect the matching record. For an ordinary comparison, use delivered receipt IDs. "
    "Use retain only when a persistent span is needed. "
    "Use observation_targets and readable_devices for read scope; fault_search_targets "
    "separately govern fault attribution. An excluded fault target may still be read for "
    "comparison when the Host grants observation access. "
    "Open verification is available through a delegated Goal without requested_operation "
    "when the question can be assessed from permitted replay material. "
    "For a reported two-peer disagreement, compare authorized runtime and interface "
    "configuration observations on both peers, including their interface addresses, "
    "before attributing a fault when these captures are available. For a dual-master VLANIF, "
    "explicitly read display ip interface brief on both authorized peers and compare the real "
    "interface addresses separately from the virtual address. A projection that omits "
    "a feature cannot establish that it is absent; compare runtime values instead. "
    "On CONCLUDE, fill each anchor with the observed fault_reason from the public question "
    "and the corresponding destination or fault_port. The runner renders benchmark answers. "
    "The replay establishes the recorded values and states. Keep actual causation pending if the "
    "replay has no observation of the operating mechanism. A captured CLI output is not a "
    "deterministic Finding or evidence of current live state."
)

REPLAY_GUIDANCE = (
    "These are static CTBench captures. Use READ_CLI with the listed read-only commands. "
    "Match the command family to the device: display for Huawei/H3C, show for Cisco, "
    "and ip for Linux. A capture missing for a device leaves a knowledge gap. "
    "Revisit archived stdout through EvidenceAccess. Keep causal claims within what the "
    "captured configuration and runtime output support. On CONCLUDE, fill each anchor "
    "with a fault_reason and the corresponding fault_port or destination required by the question."
)


class CTBenchModel(OpenAIStructuredModel):
    """Disclose the active replay backend to each production model role."""

    def __init__(
        self, trace: DiagnosisTrace, *, api_key: str, base_url: str | None,
        model: str | None, deepseek_thinking: bool, replay_guidance: str,
    ) -> None:
        super().__init__(
            trace, api_key=api_key, base_url=base_url, model=model,
            deepseek_thinking=deepseek_thinking,
        )
        self._replay_guidance = replay_guidance

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is None:
            return await super().propose(
                role, instructions + self._replay_guidance, payload, schema,
            )
        original = call.instructions

        def instructions_for_replay() -> str:
            return original() + self._replay_guidance

        call.instructions = instructions_for_replay
        try:
            return await super().propose(role, instructions, payload, schema)
        finally:
            call.instructions = original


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


def _ctbench_answer(result: DiagnosisResult, question: str) -> str:
    """Validate and render the public benchmark record fields deterministically."""
    validate_conclusion_selection(result.proposal)
    route_reasons = _reason_labels(question, "Route")
    port_reasons = _reason_labels(question, "Port")

    def fail(ref: str, detail: str) -> ContractViolation:
        return ContractViolation(
            f"CTBENCH_ANSWER_FIELDS: {ref}: {detail}. "
            "Supply the supported anchor fields or use ABSTAIN if they remain unknown."
        )

    def token(value: str) -> bool:
        return bool(value) and value.isascii() and ";" not in value and not any(
            char.isspace() or not char.isprintable() for char in value
        )

    lines = []
    for anchor in result.proposal.anchors:
        ref = anchor.hypothesis_ref
        reason = anchor.fault_reason
        if reason is None:
            raise fail(ref, "fault_reason is required")
        route_label = route_reasons.get(reason.casefold())
        port_label = port_reasons.get(reason.casefold())
        if not (route_label or port_label):
            raise fail(ref, "fault_reason must be a listed CTBench category")
        if route_label and port_label:
            if bool(anchor.destination) == bool(anchor.fault_port):
                raise fail(ref, "this category requires exactly one of destination and fault_port")
            if anchor.destination:
                port_label = None
            else:
                route_label = None

        if route_label is not None:
            if anchor.destination is None:
                raise fail(ref, "destination is required for a route fault")
            try:
                ip_address(anchor.destination)
            except ValueError as exc:
                raise fail(ref, "destination must be an IP address") from exc
            locator, label = anchor.destination, route_label
        else:
            if anchor.fault_port is None or port_label is None:
                raise fail(ref, "fault_port is required for a port fault")
            locator, label = anchor.fault_port, port_label
        if not token(anchor.device) or not token(locator):
            raise fail(ref, "device and locator must be single ASCII fields")
        lines.append(";".join((anchor.device, locator, label)))
    if not lines:
        raise fail("RCA", "at least one fault anchor is required")
    return "\n".join(lines)


def _replay_environment(args: argparse.Namespace, case: CTBenchCase) -> CTBenchEnvironment:
    endpoint = urlsplit(args.server)
    if endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("CTBench replay must use a loopback endpoint")
    client = CTBenchClient(args.server, timeout=args.timeout)
    if case.question_number == 1:
        return CTBenchEnvironment(client)
    capture_root = args.input.parent / str(case.question_number)
    return CTBenchEnvironment(client, case.question_number, capture_commands(capture_root))


async def _probe(
    args: argparse.Namespace, directory: Path, environment: CTBenchEnvironment, case_prefix: str,
) -> int:
    device, command = args.probe
    case_id = case_prefix + uuid4().hex
    archive = RawOutputStore(directory / "outputs", case_id)
    session = (await environment.connect()).with_raw_outputs(archive)
    result = await session.read(ReadRequest(
        request_id=f"probe:{uuid4().hex}", case_id=case_id, device=device.upper(),
        operation=READ_CLI, args={"command": command},
    ))
    print(result.model_dump_json(indent=2))
    if args.search and result.raw_output_refs:
        [ref] = result.raw_output_refs
        hits = archive.search(
            ref.digest, ref.captured_bytes, args.search.encode(), 0, ref.captured_bytes,
        )
        print(hits)
    return 0 if result.status.value == "SUCCEEDED" else 2


async def _diagnose(
    args: argparse.Namespace, case: CTBenchCase, store: SQLiteDomainStore,
    config: dict[str, str | None], environment: CTBenchEnvironment, case_prefix: str,
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")
    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    scoping_seconds = scoping_seconds_for_model(base_url, thinking)
    readable_devices = frozenset(environment.command_catalog)
    guidance = Q1_REPLAY_GUIDANCE if case.question_number == 1 else (
        "\n" + REPLAY_GUIDANCE + " Permitted replay commands: "
        + ", ".join(environment.command_examples) + "."
    )

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        return CTBenchModel(
            trace, api_key=api_key, base_url=base_url, model=args.model, deepseek_thinking=thinking,
            replay_guidance=guidance,
        )

    def validate_answer(result: DiagnosisResult) -> None:
        _ctbench_answer(result, case.question)

    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        discovery_reads=0,
        host_policy=HostPolicy(
            readable_devices=readable_devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend,
        initial_scoping=InitialScopingLimits(seconds=scoping_seconds),
        delegated_scoping_seconds=scoping_seconds,
        validate_conclusion=validate_answer,
        trace_action_tags=trace_action_tags_enabled(config),
    )
    return await app.start(StartDiagnosisCommand(
        case_id=case_prefix + uuid4().hex, scenario_id=case.scenario_id, question=case.question,
        requested_read_devices=set(readable_devices),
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
    repair_outcome: dict[str, JsonValue] | None = None, *, show_action_tags: bool = False,
) -> None:
    repair_events = (
        cast(list[dict[str, JsonValue]], repair_outcome["events"]) if repair_outcome else []
    )
    try:
        svg = export_agent_trajectory(
            directory, case_id, diagnosis_events, repair_events,
            repair_run_id=repair_outcome["run_id"] if repair_outcome else None,
            show_action_tags=show_action_tags,
        )
    except OSError as exc:
        print(f"ctbench: agent trajectory: {exc}", file=sys.stderr)
        return
    print(f"agent_trajectory={svg.resolve()}", file=sys.stderr, flush=True)


async def run(
    args: argparse.Namespace, case: CTBenchCase, directory: Path, config: dict[str, str | None],
    *, diagnose: bool, repair: bool,
) -> int:
    case_prefix = f"case:ctbench-q{case.question_number}:"
    environment = _replay_environment(args, case)
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if args.probe:
        return await _probe(args, directory, environment, case_prefix)

    case_id = None
    show_action_tags = trace_action_tags_enabled(config)
    diagnosis_events: tuple[dict[str, JsonValue], ...] = ()
    db_path = args.state_db or directory / "state.sqlite3"
    if diagnose:
        result = await _diagnose(
            args, case, SQLiteDomainStore(db_path), config, environment, case_prefix,
        )
        answer = (
            _ctbench_answer(result.diagnosis_result, case.question)
            if result.status is CaseStatus.COMPLETED and result.diagnosis_result is not None
            else None
        )
        result = result.model_copy(update={"rendered_answer": answer})
        (directory / "result.json").write_text(
            result.model_dump_json(indent=2) + "\n", encoding="utf-8",
        )
        print(f"case_id={result.case_id} status={result.status.value}", flush=True)
        if answer is not None:
            print(answer, flush=True)
        diagnosis_events = result.diagnosis_trace
        _export_diagnosis_graphs(db_path, result.case_id, directory)
        _export_trajectory(
            directory, result.case_id, diagnosis_events, show_action_tags=show_action_tags,
        )
        if not repair:
            return 2 if result.status is CaseStatus.FAILED else 0
        if result.status is not CaseStatus.COMPLETED or result.diagnosis_result is None:
            raise ValueError("CTBench repair requires a completed diagnosis RCA")
        case_id = result.case_id

    # Check the preexisting Case before migration, model setup or repair dispatch.
    change_devices = (
        frozenset(args.change_device) if args.change_device else Q1_CHANGE_DEVICES
    )
    task = configured_repair_task(
        db_path, case_id=case_id, question=case.question, change_devices=change_devices,
        case_prefix=case_prefix,
    )
    if not diagnose:
        with SQLiteDomainStore(db_path, read_only=True).transaction(write=False) as tx:
            archived = tx.get(task.case_id).diagnosis_result
            diagnosis_events = tx.diagnosis_events(task.case_id)
        assert archived is not None
        _ctbench_answer(archived, case.question)
        _export_diagnosis_graphs(db_path, task.case_id, directory)
        _export_trajectory(
            directory, task.case_id, diagnosis_events, show_action_tags=show_action_tags,
        )
    factory, allow_raw_output = build_repair_model(args.dotenv, args.model)
    outcome = await run_repair(
        SQLiteDomainStore(db_path), task, factory, allow_raw_output=allow_raw_output,
        connect_reader=None if args.historical_only else environment.connect,
        read_commands=environment.command_examples if not args.historical_only else (),
    )
    trace_path = directory / "repair-run.json"
    trace_json = json.dumps(outcome, ensure_ascii=False, indent=2)
    trace_path.write_text(trace_json + "\n", encoding="utf-8")
    _export_trajectory(
        directory, task.case_id, diagnosis_events, outcome, show_action_tags=show_action_tags,
    )
    print(f"repair_run_id={outcome['run_id']} state_db={db_path.resolve()}", flush=True)
    print(f"repair_trace={trace_path.resolve()}", flush=True)
    print(trace_json)
    return 0


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, help="Optional public question JSON path")
    parser.add_argument("--question", type=int, help="CTBench question number (default: 1)")
    parser.add_argument(
        "--change-device", action="append", help="Authorize advisory changes on this device",
    )
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--state-db", type=Path, help="Existing diagnosis DB in repair-only mode")
    parser.add_argument(
        "--historical-only", action="store_true", help="Use only archived evidence during repair",
    )
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"))
    parser.add_argument("--search", help="Search the archived stdout in probe mode")
    args = parser.parse_args(argv)
    try:
        config = load_pipeline_config(args.dotenv)
        diagnose, repair = (False, False) if args.probe else pipeline_stages(config)
        if args.state_db is not None and (args.probe or diagnose or not repair):
            raise ValueError("--state-db is only for repair-only mode")
        if not (args.probe or diagnose or repair):
            print("CTBench diagnosis and repair are both disabled.")
            return 0
        if repair and not diagnose and (args.state_db is None or not args.state_db.is_file()):
            raise ValueError(
                "Repair-only mode requires --state-db pointing to an existing SQLite DB"
            )
        if args.question is not None and args.question < 1:
            raise ValueError("--question must be positive")
        if args.input is None:
            number = args.question or 1
            args.input = root / "CTBench_question" / f"q{number}_full_question_information.json"
        case = CTBenchCase.load(args.input)
        if args.question is not None and args.question != case.question_number:
            raise ValueError("--question does not match the supplied question JSON")
        if repair and case.question_number != 1 and not args.change_device:
            raise ValueError("Repair requires --change-device for this question")
        return _run_in_directory(args, root, config, case=case, diagnose=diagnose, repair=repair)
    except (DomainError, OSError, ValueError, SQLiteError) as exc:
        print(f"ctbench: {exc}", file=sys.stderr)
        return 2


def _run_in_directory(
    args: argparse.Namespace, root: Path, config: dict[str, str | None],
    *, case: CTBenchCase, diagnose: bool, repair: bool,
) -> int:
    directory = args.run_dir
    if directory is None:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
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
    return asyncio.run(run(args, case, directory, config, diagnose=diagnose, repair=repair))


if __name__ == "__main__":
    raise SystemExit(main())
