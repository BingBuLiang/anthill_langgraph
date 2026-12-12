"""Replay the frozen Q1 prefix and prepare a bounded baseline/treatment GDA comparison."""

import argparse
import asyncio
import json
from hashlib import sha256
from pathlib import Path

import httpx
from ctbench_p1 import StageTransport, response
from ctbench_p2_inputs import sdk_record, user_payload, window_key
from run_p3_stabilization_replay import dump, replay

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.diagnosis_trace import runtime_source_identity
from anthill.case.orchestration.dynamic_scoping import INITIAL_SCOPING_LIMITS
from anthill.ctbench.sdk_audit import CTBenchSDKArchive
from anthill.entrypoints.pipeline import load_pipeline_config

ROOT = Path(__file__).resolve().parents[1]
ARCHIVES = ROOT / ".anthill/ctbench"
Q1 = ARCHIVES / "20261209-111337-Q1"
TOOL_ARCHIVE = ARCHIVES / "20261208-232458-Q1"
START = 14
MAX_CALLS = 3
MODEL = "deepseek-flash"
PROVIDER = "https://api.deepseek.com"
ARMS = ("baseline", "treatment")


def admission_events(trace, kind):
    return [event["payload"] for event in trace.events if event["kind"] == kind]


class DecisionWindow(StageTransport):
    """Forward only measured GDA calls. Let the Host dispatch accepted Goals normally."""

    def __init__(
        self, directory, arm, original, verify_tool, *, config, calls=MAX_CALLS, mock=None
    ):
        super().__init__("hypothesize", (), calls if config else 0, directory / "paid.jsonl")
        self.audit = CTBenchSDKArchive(directory, (config or {}).get("OPENAI_API_KEY"))
        self.arm = arm
        self.original = original
        self.verify_tool = verify_tool
        self.calls = calls
        self.mock = mock
        self.measured = 0
        self.stop = None

    def role_call_limit(self, role):
        # The experimental transport cap never changes the Host's resource calculation.
        return None

    def controlled_actions(self, role, payload, tools):
        return None

    def arm_wire(self, wire, payload):
        if self.arm == "baseline":
            old_payload = user_payload(self.original)
            wire["messages"][0]["content"] = self.original["messages"][0]["content"]
            old_tools = {tool["function"]["name"]: tool for tool in self.original["tools"]}
            old_tools["verify"] = self.verify_tool
            wire["tools"] = [
                old_tools[tool["function"]["name"]]
                if tool["function"]["name"] in {"hypothesize", "verify"}
                else tool
                for tool in wire["tools"]
            ]
            if payload.get("replanning"):
                progress = payload["context_pack"]["investigation_progress"]
                progress.pop("conditional_paths", None)
                payload["required_next_action"] = old_payload["required_next_action"]
                wire["messages"][-1]["content"] = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                )
        return wire

    async def __call__(self, request, sequence, trace):
        wire = json.loads(request.content)
        role = wire["messages"][0]["content"].splitlines()[0]
        payload = user_payload(wire)
        if role == "# Hypothesis Verification Agent":
            return response(
                request,
                [
                    (
                        "report",
                        {
                            "status": None,
                            "rationale": (
                                "Controlled HVA response for the GDA decision experiment. "
                                "No assessment was performed."
                            ),
                            "incomplete": True,
                        },
                    )
                ],
                sequence,
            )
        if role != "# General Diagnosis Agent":
            self.stop = "out_of_measurement_role"
            return httpx.Response(
                400,
                request=request,
                json={
                    "error": {"message": "The experiment measures GDA decisions only."},
                },
            )
        if admission_events(trace, "verification_requested"):
            self.stop = "goal_accepted"
        elif self.measured >= self.calls:
            self.stop = "call_cap"
        elif payload.get("required_stop"):
            self.stop = "host_settlement"
        if self.stop:
            return response(
                request,
                [
                    (
                        "respond",
                        {
                            "decision": "abstain",
                            "summary": f"Controlled close of GDA experiment ({self.stop}).",
                        },
                    )
                ],
                sequence,
            )

        if self.measured == 0:
            progress = payload["context_pack"]["investigation_progress"]
            windows = [window_key(row) for row in material_ranges(payload)]
            historical = user_payload(self.original)
            if (
                not payload.get("replanning")
                or progress["consecutive_no_progress"] != 3
                or payload.get("committed_hypothesis_refs")
                or payload.get("feedback")
                or sorted(windows)
                != sorted(window_key(row) for row in historical["evidence_working_set"])
                or payload["context_pack"]["task_constraints"]
                != historical["context_pack"]["task_constraints"]
                or payload["remaining_llm_calls"] != historical["remaining_llm_calls"]
                or payload["available_tools"] != historical["available_tools"]
            ):
                raise ValueError("The replay start differs from the frozen Q1 request.")
        self.measured += 1
        wire = self.arm_wire(wire, payload)
        headers = {
            key: value for key, value in request.headers.items() if key.lower() != "content-length"
        }
        outgoing = httpx.Request(
            request.method,
            request.url,
            headers=headers,
            json=wire,
            extensions=request.extensions.copy(),
        )
        await self.audit.on_request(outgoing)
        if self.max_paid_requests:
            self.request_index = sequence - 1
            reply = await self.handle_async_request(outgoing)
        elif self.mock:
            reply = self.mock(outgoing, self.measured)
        else:
            reply = response(
                outgoing,
                [
                    (
                        "respond",
                        {
                            "decision": "abstain",
                            "summary": "Offline entrance check. No autonomous decision requested.",
                        },
                    )
                ],
                sequence,
            )
        reply.request = outgoing
        await self.audit.on_response(reply)
        return reply


