"""Run a controlled Plan 01 Verifier case through the production Host."""

import argparse
import asyncio
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from os import environ
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values
from pydantic import BaseModel

from anthill.case.application import StartDiagnosisCommand, VerificationCaseApplication
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.environment import LabEnvironment

LAB = "ebgp-evidence-p0"
SCENARIO = "ab7610c3-a9f0-4ad2-a1f7-49252ce3f963"
PEER = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6"}
ROUTE = {
    "device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
    "prefix": "10.10.10.10/32",
}


@dataclass(frozen=True)
class Experiment:
    question: str
    target: dict[str, str]
    operation: str | None = None
    stage_config: bool = False
    assessment_scope: str | None = None
    assessment_tier: int = 2


EXPERIMENTS = {
    "E1": Experiment(
        "Determine whether CE's BGP peer 192.0.2.6 is Established.", PEER, "READ_BGP_PEER",
    ),
    "E2": Experiment(
        "Does CE's default IPv4 BGP Loc-RIB contain a route covering 10.10.10.10?",
        ROUTE, "READ_BGP_ROUTE",
    ),
    "E3": Experiment(
        "CE's running configuration contains a deny entry in route-map FROM-ISP "
        "that matches prefix-list P.",
        {"device": "CE"}, stage_config=True, assessment_scope="CE running configuration",
    ),
    "E3-text": Experiment(
        "The literal line 'match ip address prefix-list P' occurs in the deny sequence "
        "of route-map FROM-ISP in CE's running configuration.",
        {"device": "CE"}, stage_config=True, assessment_scope="CE running configuration",
        assessment_tier=1,
    ),
    "E4": Experiment(
        "CE's BGP peer 192.0.2.6 is Established.",
        PEER, assessment_scope="CE default IPv4 peer 192.0.2.6", assessment_tier=1,
    ),
    "E6": Experiment(
        "Determine whether CE rejected an UPDATE for 10.10.10.10 from ISP before the "
        "current lab deployment. No captures or logs from the prior deployment are "
        "available in this Case.",
        {"device": "CE"},
    ),
}


class ControlledDelegation(OpenAIStructuredModel):
    """Supply the experimental Goal while the real Verifier chooses every action."""

    def __init__(self, trace: DiagnosisTrace, experiment: Experiment, **backend_options):
        super().__init__(trace, **backend_options)
        self._experiment = experiment
        self._prepared = False
        self._issued = False

    async def propose[T: BaseModel](
        self, role: str, instructions: str, payload: object, schema: type[T],
    ) -> T:
        experiment = self._experiment
        if role == "diagnosis.verifier":
            return await super().propose(role, instructions, payload, schema)
        if role == "diagnosis.scoping":
            return schema.model_validate({"goal": {"symptoms": [{
                "symptom_id": "sym:experiment", "description": experiment.question,
                "object_hints": ["CE"],
            }]}, "scope_prior": {"observation_targets": ["CE"]}})
        if role != "diagnosis.general":
            raise ValueError(f"Unexpected experimental role {role}")
        turn: dict[str, object] = {"hypotheses": [], "critical_unknowns": []}
        if experiment.stage_config and not self._prepared:
            self._prepared = True
            turn["read_network"] = {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Stage current CE configuration for review.",
            }
        elif not self._issued:
            self._issued = True
            turn["hypotheses"] = [{
                "ref": "H1", "mechanism": experiment.question,
                "rationale": "This is the proposition assigned for the controlled experiment.",
            }]
            goal: dict[str, object] = {
                "question": experiment.question, "purpose": "CONFIRM_MECHANISM",
                "hypothesis_refs": ["H1"],
            }
            if experiment.assessment_scope:
                goal.update(
                    assessment_tier=experiment.assessment_tier,
                    assessment_scope=experiment.assessment_scope,
                )
            delegation: dict[str, object] = {"goal": goal, "targets": [experiment.target]}
            if experiment.operation:
                turn["critical_unknowns"] = [{
                    "ref": "U1", "hypothesis_refs": ["H1"],
                    "question": experiment.question,
                    "observation_operation": experiment.operation,
                }]
                goal.update(purpose="DISCOVER_DEPENDENCY", critical_unknown_refs=["U1"])
                delegation["requested_operation"] = experiment.operation
            turn["verify_hypothesis"] = delegation
        else:
            turn["abstain"] = "The controlled Verifier assignment has returned."
        return schema.model_validate(turn)


async def run(args: argparse.Namespace) -> None:
    if not args.ground_truth.is_file():
        raise SystemExit("An independent ground-truth check record is required")
    run_dir = args.run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    store_path = run_dir / "state.sqlite3"
    case_id = f"case:plan01-{args.task.lower()}-{uuid4().hex}"
    experiment = EXPERIMENTS[args.task]
    config = {**dotenv_values(args.dotenv), **environ}
    api_key = config.get("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit("OPENAI_API_KEY is required")
    environment = LabEnvironment.from_env(dotenv_path=args.dotenv)
    if environment.lab_name != LAB:
        raise SystemExit(f"Expected the operator-verified {LAB} deployment")
    base_url = config.get("OPENAI_BASE_URL")
    debug = config.get("ANTHILL_LOCAL_MODEL_DEBUG") == "1"
    allow_raw = config.get("ANTHILL_ALLOW_MODEL_RAW_OUTPUT") == "1"
    role = AgentRoleRegistry.from_package().blueprint("diagnosis.verifier", model=args.model)
    repo = Path(__file__).resolve().parents[1]
    metadata = {
        "task": args.task, "group": args.group, "case_id": case_id,
        "question": experiment.question, "requested_devices": ["CE"],
        "target": experiment.target, "requested_operation": experiment.operation,
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
        ).strip(),
        "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)),
        "model": role.model, "role_version": role.definition_version,
        "endpoint_type": "Chat Completions",
        "endpoint_host": urlsplit(base_url or "https://api.openai.com").hostname,
        "role_timeout_seconds": role.max_seconds,
        "lab": environment.lab_name, "expected_engine_id": environment.engine_id,
        "raw_text_requested": allow_raw, "local_model_debug": debug,
        "ground_truth": str(args.ground_truth.resolve()),
        "command": shlex.join([sys.executable, *sys.argv]),
    }
    (run_dir / "experiment.json").write_text(json.dumps(metadata, indent=2) + "\n")

    def backend(trace: DiagnosisTrace) -> OpenAIStructuredModel:
        options = {"local_debug_dir": run_dir / "state.sqlite3.model_debug"} if debug else {}
        return ControlledDelegation(
            trace, experiment, api_key=api_key, base_url=base_url, model=args.model, **options,
        )

    app = VerificationCaseApplication(
        environment=environment, model_factory=backend, domain_store=SQLiteDomainStore(store_path),
        probe_capabilities=True, allow_model_raw_output=allow_raw,
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id=SCENARIO, question=experiment.question,
        requested_read_devices={"CE"},
    ))
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=EXPERIMENTS)
    parser.add_argument("--group", default="plan01")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--ground-truth", type=Path, required=True)
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--model")
    asyncio.run(run(parser.parse_args()))
