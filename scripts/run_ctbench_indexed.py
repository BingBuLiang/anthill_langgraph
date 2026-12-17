"""Run a public CTBench case over local static captures through the production Host."""

import argparse
import asyncio
import json
import re
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import CaseRunResult, StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.case import OutputSpec
from anthill.ctbench.case import CTBenchCase
from anthill.ctbench.indexed_replay import load_indexed_case, require_checked_transport
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.agents.structured import StructuredModel, verification_model_call
from anthill.entrypoints.pipeline import load_pipeline_config
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.knowledge.paper_kb.delivery import PaperPlan, load_paper_plan
from anthill.knowledge.skills import builtin_diagnostic_skills
from anthill.network.capabilities import CapabilityRegistry


DEFAULT_REPLAY_GUIDANCE = (
    "\nThese are fixed, read-only CTBench captures. Use exact authorized READ_CLI commands "
    "from the public replay command catalog. Raw stdout is not available to the model: "
    "do not use look to search or restore raw output. Use look only for permitted structured "
    "material. An archive locator or topology ID is not a delivered fact. If a read leaves "
    "only a locator or a repeated query adds no evidence, identify the unresolved observation "
    "and choose a different authorized capture that can expose it. Prefer an observation that "
    "can distinguish competing explanations. Keep causal claims within the delivered facts."
)
CONCLUDE_GUIDANCE = (
    " For respond with complete, fill each anchor with the fields required by the public question."
)


class StaticReplayModel(OpenAIStructuredModel):
    """Describe the replay interface without using the case, corpus, or answer."""

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        return await super().propose(
            role, self._with_replay_context(role, instructions), payload, schema,
        )

    async def propose_tools(
        self, role: str, instructions: str, messages: list[dict], tools: list[dict],
    ) -> dict:
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is None:
            return await super().propose_tools(
                role, self._with_replay_context(role, instructions), messages, tools,
            )
        # Verifier requests rebuild the instructions lazily, after its budget is reserved.
        original = call.instructions
        call.instructions = lambda: self._with_replay_context(role, original())
        try:
            return await super().propose_tools(role, instructions, messages, tools)
        finally:
            call.instructions = original

    @staticmethod
    def _with_replay_context(role: str, instructions: str) -> str:
        final = CONCLUDE_GUIDANCE if role == "diagnosis.general" else ""
        return instructions + DEFAULT_REPLAY_GUIDANCE + final



def output_spec(question: str) -> OutputSpec:
    """Extract the public formatting contract; do not infer a diagnosis or device scope."""
    def labels(family: str) -> tuple[str, ...]:
        section = re.search(
            rf"^{family} fault output format:[^\n]*?Fault root causes include: (.*?)\. If multiple",
            question, flags=re.MULTILINE,
        )
        if not section:
            raise ValueError(f"Public case has no {family.lower()} fault category section")
        return tuple(
            x.strip(" ;") for x in re.split(r"\(\d+\)", section[1]) if x.strip(" ;")
        )

    return OutputSpec(
        format="LINE_RECORDS", delimiter=";", one_fault_per_line=True,
        fields=("fault-node", "destination-IP", "fault-reason"),
        alternate_field_sets=(("fault-node", "fault-port", "fault-reason"),),
        fault_reasons_by_locator={"destination-IP": labels("Route"), "fault-port": labels("Port")},
    )


