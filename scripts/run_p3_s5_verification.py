"""Compare two HVA prompts behind the same production verification Assignment."""

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from ctbench_p1 import StageTransport
from ctbench_p2_inputs import (
    RecordedMaterialFixture,
    StaticReplay,
    sdk_record,
    tool_calls,
    user_payload,
    window_key,
)
from run_ctbench import CTBenchModel, _diagnose

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.diagnosis_trace import runtime_source_identity
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG, CTBenchEnvironment
from anthill.host.structured import verification_model_call
from anthill.entrypoints.pipeline import load_pipeline_config

ROOT = Path(__file__).resolve().parents[1]
Q1 = ROOT / ".anthill/ctbench/20261208-210334-Q1"
# Frozen verifier.md at 6bc2d37d4a78785026ef972288c8eeef600e93d9.
BASELINE_VERIFIER_BLOB = "01c1a5bd20d6c1d0a5773f5117b3602609d6f5ae"
VERIFIER = Path("src/anthill/agents/definitions/verifier.md")
MODEL = "deepseek-flash"
PROVIDER = "https://api.deepseek.com"
DEVICE = "TEST_EDGE"
INITIAL_COMMAND = "display ospf peer"
FOLLOWUP_COMMAND = "display ospf peer verbose"
INITIAL = "Process 1, peer 192.0.2.2, local Ethernet1, state Init.\n"
SUPPORT = (
    "Process 1, peer 192.0.2.2, local Ethernet1, state Init.\n"
    "Receive trace for peer 192.0.2.2: local hello interval 10 s, received hello interval 20 s.\n"
    "The receive handler discarded the peer hello because the hello intervals differ.\n"
)
REFUTE = (
    "Process 1, peer 192.0.2.2, local Ethernet1, state Init.\n"
    "Receive trace for peer 192.0.2.2: local hello interval 10 s, received hello interval 10 s.\n"
    "The receive handler accepted the peer hello. The peer hello did not list this router ID.\n"
)
CONDITION = f"{DEVICE} discards the peer's received Hello because the two Hello intervals differ."
OBSERVED = "The local adjacency to 192.0.2.2 is in Init."


@dataclass(frozen=True)
class Fixture:
    case: CTBenchCase
    actions: tuple[dict, ...]
    replies: dict[tuple[str, str], bytes]
    catalog: dict[str, tuple[str, ...]]
    candidate: dict
    goal: dict
    handoff: dict
    label: str
    grounds: dict[str, tuple] | None = None

    def fingerprint(self):
        inputs = {
            "public": self.case.public_payload(), "actions": self.actions, "candidate": self.candidate,
            "goal": self.goal, "handoff": self.handoff, "catalog": self.catalog, "grounds": self.grounds,
            "captures": sorted((device, command, sha256(data).hexdigest())
                               for (device, command), data in self.replies.items()),
        }
        return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def q1_fixture(archive=Q1, *, read_turns=(1, 3, 8), proposal_turn=9, goal_turn=12, handoff_turn=7):
    original = json.loads((archive / f"{archive.name}.json").read_bytes())
    data = json.loads((archive / "public_question.json").read_bytes())
    case = CTBenchCase(data["question_number"], data["scenario_id"], data["question"],
                       tuple(data["excluded_fault_devices"]))
    store = RecordedMaterialFixture(archive / "state.sqlite3")
    case_id = original["case_id"]
    with store.transaction(write=False) as tx:
        observations = tx.observations(case_id)
    raw = store.raw_outputs(case_id)
    replies = {}
    catalog: dict[str, list[str]] = {}
    for row in observations:
        body = row.payload["http_body_capture"]
        reply = raw.read_capture(body["digest"], body["captured_bytes"], account=lambda _: None)
        payload = json.loads(reply)
        command = row.request.args["command"]
        assert payload["command_executed"] == (CONFIG_CAPTURE if command == SCOPED_CONFIG else command)
        replies[payload["device_name"], payload["command_executed"]] = reply
        catalog.setdefault(row.device, []).append(command)
    actions = tuple(args for sequence in read_turns
                    for name, args in tool_calls(sdk_record(archive, sequence, "response")["body"])
                    if name == "observe")
    [(name, candidate)] = tool_calls(sdk_record(archive, proposal_turn, "response")["body"])
    [(tool, goal)] = tool_calls(sdk_record(archive, goal_turn, "response")["body"])
    [(closing, handoff)] = tool_calls(sdk_record(archive, handoff_turn, "response")["body"])
    assert (name, tool, closing) == ("hypothesize", "verify", "handoff")
    assert len(replies) == 8 and goal["coverage"] == "full_mechanism"
    assert all(row["command"] in catalog.get(row["device"].upper(), ()) for row in actions)
    historical = user_payload(sdk_record(archive, proposal_turn, "request")["body"])
    grounds = {window["evidence_ref"]: window_key(window) for window in historical["evidence_working_set"]}
    return Fixture(case, actions, replies, {key: tuple(values) for key, values in catalog.items()},
                   candidate, goal, handoff, "recorded Q1 materials and Goal", grounds)


