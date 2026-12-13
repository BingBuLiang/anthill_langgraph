"""Run a CTBench question through diagnosis."""
import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import mkdtemp
from urllib.parse import urlsplit
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic import BaseModel, JsonValue

from anthill.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_trajectory import export_agent_trajectory
from anthill.case.application import VerificationCaseApplication
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.infrastructure.diagnosis_graph_export import export_graphs
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.host.scoping_budget import INITIAL_SCOPING_LIMITS, RESEARCH_SCOPING_LIMITS, ScopingLimits
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.infrastructure.topology_export import export_topology
from anthill.contracts.case import OutputSpec
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import DomainError
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.sdk_audit import CTBenchSDKArchive, archive_sdk_http, guard_case_model_cost
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.structured import model_delivery, verification_model_call
from anthill.entrypoints.pipeline import (
    config_enabled,
    deepseek_thinking_enabled,
    load_pipeline_config,
    diagnosis_enabled,
    trace_action_tags_enabled,
)
from anthill.host.structured import CASE_MODEL_SECONDS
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
DEFAULT_CASE_CALL_LIMIT = 70
SCOPING_REQUEST_LIMIT = 8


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
    if args.probe or args.scoping_only:
        return
    args.case_call_limit = _positive_int(config, "CTBENCH_CASE_CALL_LIMIT", DEFAULT_CASE_CALL_LIMIT)
    args.case_timeout_seconds = _positive_int(config, "CTBENCH_CASE_TIMEOUT_SECONDS", CASE_MODEL_SECONDS)
    args.no_case_call_limit = args.no_case_call_limit or not config_enabled(
        config, "CTBENCH_CASE_CALL_LIMIT_ENABLED", True,
    )
    args.no_case_deadline = args.no_case_deadline or not config_enabled(
        config, "CTBENCH_CASE_DEADLINE_ENABLED", True,
    )


def _configure_scoping(args: argparse.Namespace, config: dict[str, str | None]) -> None:
    setting = config.get("scoping_research", "false")
    if setting is None or setting.strip().lower() not in {"true", "false"}:
        raise ValueError("scoping_research must be True or False.")
    args.scoping_research = setting.strip().lower() == "true"
    wide = config.get("scoping_wide_topology", "false")
    if wide is None or wide.strip().lower() not in {"true", "false"}:
        raise ValueError("scoping_wide_topology must be True or False.")
    args.scoping_wide_topology = wide.strip().lower() == "true"
    if (args.scoping_only or args.scoping_research or args.scoping_wide_topology) and args.probe:
        raise ValueError("Scoping-only or research cannot be combined with probe.")

    args.scoping_request_limit = (
        _positive_int(config, "scoping_research_max_requests", SCOPING_REQUEST_LIMIT)
        if args.scoping_research else SCOPING_REQUEST_LIMIT
    )


def _configure_verification(args: argparse.Namespace, config: dict[str, str | None]) -> None:
    default = "false" if args.scoping_only or args.probe else "true"
    setting = config.get("verification_research", default)
    if setting is None or setting.strip().lower() not in {"true", "false"}:
        raise ValueError("verification_research must be True or False.")
    args.verification_research = setting.strip().lower() == "true"
    if args.verification_research and (args.scoping_only or args.probe):
        raise ValueError("verification_research requires end-to-end CTBench diagnosis.")


def _initial_scoping_limits(args: argparse.Namespace) -> ScopingLimits:
    wide = getattr(args, "scoping_wide_topology", False)
    if not getattr(args, "scoping_research", False):
        return replace(INITIAL_SCOPING_LIMITS, wide_topology=True) if wide else INITIAL_SCOPING_LIMITS
    # End-to-end research relaxes only the Initial Scoping lease, not the Case
    # ledger; existing reserve rules leave GDA/HVA and settlement capacity.
    return replace(RESEARCH_SCOPING_LIMITS, max_calls=args.scoping_request_limit, wide_topology=wide)


def _scoping_sdk_guard(
    args: argparse.Namespace, config: dict[str, str | None], directory: Path, roles: AgentRoleRegistry,
):
    """Archive and bound provider sends after the production Host admits each request."""
    from openai import _base_client

    # OpenAI SDK versions use either HTTPX or HTTPX2 for the default transport.
    http = getattr(_base_client, "httpx2", httpx)
    base_url = config.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    endpoint = http.URL(base_url.rstrip("/") + "/chat/completions")
    if endpoint.scheme != "https" or not endpoint.host or endpoint.userinfo or endpoint.query:
        raise ValueError("Scoping-only requires an explicit HTTPS provider endpoint.")
    role = "diagnosis.scoping"
    request_limit = args.scoping_request_limit
    model = roles.blueprint(role, model=args.model).model
    archive = CTBenchSDKArchive(directory, config.get("OPENAI_API_KEY"))
    send = http.AsyncHTTPTransport.handle_async_request

    async def guarded_send(transport, request):
        delivery = model_delivery.get()
        if (
            request.method != "POST" or request.url != endpoint
            or delivery is None or delivery.role != role
            or archive.count >= request_limit
        ):
            with (directory / "scoping-blocked.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps({"role": delivery.role if delivery else None,
                                      "reserved_requests": archive.count, "request_limit": request_limit}) + "\n")
            raise http.ProtocolError("Request outside the authorized Scoping-only experiment")
        wire = json.loads(request.content)
        if wire.get("model") != model or not wire.get("tools"):
            raise http.ProtocolError("Unexpected model or empty Scoping tool menu")

        await archive.on_request(request)
        number = request.extensions["ctbench_sdk_audit_sequence"]
        if not (archive.directory / f"{number:04d}-request.json").is_file():
            raise http.ProtocolError("Scoping-only HTTP audit failed before dispatch")
        response = await send(transport, request)
        response.request = request
        await archive.on_response(response)
        return response

    return patch.object(http.AsyncHTTPTransport, "handle_async_request", guarded_send)


