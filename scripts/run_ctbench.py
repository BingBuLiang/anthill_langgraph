"""Run a CTBench question through diagnosis."""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from contextlib import ExitStack
from ipaddress import ip_address
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, JsonValue

from anthill.case.agent_trajectory import export_agent_trajectory
from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
from anthill.case.diagnosis_graph_export import export_graphs
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.decision_admission import validate_conclusion_selection
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.entrypoints.pipeline import (
    deepseek_thinking_enabled,
    load_pipeline_config,
    diagnosis_enabled,
    trace_action_tags_enabled,
)
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore

REPLAY_GUIDANCE = (
    "These are static CTBench captures. For device acquisition, use authorized READ_CLI requests "
    "from "
    "the public replay command catalog. A capture missing for a device leaves a knowledge gap. "
    "Revisit archived stdout with look. Keep causal claims within what the "
    "captured configuration and runtime output directly support."
)
CONCLUDE_GUIDANCE = (
    " For respond with complete, fill each anchor with the fields required by the public question."
)


def _replay_guidance() -> str:
    """Describe replay constraints without exposing question-specific evidence paths."""
    return "\n" + REPLAY_GUIDANCE


class CTBenchModel(OpenAIStructuredModel):
    """Disclose the active replay backend to each production model role."""

    def __init__(
        self, trace: DiagnosisTrace, *, api_key: str, base_url: str | None,
        model: str | None, deepseek_thinking: bool, replay_guidance: str,
        context_limit_tokens: int | None = None, stage_transport=None,
        gda_instructions: str | None = None,
    ) -> None:
        super().__init__(
            trace, api_key=api_key, base_url=base_url, model=model,
            deepseek_thinking=deepseek_thinking, context_limit_tokens=context_limit_tokens,
        )
        self._replay_guidance = replay_guidance
        self._stage_transport = stage_transport
        self._gda_instructions = gda_instructions

    def role_call_limit(self, role: str) -> int | None:
        return self._stage_transport.role_call_limit(role) if self._stage_transport else None

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        guidance = self._replay_guidance
        if role == "diagnosis.general":
            guidance += CONCLUDE_GUIDANCE
        return await super().propose(
            role, instructions + guidance, payload, schema,
        )

    async def propose_tools(
        self, role: str, instructions: str, messages: list[dict], tools: list[dict],
    ) -> dict:
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is None:
            guidance = self._replay_guidance
            if role == "diagnosis.general":
                guidance += CONCLUDE_GUIDANCE
                if self._gda_instructions is not None:
                    instructions = self._gda_instructions
            return await super().propose_tools(
                role, instructions + guidance, messages, tools,
            )
        original = call.instructions

        def instructions_for_replay() -> str:
            return original() + self._replay_guidance

        call.instructions = instructions_for_replay
        try:
            return await super().propose_tools(role, instructions, messages, tools)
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
    *, scoping_only: bool = False, scoping_limits: ScopingLimits = ScopingLimits(),
    quotas=DEFAULT_QUOTAS, wall_time_seconds: int = 600, stage_transport=None,
    gda_instructions: str | None = None,
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")
    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    readable_devices = frozenset(environment.command_catalog)
    guidance = _replay_guidance()
    context_limit = config.get("ANTHILL_MODEL_CONTEXT_TOKENS")

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        if bind_trace := getattr(stage_transport, "bind_trace", None):
            bind_trace(trace)
        return CTBenchModel(
            trace, api_key=api_key, base_url=base_url, model=args.model, deepseek_thinking=thinking,
            replay_guidance=guidance,
            context_limit_tokens=int(context_limit) if context_limit else None,
            stage_transport=stage_transport,
            gda_instructions=gda_instructions,
        )

    def validate_answer(result: DiagnosisResult) -> None:
        _ctbench_answer(result, case.question)

    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=readable_devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend,
        scoping_only=scoping_only, scoping_limits=scoping_limits,
        quotas=quotas, wall_time_seconds=wall_time_seconds,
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
    *, show_action_tags: bool = False,
) -> None:
    try:
        svg = export_agent_trajectory(
            directory, case_id, diagnosis_events,
            show_action_tags=show_action_tags,
        )
    except OSError as exc:
        print(f"ctbench: agent trajectory: {exc}", file=sys.stderr)
        return
    print(f"agent_trajectory={svg.resolve()}", file=sys.stderr, flush=True)


async def run(
    args: argparse.Namespace, case: CTBenchCase, directory: Path, config: dict[str, str | None],
    *, stage_transport=None,
) -> int:
    case_prefix = f"case:ctbench-q{case.question_number}:"
    environment = _replay_environment(args, case)
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if args.probe:
        return await _probe(args, directory, environment, case_prefix)

    show_action_tags = trace_action_tags_enabled(config)
    db_path = directory / "state.sqlite3"
    result = await _diagnose(
        args, case, SQLiteDomainStore(db_path), config, environment, case_prefix,
        **({"stage_transport": stage_transport} if stage_transport is not None else {}),
    )
    answer = (
        _ctbench_answer(result.diagnosis_result, case.question)
        if result.status is CaseStatus.COMPLETED and result.diagnosis_result is not None
        else None
    )
    result = result.model_copy(update={"rendered_answer": answer})
    (directory / f"{directory.name}.json").write_text(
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
    return 2 if result.status is CaseStatus.FAILED else 0


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, help="Optional public question JSON path")
    parser.add_argument("--question", type=int, help="CTBench question number (default: 1)")
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--archive-sdk", action="store_true",
                        help="Keep private, redacted SDK HTTP samples in the fresh run directory")
    parser.add_argument("--model")
    parser.add_argument("--p1-stage", choices=("hypothesize", "verify", "hva", "joint"))
    parser.add_argument("--p1-max-paid-requests", type=int, default=0)
    parser.add_argument("--p1-run03-sdk", type=Path)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"))
    parser.add_argument("--search", help="Search the archived stdout in probe mode")
    args = parser.parse_args(argv)
    try:
        if args.p1_max_paid_requests < 0 or args.p1_max_paid_requests and not args.p1_stage:
            raise ValueError("A nonnegative paid request limit is only available in a controlled P1 stage.")
        config = load_pipeline_config(args.dotenv)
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
    with ExitStack() as stack:
        stage = None
        if args.p1_stage:
            from ctbench_p1 import HISTORICAL_RUN, StageTransport, frozen_observations

            if args.probe or case.question_number != 1:
                raise ValueError("Controlled P1 stages require Q1 diagnosis mode.")
            stage = StageTransport(
                args.p1_stage, frozen_observations(args.p1_run03_sdk or root / HISTORICAL_RUN),
                args.p1_max_paid_requests, directory / "p1-paid.jsonl",
            )
            stack.enter_context(stage.sdk())
            if not args.p1_max_paid_requests:
                config = {**config, "OPENAI_API_KEY": "ctbench-p1-offline"}
        if (args.archive_sdk or args.p1_stage) and not args.probe:
            stack.enter_context(archive_sdk_http(directory, config.get("OPENAI_API_KEY")))
        result = asyncio.run(run(
            args, case, directory, config,
            **({"stage_transport": stage} if stage is not None else {}),
        ))
        if args.p1_stage:
            print(f"p1_stage={args.p1_stage} paid_requests={stage.paid_requests}", flush=True)
        return result

if __name__ == "__main__":
    raise SystemExit(main())