def synthetic_fixture(scenario):
    assert scenario in {"support", "refute", "atomic"}
    atomic = scenario == "atomic"
    question = (
        f"The OSPF adjacency to 192.0.2.2 on {DEVICE} is down and the local peer stays in Init.\n"
        "Investigate this synthetic fixture.\n"
        "Route fault output format: fault node;destination IP;fault root cause. "
        "Fault root causes include: (1) routing process error. If multiple faults exist, report each one.\n"
        "Port fault output format: fault node;fault port;fault root cause. "
        "Fault root causes include: (1) interface protocol parameter error. If multiple faults exist, report each one."
    )
    case = CTBenchCase(1, "scenario:s5-synthetic", question)
    command_data = {INITIAL_COMMAND: INITIAL}
    if not atomic:
        command_data[FOLLOWUP_COMMAND] = SUPPORT if scenario == "support" else REFUTE
    replies = {
        (DEVICE, command): json.dumps({
            "status": "success", "device_name": DEVICE, "command_executed": command, "result": data,
        }).encode()
        for command, data in command_data.items()
    }
    return Fixture(
        case, ({"device": DEVICE, "command": INITIAL_COMMAND, "purpose": "Collect the local neighbor state."},),
        replies, {DEVICE: tuple(command_data)},
        {"hypotheses": [{"mechanism": OBSERVED if atomic else CONDITION,
                         "rationale": "Investigate the reported local adjacency.", "fault_targets": [DEVICE]}]},
        {"coverage": "full_mechanism", "purpose": "challenge", "focus_devices": [DEVICE],
         "question": "Is the named local peer in Init?" if atomic else
                     "Do differing Hello intervals make the local router discard the peer's Hello?",
         "rationale": "Determine what the local evidence establishes about this proposition."},
        {"sufficiency": "PARTIAL", "summary": "Collected a local neighbor state snapshot.",
         "unresolved": ["The snapshot does not identify the conditions producing the observed state."]},
        f"synthetic {scenario} fixture",
    )


class S5Stage(StageTransport):
    """Supply the fixed prefix and reuse the HVA-only paid transport envelope."""

    def __init__(self, fixture, directory, calls, live, offline_hva, offline_gda):
        super().__init__("hva", fixture.actions, calls if live else 0, directory / "paid.jsonl")
        self.fixture = fixture
        self.calls = calls
        self.offline_hva = offline_hva
        self.offline_gda = offline_gda
        self.roles = Counter()

    def role_call_limit(self, role):
        if role == "diagnosis.verifier":
            consumed = self.paid_requests if self.max_paid_requests else self.roles["hva"]
            return max(0, self.calls - consumed)
        return None

    def controlled_actions(self, role, payload, tools):
        fixture = self.fixture
        if role.startswith("# Scoping Agent"):
            self.roles["scoping"] += 1
            start = (self.roles["scoping"] - 1) * 4
            if batch := fixture.actions[start:start + 4]:
                return [("observe", args) for args in batch]
            return [("handoff", fixture.handoff)]
        if role.startswith("# General Diagnosis Agent"):
            self.roles["gda"] += 1
            if self.roles["gda"] == 1:
                if fixture.grounds is None:
                    return [("hypothesize", fixture.candidate)]
                available = {window_key(window): window["evidence_ref"]
                             for window in material_ranges(payload)}
                hypotheses = [{**row, "grounds": [available[fixture.grounds[ref]] for ref in row["grounds"]]}
                              for row in fixture.candidate["hypotheses"]]
                return [("hypothesize", {"hypotheses": hypotheses})]
            if self.roles["gda"] == 2:
                context = payload["context_pack"]
                [node] = context["epistemic_state"]["hypotheses"]
                goal = {**fixture.goal, "target_hypotheses": [node["version_ref"]]}
                if fixture.label.startswith("synthetic"):
                    [capture] = context["materials"]
                    goal["reference_cues"] = [capture["ref"]]
                return [("verify", goal)]
            if self.offline_gda is not None:
                return self.offline_gda(self.roles["gda"], payload, tools)
            return [("respond", {"decision": "abstain", "summary": "Controlled GDA ends after the HVA handoff."})]
        if not role.startswith("# Hypothesis Verification Agent"):
            raise ValueError(f"Unexpected SDK role in S5: {role}")
        self.roles["hva"] += 1
        if self.max_paid_requests:
            return None
        if self.offline_hva is None:
            return [("report", {
                "status": "UNDETERMINED", "rationale": "Offline check of the assignment and prompt wiring.",
            })]
        return self.offline_hva(self.roles["hva"], payload, tools)


