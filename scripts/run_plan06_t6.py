"""Replay the same real GDA hypothesis and Goal prefix before live paired investigation."""

import argparse
import asyncio
import json
import os
import re
import subprocess
from hashlib import sha256
from pathlib import Path

from dotenv import dotenv_values
from run_plan06_live import preflight

from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.diagnosis.general_diagnosis.native_tools import bind_diagnosis_action
from anthill.entrypoints.input import read_scenario
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.network.environment import LabEnvironment


def recorded_prefix(source: Path, goal_index: int) -> dict:
    rows = json.loads(source.read_text())["diagnosis_trace"]
    turns = [row["payload"] for row in rows if row["kind"] == "diagnosis_turn"]
    hypotheses = next(
        row["hypotheses"] for row in turns if row["next_action"] == "UPDATE_HYPOTHESES"
    )
    goal = [row["action"] for row in turns if row["next_action"] == "VERIFY"][goal_index - 1]
    fields = (
        "ref", "mechanism", "rationale", "investigation_priority",
        "fault_targets",
    )
    common_hypotheses = [
        {**{key: row[key] for key in fields if row.get(key) is not None},
         "rivals": row["alternative_to"], "unknowns": row["unresolved_preconditions"]}
        for row in hypotheses
    ]
    # Source IDs belong to the original case. They convey no citation authority in a new case.
    for row in common_hypotheses:
        row["rationale"] = re.sub(r"\(ev:[^)]+\)", "", row["rationale"])
    actions = {
        "update_hypotheses": {"hypotheses": common_hypotheses},
        "verify_open": {key: value for key, value in goal.items() if key != "kind"},
    }
    for name, arguments in actions.items():
        bind_diagnosis_action(name, arguments)
    return actions


class SeededGDA(OpenAIStructuredModel):
    def __init__(self, *, trace, seed: dict, output: Path, **kwargs):
        super().__init__(trace, **kwargs)
        self.seed = iter(seed.items())
        self.output = output
        self.frozen = False

    async def propose_tools(self, role, instructions, messages, tools):
        if role == "diagnosis.general":
            item = next(self.seed, None)
            current = json.loads(messages[-1]["content"])
            if item is not None:
                name, arguments = item
                if name == "verify_open":
                    snapshot = current["context_pack"]["epistemic_state"]
                    self.output.joinpath("shared-epistemic-state.json").write_text(
                        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True),
                    )
                self._trace.append("t6_common_prefix_replayed", {
                    "role": role, "tool": name,
                    "sha256": sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest(),
                })
                return {"role": "assistant", "tool_calls": [{
                    "type": "function", "id": f"t6-seed-{name}",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }]}
            feedback = current.get("feedback")
            if isinstance(feedback, dict) and "assignment_ref" in feedback and not self.frozen:
                self.output.joinpath("first-feedback.json").write_text(
                    json.dumps(feedback, ensure_ascii=False, indent=2),
                )
                self.frozen = True
        return await super().propose_tools(role, instructions, messages, tools)


async def run(args):
    settings = {**dotenv_values(".env"), **os.environ}
    source = read_scenario(args.scenario)
    seed = recorded_prefix(args.source, args.goal_index)
    env = LabEnvironment.from_env()
    app = VerificationCaseApplication(
        environment=env, domain_store=SQLiteDomainStore(args.output / "state.sqlite3"),
        allow_model_raw_output=True, initial_scoping=None, discovery_reads=0,
        model_factory=lambda trace: SeededGDA(
            trace=trace, seed=seed, output=args.output,
            api_key=settings["OPENAI_API_KEY"], base_url=settings.get("OPENAI_BASE_URL"),
            model=None, deepseek_thinking=False,
        ),
    )
    command = StartDiagnosisCommand(
        case_id=f"case:t6:{args.output.name}", scenario_id=source.scenario_id,
        question=source.task.question, requested_read_devices={"CE", "ISP", "ORIGIN"},
    )
    result = await app.start(command)
    args.output.joinpath("run.json").write_text(result.model_dump_json(indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab", required=True)
    parser.add_argument("--alternate", action="store_true")
    parser.add_argument("--scenario", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--goal-index", type=int, default=1)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.goal_index < 1:
        parser.error("--goal-index must be positive")
    args.output.mkdir(parents=True)
    os.environ["ANTHILL_CONTAINERLAB_NAME"] = args.lab
    condition = "f1-alternate" if args.alternate else "f1"
    try:
        if not preflight(condition, args.lab):
            return 2
        asyncio.run(run(args))
        return 0 if preflight(condition, args.lab) else 2
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