async def run_case(
    case: CTBenchCase,
    environment: CTBenchEnvironment,
    store: SQLiteDomainStore,
    model_factory: Callable[[DiagnosisTrace], StructuredModel],
    *, paper_plan: PaperPlan | None = None,
) -> CaseRunResult:
    """Shared case assembly for online guarded runs and deterministic offline tests."""
    if environment.legacy_q1_fixture or environment.question_number != case.question_number:
        raise ValueError("Indexed case and replay inventory must be aligned; legacy input is not allowed")
    readable = frozenset(environment.command_catalog)
    if not readable:
        raise ValueError("Empty replay inventory")
    registry = builtin_diagnostic_skills()
    if any(row.skill_id.startswith("kb.") for row in registry.all_metadata()):
        raise ValueError("Unexpected legacy paper skill in native registry")
    app = VerificationCaseApplication(
        environment=environment, capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(
            readable_devices=readable, allowed_operations=frozenset({READ_CLI}),
            excluded_fault_targets=frozenset(s.upper() for s in case.excluded_fault_devices),
        ),
        domain_store=store, allow_model_raw_output=False, model_factory=model_factory,
        skill_registry=registry, paper_plan=paper_plan,
    )
    return await app.start(StartDiagnosisCommand(
        case_id=f"case:ctbench-indexed:{uuid4().hex}", scenario_id=case.scenario_id,
        question=case.question, requested_read_devices=set(readable),
        output_spec=output_spec(case.question),
    ))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-index", type=Path, required=True)
    parser.add_argument("--question", type=int, required=True)
    parser.add_argument("--model", required=True, choices=("deepseek-flash",))
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--dotenv", type=Path, required=True)
    parser.add_argument("--paper-mode", choices=("off", "fulltext", "card"), required=True)
    parser.add_argument("--paper-index", type=Path)
    parser.add_argument("--paper-notes", type=Path)
    parser.add_argument("--paper-release-manifest", type=Path)
    parser.add_argument("--archive-sdk", action="store_true")
    args = parser.parse_args(argv)
    require_checked_transport()
    case, environment, provenance = load_indexed_case(args.public_index, "RCA", args.question)
    if provenance["parser_metadata"]["status"] != "ATTESTED":
        raise ValueError("The public replay release is not attested")
    repo = Path(__file__).resolve().parents[1]
    options = (args.paper_index, args.paper_notes, args.paper_release_manifest)
    if args.paper_mode == "off":
        if any(x is not None for x in options):
            parser.error("off mode must not open paper assets")
        paper = None
    else:
        if any(x is None for x in options):
            parser.error("paper modes require index, notes, and release manifest")
        if any(x.resolve().is_relative_to(repo) for x in options[:2]):
            parser.error("the full paper assets must remain outside the checkout")
        paper = load_paper_plan(
            args.paper_mode, args.paper_index, args.paper_notes,
            args.paper_release_manifest, case.question,
        )
    config = load_pipeline_config(args.dotenv)
    base_url = config.get("OPENAI_BASE_URL") or ""
    api_key = config.get("OPENAI_API_KEY")
    endpoint = urlsplit(base_url)
    if (
        not api_key or endpoint.scheme != "https" or endpoint.netloc not in {
            "api.deepseek.com", "api.deepseek.com:443",
        }
        or endpoint.path.rstrip("/") not in {"", "/v1"} or endpoint.query or endpoint.fragment
    ):
        raise ValueError("The indexed evaluation requires its approved provider configuration")
    context_limit = config.get("ANTHILL_MODEL_CONTEXT_TOKENS")

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        return StaticReplayModel(
            trace, api_key=api_key, base_url=base_url, model=args.model,
            deepseek_thinking=False,
            context_limit_tokens=int(context_limit) if context_limit else None,
        )

    directory = args.run_dir.resolve()
    if directory.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Keep benchmark replay artifacts outside the code checkout")
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    local_metadata = {
        **provenance, "paper_mode": args.paper_mode, "model_raw_output": False,
        **({"paper_retrieval": paper.receipt()} if paper is not None else {}),
    }
    (directory / "replay_provenance.json").write_text(
        json.dumps(local_metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (directory / "public_question.json").write_text(
        json.dumps(case.public_payload(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    archive = archive_sdk_http(directory, api_key) if args.archive_sdk else nullcontext()
    with archive:
        result = asyncio.run(run_case(
            case, environment, SQLiteDomainStore(directory / "state.sqlite3"), backend,
            paper_plan=paper,
        ))
    (directory / f"{directory.name}.json").write_text(
        result.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )
    print(
        f"status={result.status.value} decision={result.diagnostic_decision or 'none'}",
        flush=True,
    )
    return 2 if result.status is CaseStatus.FAILED or result.presentation_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