def _replay_guidance() -> str:
    """Describe replay constraints without exposing question-specific evidence paths."""
    return "\n" + REPLAY_GUIDANCE


class CTBenchModel(OpenAIStructuredModel):
    """Disclose the active replay backend to each production model role."""

    def __init__(
        self, trace: DiagnosisTrace, *, api_key: str, base_url: str | None,
        model: str | None, roles: AgentRoleRegistry, deepseek_thinking: bool, replay_guidance: str,
        context_limit_tokens: int | None = None, max_input_bytes: int | None = None, stage_transport=None,
        gda_instructions: str | None = None,
    ) -> None:
        super().__init__(
            trace, api_key=api_key, base_url=base_url, model=model, roles=roles,
            deepseek_thinking=deepseek_thinking, context_limit_tokens=context_limit_tokens,
            max_input_bytes=max_input_bytes,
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
    if case.question_number == 1:
        return CTBenchEnvironment(client)
    capture_root = args.input.parent / str(case.question_number)
    return CTBenchEnvironment.from_captures(client, case.question_number, capture_root)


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
    *, scoping_only: bool = False, scoping_research: bool = False, scoping_limits: ScopingLimits = INITIAL_SCOPING_LIMITS,
    quotas=DEFAULT_QUOTAS, wall_time_seconds: int = 600, stage_transport=None,
    case_deadline_enabled: bool = True, case_timeout_seconds: int | None = None,
    gda_instructions: str | None = None,
    verification_research: bool | None = None,
    roles: AgentRoleRegistry | None = None,
) -> CaseRunResult:
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")
    base_url = config.get("OPENAI_BASE_URL")
    thinking = deepseek_thinking_enabled(config)
    readable_devices = frozenset(environment.command_catalog)
    guidance = _replay_guidance()
    context_limit = config.get("ANTHILL_MODEL_CONTEXT_TOKENS")
    app_input_limit = config.get("ANTHILL_MAX_INPUT_BYTES")

    def backend(trace: DiagnosisTrace, roles: AgentRoleRegistry) -> OpenAIStructuredModel:
        if bind_trace := getattr(stage_transport, "bind_trace", None):
            bind_trace(trace)
        return CTBenchModel(
            trace, api_key=api_key, base_url=base_url, model=args.model, deepseek_thinking=thinking,
            replay_guidance=guidance, roles=roles,
            context_limit_tokens=int(context_limit) if context_limit else None,
            max_input_bytes=int(app_input_limit) if app_input_limit is not None else None,
            stage_transport=stage_transport,
            gda_instructions=gda_instructions,
        )

    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=readable_devices, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=store,
        allow_model_raw_output=True, model_factory=backend, roles=roles,
        scoping_only=scoping_only, scoping_research=scoping_research, scoping_limits=scoping_limits,
        quotas=quotas, wall_time_seconds=wall_time_seconds,
        case_deadline_enabled=case_deadline_enabled, case_timeout_seconds=case_timeout_seconds,
        verification_research=verification_research,
        trace_action_tags=trace_action_tags_enabled(config),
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

    show_action_tags = trace_action_tags_enabled(config)
    db_path = directory / "state.sqlite3"
    quotas = dict(DEFAULT_QUOTAS)
    if not getattr(args, "scoping_only", False):
        quotas[BudgetResource.LLM_CALL] = (
            None if getattr(args, "no_case_call_limit", False) else args.case_call_limit
        )
    result = await _diagnose(
        args, case, SQLiteDomainStore(db_path), config, environment, case_prefix,
        roles=roles, scoping_only=getattr(args, "scoping_only", False),
        # Only explicit --scoping-only may use the uncapped research Case.
        scoping_research=getattr(args, "scoping_research", False) and args.scoping_only,
        scoping_limits=_initial_scoping_limits(args),
        verification_research=getattr(args, "verification_research", None),
        quotas=quotas,
        case_deadline_enabled=not getattr(args, "no_case_deadline", False),
        case_timeout_seconds=getattr(args, "case_timeout_seconds", None),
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
    _export_trajectory(
        directory, result.case_id, diagnosis_events, show_action_tags=show_action_tags,
    )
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
    parser.add_argument("--scoping-only", action="store_true",
                        help="Save the production Scoping handoff and SDK audit, then stop")
    parser.add_argument("--no-case-call-limit", action="store_true",
                        help="Disable the end-to-end LLM call limit set by CTBENCH_CASE_CALL_LIMIT.")
    parser.add_argument("--no-case-deadline", action="store_true",
                        help="Disable the Case-wide deadline, not per-operation or role timeouts.")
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
        _configure_scoping(args, config)
        _configure_verification(args, config)
        if (args.no_case_call_limit or args.no_case_deadline) and (args.probe or args.scoping_only):
            raise ValueError("Open Case limits require end-to-end CTBench diagnosis.")
        if args.no_case_call_limit and not args.verification_research:
            raise ValueError("--no-case-call-limit requires verification_research=True.")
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
        roles = None
        if args.scoping_only:
            roles = AgentRoleRegistry.from_package()
            stack.enter_context(_scoping_sdk_guard(args, config, directory, roles))
        elif args.archive_sdk and not args.probe:
            stack.enter_context(archive_sdk_http(directory, config.get("OPENAI_API_KEY")))
        if getattr(args, "no_case_call_limit", False) or getattr(args, "no_case_deadline", False):
            stack.enter_context(guard_case_model_cost(directory, config))
        return asyncio.run(run(args, case, directory, config, roles=roles))

if __name__ == "__main__":
    raise SystemExit(main())