def prompt(arm):
    if arm == "baseline":
        return check_output(["git", "cat-file", "blob", BASELINE_VERIFIER_BLOB], cwd=ROOT).decode()
    return (ROOT / VERIFIER).read_text()


async def run(fixture, directory, *, arm="proposition", calls=8, live=False,
              expected_runtime=None, offline_hva=None, offline_gda=None):
    identity = runtime_source_identity()
    if live and identity["package_sha256"] != expected_runtime:
        raise ValueError("Live S5 requires the verified current runtime package fingerprint.")
    if not 1 <= calls <= 10 or live and (offline_hva is not None or offline_gda is not None):
        raise ValueError("Use up to ten HVA requests and elect either a provider or an offline fixture.")
    directory.mkdir(mode=0o700, parents=True)
    instructions = prompt(arm).rstrip()
    stage = S5Stage(fixture, directory, calls, live, offline_hva, offline_gda)
    config = load_pipeline_config(ROOT / ".env") if live else {"OPENAI_API_KEY": "s5-offline"}
    config.update(OPENAI_BASE_URL=PROVIDER, ANTHILL_DEEPSEEK_THINKING="false")
    if not config.get("OPENAI_API_KEY"):
        raise ValueError("Provide the DeepSeek key in the environment or local .env.")
    constructor = openai.AsyncOpenAI
    transport = stage if live else httpx.MockTransport(stage.handle_async_request)

    def client(**kwargs):
        return constructor(**kwargs, http_client=httpx.AsyncClient(transport=transport, follow_redirects=False))

    original = CTBenchModel.propose_tools

    async def with_hva_prompt(model, role, system, messages, tools):
        call = verification_model_call.get() if role == "diagnosis.verifier" else None
        if call is None:
            return await original(model, role, system, messages, tools)
        previous = call.instructions
        call.instructions = lambda: instructions
        try:
            return await original(model, role, system, messages, tools)
        finally:
            call.instructions = previous

    replies = StaticReplay(fixture.replies, devices=tuple(dict.fromkeys(device for device, _ in fixture.replies)))
    environment = CTBenchEnvironment(replies, command_catalog=fixture.catalog)
    store = SQLiteDomainStore(directory / "state.sqlite3")
    (directory / "experiment.json").write_text(json.dumps({
        "fixture": fixture.label, "fixture_sha256": fixture.fingerprint(), "runtime": identity,
        "prompt_arm": arm, "prompt_sha256": sha256((instructions + "\n").encode()).hexdigest(),
        "hva_call_limit": calls, "model": MODEL, "thinking": False, "live": live,
    }, indent=2))
    with (patch.object(openai, "AsyncOpenAI", client),
          patch.object(CTBenchModel, "propose_tools", with_hva_prompt),
          archive_sdk_http(directory, config["OPENAI_API_KEY"])):
        result = await _diagnose(SimpleNamespace(model=MODEL), fixture.case, store, config, environment,
                                 "case:p3-s5:", stage_transport=stage)
    (directory / "result.json").write_text(result.model_dump_json(indent=2))
    assert stage.roles["hva"], f"HVA did not start. See {directory / 'result.json'}."
    return result, store


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("q1", "support", "refute", "atomic"), default="q1")
    parser.add_argument("--prompt", choices=("baseline", "proposition"), required=True)
    parser.add_argument("--hva-calls", choices=(6, 8, 10), type=int, default=8)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--archive", type=Path, default=Q1)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--expected-runtime-sha256")
    args = parser.parse_args()
    fixture = q1_fixture(args.archive) if args.scenario == "q1" else synthetic_fixture(args.scenario)
    result, _ = asyncio.run(run(fixture, args.run_dir, arm=args.prompt, calls=args.hva_calls,
                                live=args.live, expected_runtime=args.expected_runtime_sha256))
    print(result.status, result.case_id, args.run_dir)
