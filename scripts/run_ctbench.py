"""Run CTBench Q1 diagnosis, advisory repair, or both."""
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
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel

from anthill.case.application import VerificationCaseApplication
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
from anthill.ctbench.session import Q1_COMMANDS, Q1_DEVICES, CTBenchEnvironment
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.entrypoints.bootstrap import build_repair_model
from anthill.entrypoints.pipeline import (
    configured_repair_task,
    load_pipeline_config,
    pipeline_stages,
)
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore
from anthill.repair.workflow import run_repair

Q1_CASE_PREFIX = "case:ctbench-q1:"
# Explicit proposal scope of this benchmark runner, independent of model-selected fault targets.
Q1_CHANGE_DEVICES = frozenset({"CORE_SW_01"})

REPLAY_GUIDANCE = (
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


class CTBenchModel(OpenAIStructuredModel):
    """Disclose the active replay backend to each production model role."""

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is None:
            return await super().propose(role, instructions + REPLAY_GUIDANCE, payload, schema)
        original = call.instructions

        def instructions_for_replay() -> str:
            return original() + REPLAY_GUIDANCE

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


def _replay_environment(args: argparse.Namespace) -> CTBenchEnvironment:
    endpoint = urlsplit(args.server)
    if endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("CTBench Q1 replay must use a loopback endpoint")
    return CTBenchEnvironment(CTBenchClient(args.server, timeout=args.timeout))


async def _probe(args: argparse.Namespace, directory: Path) -> int:
    device, command = args.probe
    case_id = Q1_CASE_PREFIX + uuid4().hex
    archive = RawOutputStore(directory / "outputs", case_id)
    session = (await _replay_environment(args).connect()).with_raw_outputs(archive)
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
    config: dict[str, str | None],
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        return CTBenchModel(
            trace, api_key=api_key, base_url=config.get("OPENAI_BASE_URL"), model=args.model,
        )

    def validate_answer(result: DiagnosisResult) -> None:
        _ctbench_answer(result, case.question)

    app = VerificationCaseApplication(
        environment=_replay_environment(args), capabilities=CapabilityRegistry(()),
        discovery_reads=0,
        host_policy=HostPolicy(
            readable_devices=Q1_DEVICES, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend, initial_scoping=InitialScopingLimits(),
        validate_conclusion=validate_answer,
    )
    return await app.start(StartDiagnosisCommand(
        case_id=Q1_CASE_PREFIX + uuid4().hex, scenario_id=case.scenario_id, question=case.question,
        requested_read_devices=set(Q1_DEVICES),
    ))


async def run(
    args: argparse.Namespace, directory: Path, config: dict[str, str | None],
    *, diagnose: bool, repair: bool,
) -> int:
    case = CTBenchCase.load(args.input)
    if case.question_number != 1:
        raise ValueError("This runner supports CTBench Q1")
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if args.probe:
        return await _probe(args, directory)

    case_id = None
    db_path = args.state_db or directory / "state.sqlite3"
    if diagnose:
        result = await _diagnose(args, case, SQLiteDomainStore(db_path), config)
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
        if not repair:
            return 2 if result.status is CaseStatus.FAILED else 0
        if result.status is not CaseStatus.COMPLETED or result.diagnosis_result is None:
            raise ValueError("CTBench repair requires a completed diagnosis RCA")
        case_id = result.case_id

    # Check the preexisting Case before migration, model setup or repair dispatch.
    task = configured_repair_task(
        db_path, case_id=case_id, question=case.question, change_devices=Q1_CHANGE_DEVICES,
        case_prefix=Q1_CASE_PREFIX,
    )
    if not diagnose:
        with SQLiteDomainStore(db_path, read_only=True).transaction(write=False) as tx:
            archived = tx.get(task.case_id).diagnosis_result
        assert archived is not None
        _ctbench_answer(archived, case.question)
    factory, allow_raw_output = build_repair_model(args.dotenv, args.model)
    outcome = await run_repair(
        SQLiteDomainStore(db_path), task, factory, allow_raw_output=allow_raw_output,
        connect_reader=None if args.historical_only else _replay_environment(args).connect,
        read_commands=Q1_COMMANDS if not args.historical_only else (),
    )
    trace_path = directory / "repair-run.json"
    trace_json = json.dumps(outcome, ensure_ascii=False, indent=2)
    trace_path.write_text(trace_json + "\n", encoding="utf-8")
    print(f"repair_run_id={outcome['run_id']} state_db={db_path.resolve()}", flush=True)
    print(f"repair_trace={trace_path.resolve()}", flush=True)
    print(trace_json)
    return 0


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input", nargs="?", type=Path,
        default=root / "CTBench_question/q1_full_question_information.json",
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
        return _run_in_directory(args, root, config, diagnose=diagnose, repair=repair)
    except (DomainError, OSError, ValueError, SQLiteError) as exc:
        print(f"ctbench: {exc}", file=sys.stderr)
        return 2


def _run_in_directory(
    args: argparse.Namespace, root: Path, config: dict[str, str | None],
    *, diagnose: bool, repair: bool,
) -> int:
    directory = args.run_dir
    if directory is None:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        directory = root / ".anthill/ctbench" / run_id
    try:
        directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    except FileExistsError:
        if args.run_dir is not None:
            raise
        directory = Path(mkdtemp(prefix=f"{directory.name}-", dir=directory.parent))
    print(f"ctbench_run_dir={directory.resolve()}", flush=True)
    return asyncio.run(run(args, directory, config, diagnose=diagnose, repair=repair))


if __name__ == "__main__":
    raise SystemExit(main())