async def run_arm(directory, arm, *, archive=Q1, config=None, calls=MAX_CALLS, mock=None):
    if arm not in ARMS or calls not in {2, 3} or config and mock:
        raise ValueError("Specify a comparison arm, 2–3 GDA calls, and one transport.")
    original = sdk_record(archive, START, "request")["body"]
    verify_baseline = next(
        tool
        for tool in sdk_record(TOOL_ARCHIVE, 9, "request")["body"]["tools"]
        if tool["function"]["name"] == "verify"
    )
    # replay creates the Case output directory itself. The measurement audit lives beside it.
    directory.mkdir(mode=0o700)
    window = DecisionWindow(
        directory, arm, original, verify_baseline, config=config, calls=calls, mock=mock
    )
    sdk_config = config or {
        "OPENAI_API_KEY": "r2-closure-offline",
        "OPENAI_BASE_URL": PROVIDER,
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }
    result = await replay(
        argparse.Namespace(
            archive=archive,
            run_dir=directory / "replay",
            model=MODEL,
            disable_query_reuse=False,
            stop_after=START - 1,
            continuation_transport=window,
            provider_config=sdk_config,
            scoping_limits=INITIAL_SCOPING_LIMITS,
            unavailable_missing=True,
        )
    )
    trace = result.diagnosis_trace
    goals = [row["payload"]["goal_id"] for row in trace if row["kind"] == "verification_requested"]
    dump(
        directory / "experiment.json",
        {
            "arm": arm,
            "historical_sdk_request": START,
            "model": MODEL,
            "measured_gda_calls": window.measured,
            "provider_attempts": window.paid_requests,
            "provider_call_limit": window.calls,
            "stop": window.stop or result.termination,
            "verified_goals": goals,
            "hva": "controlled (no independent judgment)",
        },
    )
    return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--gda-calls", type=int, choices=(2, 3), default=MAX_CALLS)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--expected-runtime-sha256")
    args = parser.parse_args()
    identity = runtime_source_identity()
    config = None
    if args.live:
        if args.expected_runtime_sha256 != identity["package_sha256"]:
            parser.error("The current runtime fingerprint must match the reviewed experiment.")
        config = load_pipeline_config(ROOT / ".env")
        if not config.get("OPENAI_API_KEY"):
            parser.error("A DeepSeek API key is required.")
        config = {
            "OPENAI_API_KEY": config["OPENAI_API_KEY"],
            "OPENAI_BASE_URL": PROVIDER,
            "ANTHILL_DEEPSEEK_THINKING": "false",
        }
    args.run_dir.mkdir(mode=0o700)
    dump(
        args.run_dir / "frozen_inputs.json",
        {
            "runtime": identity,
            "archive": Q1.name,
            "historical_sdk_request": START,
            "request_sha256": sdk_record(Q1, START, "request")["body_sha256"],
            "sqlite_sha256": sha256((Q1 / "state.sqlite3").read_bytes()).hexdigest(),
            "live": args.live,
            "total_provider_call_limit": 6 * args.gda_calls if args.live else 0,
        },
    )
    for arm in ARMS:
        await run_arm(args.run_dir / f"{arm}-preflight", arm, calls=args.gda_calls)
    if args.live:
        for repetition in range(1, 4):
            for arm in ARMS:
                await run_arm(
                    args.run_dir / f"{arm}-{repetition}", arm, calls=args.gda_calls, config=config
                )


if __name__ == "__main__":
    asyncio.run(main())
