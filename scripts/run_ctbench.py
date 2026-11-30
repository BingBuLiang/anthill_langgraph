"""Run the current anthill diagnosis runtime against the CTBench Q1 replay API."""
import argparse
import asyncio
import json
from datetime import datetime
from os import environ
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values
from pydantic import BaseModel

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.ctbench import CTBenchCase, CTBenchClient
from anthill.ctbench.session import Q1_COMMANDS, Q1_DEVICES, CTBenchEnvironment
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.raw_outputs import RawOutputStore

REPLAY_GUIDANCE = (
    "\nCTBench Q1 returns static Huawei VRP captures over HTTP. "
    "READ_CLI is the only observation operation. The permitted command strings are "
    + ", ".join(Q1_COMMANDS)
    + ". The interface configuration command projects addressing and reviewed VRRP "
    "lines; it cannot prove absence of an omitted configuration feature. "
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
    "before attributing a fault when these captures are available. A projection that omits "
    "a feature cannot establish that it is absent; compare runtime values instead. "
    "Choose the fault reason from the category corresponding to the selected record shape "
    "and the observed fault, not an unrelated category. "
    "A skill catalog of declarative knowledge extracted from public papers is available through "
    "LOAD_SKILL: pass a short query to search it, or a skill_id to load an entry. Before CONCLUDE, "
    "if the symptom involves a protocol, interface address or configuration mechanism, perform at "
    "least one catalog search and record whether applicable knowledge exists. Loaded knowledge is "
    "guidance only: it never establishes a fact about this network. "
    "The replay establishes the recorded values and states. Keep actual causation pending if the replay has no observation of the operating mechanism. A captured CLI output is not a deterministic Finding or evidence of current live state."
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


async def run(args: argparse.Namespace, directory: Path) -> int:
    case = CTBenchCase.load(args.input)
    if case.question_number != 1:
        raise ValueError("This runner supports CTBench Q1")
    endpoint = urlsplit(args.server)
    if endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("CTBench Q1 replay must use a loopback endpoint")
    environment = CTBenchEnvironment(CTBenchClient(args.server, timeout=args.timeout))
    case_id = f"case:ctbench-q1:{uuid4().hex}"
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )

    if args.probe:
        device, command = args.probe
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

    config = {**dotenv_values(args.dotenv), **environ}
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is required for model diagnosis")

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        return CTBenchModel(
            trace, api_key=api_key, base_url=config.get("OPENAI_BASE_URL"), model=args.model,
        )

    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()), discovery_reads=0,
        host_policy=HostPolicy(
            readable_devices=Q1_DEVICES, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(item.upper() for item in case.excluded_fault_devices),
        ),
        domain_store=SQLiteDomainStore(directory / "state.sqlite3"),
        allow_model_raw_output=True, model_factory=backend, initial_scoping=InitialScopingLimits(),
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id=case.scenario_id, question=case.question,
        requested_read_devices=set(Q1_DEVICES),
    ))
    (directory / "result.json").write_text(
        result.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )
    print(f"case_id={case_id} status={result.status.value}")
    print(result.rendered_answer)
    return 0 if result.status.value != "FAILED" else 2


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input", nargs="?", type=Path,
        default=root / "CTBench_question/q1_full_question_information.json",
    )
    parser.add_argument("--server", default="http://127.0.0.1:8030")
    parser.add_argument("--dotenv", type=Path, default=root / ".env")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--probe", nargs=2, metavar=("DEVICE", "COMMAND"))
    parser.add_argument("--search", help="Search the archived stdout in probe mode")
    args = parser.parse_args()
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
    return asyncio.run(run(args, directory))


if __name__ == "__main__":
    raise SystemExit(main())
