"""Run one P2 cognitive collaboration experiment through the CTBench diagnosis entry."""

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from unittest.mock import patch

import httpx
from ctbench_p1 import MAX_PAID_OUTPUT_TOKENS, MAX_PAID_WIRE_BYTES, response
from ctbench_p2_inputs import (
    HANDOFF,
    QUESTION,
    ROOT,
    StaticReplay,
    input_manifest,
    load_archived_feedback,
    load_material,
    sdk_record,
    tool_calls,
    user_payload,
)
from pydantic import ValidationError
from run_ctbench import _diagnose

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.diagnosis_trace import runtime_source_identity
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.orchestration.report_admission import project_report_audit_events, report_wire
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.contracts.goals import VerificationReport
from anthill.ctbench import CTBenchCase
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment
from anthill.entrypoints.pipeline import load_pipeline_config

MODEL = "deepseek-flash"
BASE_URL = "https://api.deepseek.com"
PHASES = ("ca1", "ca2", "ca3")
MAX_PAID_REQUESTS = {"ca1": 6, "ca2": 4}
COST_LIMIT = {"ca1": Decimal("0.30"), "ca2": Decimal("0.20")}
FROZEN_PACKAGE = "cbb9a46821c9cebdba5fcd364b58c9807b88963899e78aa66973eeabab233d94"
FROZEN_INPUTS = "e045fa56a504b2d50ee5587d65f2ecc24a30c6a1a5712c26f0bdb4374612f4a0"
REVISED_GDA_COMMIT = "ceec0e4ed7afc1f7727a171d08802f7fd2e600a1"
GDA_PROMPT = Path("src/anthill/diagnosis/agents/definitions/diagnosis.md")
ROLES = {
    "# Scoping Agent": "scoping",
    "# General Diagnosis Agent": "gda",
    "# Hypothesis Verification Agent": "hva",
}
STOP = ("respond", {"decision": "abstain", "summary": "The controlled experiment is complete."})
UNRESOLVED = [
    "Peer advertisement arrival and acceptance were not measured in the relevant incident window.",
]


def peak_reserve(body_bytes: int, output_tokens: int) -> Decimal:
    # Reserve one input token per byte plus protocol allowance, at a cache miss.
    return (Decimal(body_bytes + 4096) * Decimal("0.30")
            + Decimal(output_tokens) * Decimal("1.20")) / 1_000_000


@dataclass(frozen=True)
class CA3Budget:
    total: int = 14
    gda: int = 8
    hva: int = 6
    feedback: int = 2

    def __post_init__(self):
        if not (1 <= self.hva <= min(6, self.total)
                and 2 <= self.feedback < self.gda <= min(8, self.total)
                and self.feedback < self.total <= 14):
            raise ValueError("CA3 calls must fit total <= 14, GDA <= 8, HVA <= 6 "
                             "and reserve at least two GDA calls for REPORT feedback")

    @property
    def cost_limit(self) -> Decimal:
        return self.total * peak_reserve(MAX_PAID_WIRE_BYTES, MAX_PAID_OUTPUT_TOKENS)


class ExperimentTransport:
    """Serve controlled SDK turns locally and meter eligible real requests."""

    def __init__(
        self, phase, branch, live, actions, stdout, feedback, directory, *, ca3_budget=None,
    ):
        self.phase = phase
        self.branch = branch
        self.live = live
        self.actions = actions
        self.stdout = stdout
        self.feedback = feedback
        self.directory = directory
        self.turns = Counter()
        self.paid = Counter()
        self.calls = self.paid if live else Counter()
        self.ca3_budget = (ca3_budget or CA3Budget()) if phase == "ca3" else None
        self.trace = None
        self.gda_calls_before_report = None
        self.requests = []
        self.reserve = Decimal(0)
        self.ca2_report = None
        self.ca2_ready = False

    def bind_trace(self, trace):
        self.trace = trace

    def remaining_paid(self, role):
        budget = self.ca3_budget
        if budget is None:
            return MAX_PAID_REQUESTS[self.phase] - self.paid.total()
        if self.gda_calls_before_report is None and self.trace is not None and any(
            event["kind"] == "verification_report"
            and event["payload"].get("report_ref") and event["payload"].get("communication_ref")
            for event in self.trace.events
        ):
            self.gda_calls_before_report = self.calls["gda"]
        remaining = budget.total - self.calls.total()
        if role == "hva":
            feedback_calls_used = (self.calls["gda"] - self.gda_calls_before_report
                                   if self.gda_calls_before_report is not None else 0)
            hold = max(0, budget.feedback - feedback_calls_used)
            return max(0, min(budget.hva - self.calls["hva"], remaining - hold))
        hold = budget.feedback if self.gda_calls_before_report is None else 0
        return max(0, min(budget.gda - self.calls["gda"], remaining) - hold)

    def role_call_limit(self, role):
        if role == "diagnosis.verifier":
            if self.phase == "ca2" and self.ca2_report is not None:
                return 0  # Later Goals are measurable without replaying the fixed REPORT onto them.
            return self.remaining_paid("hva") if self.ca3_budget else None
        if role == "diagnosis.general" and (self.live or self.ca3_budget):
            if self.phase == "ca1" and self.turns["hva"]:
                return None  # Controlled settlement after the measured Assignment launch.
            return self.remaining_paid("gda")
        return None

    def check_first_gda(self, payload):
        pack = payload["context_pack"]
        if not (pack["scoping_result"]["outcome"] == "PARTIAL"
                and pack["topology"]["nodes"]
                and not pack.get("epistemic_state", {}).get("hypotheses")
                and not payload.get("feedback") and not pack.get("verification_reports")):
            raise ValueError("The opening GDA Wire is not the frozen empty cognitive start")
        windows = material_ranges(payload)
        delivered = {}
        for row in sorted(windows, key=lambda row: row["start_byte"]):
            key = (row["device"], row["command"])
            prior = delivered.get(key, b"")
            data = row["text"].encode()
            if row["start_byte"] != len(prior) or row["end_byte"] != len(prior) + len(data):
                raise ValueError("Opening GDA evidence is not contiguous and byte-identical")
            delivered[key] = prior + data
        if delivered != self.stdout:
            raise ValueError("Opening GDA Wire did not receive the complete frozen material")

    def controls(self, role, payload, menu):
        turn = self.turns[role]
        if role == "scoping":
            if turn <= 2:
                batch = self.actions[(turn - 1) * 4:turn * 4]
                return [("observe", row) for row in batch], "frozen-scoping"
            if turn != 3:
                raise ValueError("Unexpected Scoping round after the fixed handoff")
            # Bind the archived prose to the exact ranges actually sent on this run.
            return [("handoff", {
                "handoff_readiness": HANDOFF["sufficiency"],
                "network_context": [{
                    "statement": HANDOFF["summary"], "epistemic_status": "OBSERVED",
                    "source_refs": [row["evidence_ref"] for row in material_ranges(payload)],
                }],
                "unresolved_premises": [{
                    "premise": premise, "impact_on_diagnosis": HANDOFF["limitations"][0],
                } for premise in HANDOFF["unresolved"]],
                "limitations": HANDOFF["limitations"],
            })], "frozen-scoping"

        if role == "hva":
            if self.phase == "ca3" and self.live:
                return None, "provider"
            if self.phase == "ca1":
                return [("report", {
                    "status": "UNDETERMINED",
                    "rationale": "The controlled run validates execution of the delegation.",
                })], "ca1-execution-control"
            windows = material_ranges(payload)
            if self.phase == "ca2":
                self.check_ca2_goal(turn, payload)
                if self.branch == "recorded":
                    self.ca2_report = self.feedback.report_arguments(windows)
                    return [("report", self.ca2_report)], "archived-hva-report"
            if self.phase == "ca3" and turn == 1 and "look" in menu:
                return [("look", {"request": {"operation": "restore",
                                             "observation_ids": [windows[0]["ref"]],
                                             "stream": "stdout"}})], "mock-joint"
            if not windows:
                windows = payload["context"]["evidence_access_options"]["delivered_windows"]
            report = {
                "status": "UNDETERMINED",
                "rationale": "The archived VRRP output describes local roles and the VLAN output "
                             "describes local membership. These snapshots do not measure peer "
                             "advertisement arrival or acceptance during the incident.",
                "basis_refs": [row["evidence_ref"] for row in windows
                               if row["command"] in {"display vrrp verbose", "display vlan"}],
                "unresolved": UNRESOLVED,
            }
            if len(report["basis_refs"]) != 4:
                raise ValueError("The Q1 assessment requires both pairs of archived captures")
            self.ca2_report = report if self.phase == "ca2" else None
            return [("report", report)], (
                "controlled-q1-unresolved" if self.phase == "ca2" else "mock-joint"
            )

        if turn == 1:
            self.check_first_gda(payload)
        if self.phase == "ca1" and self.turns["hva"]:
            return [STOP], "ca1-settlement"
        if self.ca3_budget and not self.live and menu == {"respond"}:
            return [STOP], "mock-gda"
        if self.phase == "ca2" or not self.live:
            if turn == 1:
                source = "frozen-candidate" if self.phase == "ca2" else "mock-gda"
                return [self.feedback.prefix[0]], source
            if turn == 2:
                return [("verify", self.feedback.goal_arguments(payload))], (
                    "frozen-goal" if self.phase == "ca2" else "mock-gda"
                )
        if self.phase == "ca2" and not self.ca2_ready:
            shown = payload.get("feedback") or {}
            if not (
                self.ca2_report and shown.get("report_ref") and shown["coverage"] == "PREMISE_ONLY"
                and shown["execution_outcome"] == "COMPLETED"
                and all(shown[key] == value for key, value in self.ca2_report.items())
            ):
                raise ValueError("The measured CA2 GDA requires the full REPORT on Wire")
            self.ca2_ready = True
        if self.live:
            return None, "provider"
        return self.mock_after_report(turn, payload), "mock-gda"

    def check_ca2_goal(self, turn, payload):
        frozen = self.feedback.assignment["goal"]
        actual = payload["goal"]
        if (turn != 1 or actual["proposition"] != frozen["question"]
                or actual["verification_scope"] != frozen["verification_scope"]
                or actual["purpose"] != frozen["purpose"]
                or [target["device"] for target in payload["exact_targets"]]
                   != self.feedback.prefix[1][1]["focus_devices"]):
            raise ValueError("The controlled CA2 REPORT is bound to its original Goal and scope")

    @staticmethod
    def mock_after_report(turn, payload):
        if turn == 3:
            report = payload["feedback"]
            [h] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return [("revise", {"ref": h["ref"],
                               "rationale": f"The premise review was {report['status']}; "
                                            "local state leaves advertisement delivery open."})]
        if turn == 4:
            refs = [row["evidence_ref"] for row in material_ranges(payload)
                    if row["command"] == "display vrrp verbose"]
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return [("relate", {"relations": [{
                "source_ref": ref, "target_ref": hypothesis["version_ref"],
                "relation": "GROUNDS",
                "reason": "The local role motivates investigation of the transport premise.",
            } for ref in refs]})]
        return [STOP]

    def sdk(self):
        import openai

        constructor = openai.AsyncOpenAI

        def client(**kwargs):
            return constructor(**kwargs, http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(self.dispatch),
            ))

        return patch.object(openai, "AsyncOpenAI", client)

    async def dispatch(self, request):
        body = await request.aread()
        wire = json.loads(body)
        role = ROLES[wire["messages"][0]["content"].splitlines()[0]]
        self.turns[role] += 1
        menu = {row["function"]["name"] for row in wire.get("tools", ())}
        sequence = request.extensions["ctbench_sdk_audit_sequence"]
        record = {"sdk": sequence, "role": role, "turn": self.turns[role],
                  "sha256": sha256(body).hexdigest(), "source": "rejected"}
        self.requests.append(record)
        try:
            actions, source = self.controls(role, user_payload(wire), menu)
            if actions is not None:
                if not {name for name, _ in actions} <= menu:
                    raise ValueError("A controlled action is unavailable on the SDK menu")
                if self.ca3_budget and role in {"gda", "hva"}:
                    if self.remaining_paid(role) <= 0:
                        raise ValueError("Mock CA3 turn exceeds the configured role allowance")
                    self.calls[role] += 1
                record["source"] = source
                return response(request, actions, sequence)
            return await self.forward(request, wire, role, len(body), record)
        except (KeyError, ValueError) as exc:
            record["error"] = str(exc)
            return httpx.Response(432, request=request, json={"error": {"message": str(exc)}})
        finally:
            with (self.directory / "transport.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def forward(self, request, wire, role, body_bytes, record):
        if not (self.live and self.remaining_paid(role) > 0
                and str(request.url) == BASE_URL + "/chat/completions"
                and wire["model"] == MODEL and wire["temperature"] == 0
                and wire["thinking"] == {"type": "disabled"} and not wire.get("stream")
                and 0 < wire["max_tokens"] <= MAX_PAID_OUTPUT_TOKENS
                and body_bytes <= MAX_PAID_WIRE_BYTES):
            raise ValueError("Request exceeds the frozen provider, role or SDK budget envelope")
        reserve = peak_reserve(body_bytes, wire["max_tokens"])
        limit = self.ca3_budget.cost_limit if self.ca3_budget else COST_LIMIT[self.phase]
        if self.reserve + reserve > limit:
            raise ValueError("Estimated peak-cost ceiling reached")
        self.reserve += reserve
        self.paid[role] += 1
        record.update(source="provider", reserve_usd=str(reserve))
        async with httpx.AsyncHTTPTransport(retries=0) as upstream:
            reply = await upstream.handle_async_request(request)
            await reply.aread()
        record["http_status"] = reply.status_code
        try:
            provider_data = reply.json()
        except ValueError:
            provider_data = {}
        record.update(usage=provider_data.get("usage"), model=provider_data.get("model"),
                      system_fingerprint=provider_data.get("system_fingerprint"))
        return reply


async def run(
    phase, branch, directory, *, live=False, ca3_budget=None, gda_prompt="baseline",
    expected_runtime_sha256=None,
):
    if gda_prompt not in {"baseline", "revised"}:
        raise ValueError("Select the baseline or revised GDA Prompt")
    if phase != "ca3" and (ca3_budget is not None or gda_prompt != "baseline"):
        raise ValueError("GDA Prompt comparisons and call overrides are only available for CA3")
    baseline = runtime_source_identity()
    if expected_runtime_sha256 is not None and (phase != "ca3" or gda_prompt != "baseline"):
        raise ValueError("An explicit runtime freeze is available for the CA3 baseline arm.")
    runtime_freeze = expected_runtime_sha256 or FROZEN_PACKAGE
    if live and baseline["package_sha256"] != runtime_freeze:
        raise ValueError("The runtime package differs from the recorded acceptance freeze")
    actions, stdout, replies = load_material()
    feedback = load_archived_feedback(stdout)
    manifest = input_manifest(actions, stdout, replies, feedback)
    input_digest = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    if live and input_digest != FROZEN_INPUTS:
        raise ValueError("The replay inputs differ from the recorded acceptance freeze")
    prompt_override = (
        check_output(["git", "show", f"{REVISED_GDA_COMMIT}:{GDA_PROMPT.as_posix()}"],
                     cwd=ROOT, encoding="utf-8")
        if gda_prompt == "revised" else None
    )
    case = CTBenchCase.load(QUESTION)
    replay = StaticReplay(replies)
    catalog = {device: tuple(command for owner, command in stdout if owner == device)
               for device, _ in stdout}
    config = load_pipeline_config(ROOT / ".env") if live else {"OPENAI_API_KEY": "p2-ca-offline"}
    if not config.get("OPENAI_API_KEY"):
        raise ValueError("Provider key is missing")
    config.update(OPENAI_BASE_URL=BASE_URL, ANTHILL_DEEPSEEK_THINKING="false",
                  ANTHILL_MODEL_CONTEXT_TOKENS="125000")
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    (directory / "inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    experiment = ExperimentTransport(
        phase, branch, live, actions, stdout, feedback, directory, ca3_budget=ca3_budget,
    )
    limits = ScopingLimits(max_reads=8)
    limits = replace(limits, case_reserve=tuple(
        (resource, amount) for resource, amount in limits.case_reserve
        if resource is not BudgetResource.NETWORK_READ
    ))
    store = SQLiteDomainStore(directory / "state.sqlite3")
    with experiment.sdk(), archive_sdk_http(directory, config["OPENAI_API_KEY"]):
        result = await _diagnose(
            argparse.Namespace(model=MODEL), case, store, config,
            CTBenchEnvironment(replay, 1, catalog), f"case:p2-{phase}:",
            scoping_limits=limits, quotas={BudgetResource.NETWORK_READ: 8},
            wall_time_seconds=300, stage_transport=experiment,
            gda_instructions=prompt_override,
        )
    (directory / "result.json").write_text(result.model_dump_json(indent=2) + "\n")
    summary = audit(directory, store, result.case_id, experiment.requests)
    summary.update(
        phase=phase, branch=branch, runtime=baseline, live=live, status=result.status.value,
        diagnostic_decision=result.diagnostic_decision,
        complete_rca=result.diagnostic_decision == "complete",
        case_id=result.case_id, paid=dict(experiment.paid), reserve_usd=str(experiment.reserve),
        input_sha256=input_digest,
        source_report=feedback.source if phase == "ca2" and branch == "recorded" else None,
    )
    if experiment.ca3_budget:
        opening = next(row["sdk"] for row in summary["wire"] if row["role"] == "gda")
        system = sdk_record(directory, opening, "request")["body"]["messages"][0]["content"]
        summary.update(
            gda_prompt=gda_prompt, gda_system_sha256=sha256(system.encode()).hexdigest(),
            ca3_budget=asdict(experiment.ca3_budget),
            gda_calls_before_report=experiment.gda_calls_before_report,
            mock_calls=dict(experiment.calls) if not live else {},
        )
    (directory / "audit.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({key: summary[key] for key in (
        "phase", "branch", "status", "paid", "assignment_launches", "report_deliveries",
    )}, ensure_ascii=False), flush=True)
    return summary


def audit(directory, store, case, requests):
    from anthill.case.short_references import restore_material_ids

    with store.transaction(write=False) as tx:
        index = tx.material_index(case)
        events = project_report_audit_events(tx, case, tx.diagnosis_events(case))
        observations = tx.observations(case)
    by_kind = {}
    for event in events:
        by_kind.setdefault(event["kind"], []).append(event["payload"])
    if len(observations) != 8 or any(row.initiator != "diagnosis.scoping" for row in observations):
        raise ValueError("The Case did not use the frozen observation budget")
    acknowledged = {row["sdk_body_sha256"]: row["invocation"]
                    for row in by_kind.get("model_response_acknowledged", ())}
    wire = []
    deliveries = []
    report_events = {row["report_ref"]: row for row in by_kind.get("verification_report", ())
                     if row.get("report_ref")}
    confirmed = {row["invocation"]: row
                 for row in by_kind.get("evidence_working_set_confirmed", ())}
    dispatched = {row["invocation"]: row
                  for row in by_kind.get("evidence_working_set_dispatched", ())}
    for entry in requests:
        number = entry["sdk"]
        sent = sdk_record(directory, number, "request")
        if sent["body_sha256"] != entry["sha256"]:
            raise ValueError("The SDK archive and transport bytes disagree")
        invocation = acknowledged.get(entry["sha256"])
        try:
            reply = sdk_record(directory, number, "response")
        except FileNotFoundError:
            if invocation:
                raise
            reply = {}
        payload = restore_material_ids(user_payload(sent["body"]), index)
        row = {**entry, "invocation": invocation, "response_sha256": reply.get("body_sha256"),
               "request_bytes": sent["body_bytes"],
               "tools": [name for name, _ in tool_calls(reply.get("body", {}))]}
        wire.append(row)
        if invocation in confirmed:
            check_receipts(payload, dispatched[invocation], confirmed[invocation])
        if entry["role"] != "gda" or not invocation:
            continue
        for delivered in by_kind.get("verification_report_delivered", ()):
            if delivered["invocation"] != invocation:
                continue
            ref = delivered["report_ref"]
            expected = {key: value for key, value in delivered.items() if key != "invocation"}
            if ref not in report_events or not report_on_wire(payload, expected):
                raise ValueError("The saved and confirmed REPORT could not be matched to GDA Wire")
            saved = report_events[ref]
            if any(saved[key] != delivered[key] for key in (
                "request_ref", "assignment_ref", "coverage", "rationale", "execution_outcome",
            )) or (saved["conclusion"] != delivered["status"]
                   or saved.get("basis_refs", []) != delivered["basis_refs"]
                   or saved.get("unresolved_conditions", []) != delivered["unresolved"]):
                raise ValueError("The GDA delivery does not match the persisted REPORT")
            deliveries.append({"sdk": number, **delivered})
    cognition = by_kind.get("cognition_committed", [])
    assignments = by_kind.get("verification_assignment", [])
    starts = by_kind.get("verification_started", [])
    goals = by_kind.get("verification_requested", [])
    first_h = next((row for row in cognition if row["hypotheses"]), None)
    first_goal = next((row for row in by_kind.get("diagnosis_turn", ())
                       if row.get("action", {}).get("kind") == "VERIFY_OPEN"), None)
    gda_rounds = {row["invocation"]: int(row["invocation"].split(":")[1]) + 1
                  for row in wire if row["role"] == "gda" and row["invocation"]}
    return {
        "wire": wire, "observations": len(observations),
        "first_h_round": gda_rounds.get(first_h["invocation"]) if first_h else None,
        "first_goal_round": gda_rounds.get(first_goal["invocation"]) if first_goal else None,
        "goals": goals, "assignments": assignments, "assignment_launches": len(starts),
        "starts": starts, "cognition": cognition, "reports": list(report_events.values()),
        "report_deliveries": len(deliveries), "deliveries": deliveries,
        "confirmed_receipts": by_kind.get("evidence_working_set_confirmed", []),
        "collaboration_budget": by_kind.get("collaboration_budget", []),
        "gda_decisions": by_kind.get("diagnosis_turn", []),
        "stops": by_kind.get("diagnosis_stopped", []),
    }


def report_on_wire(value, expected):
    if isinstance(value, list):
        return any(report_on_wire(item, expected) for item in value)
    if not isinstance(value, dict):
        return False
    if value.get("report_ref") == expected["report_ref"]:
        record = {key: item for key, item in value.items() if key != "applicable"}
        if record == expected:
            return True
        try:
            return report_wire(VerificationReport.model_validate(record)) == expected
        except ValidationError:
            pass  # A locator-only entry can accompany the full report elsewhere in this request.
    return any(report_on_wire(item, expected) for item in value.values())


def check_receipts(payload, dispatched, confirmed):
    windows = {row["source_ref"].removeprefix("receipt:"): row for row in material_ranges(payload)}
    stored = {row["receipt_id"]: row for row in dispatched["windows"]}
    for receipt in confirmed["receipt_ids"]:
        row = windows[receipt]
        if (row["ref"] != stored[receipt]["observation_id"]
            or sha256(row["text"].encode()).hexdigest() != stored[receipt]["slice_digest"]
            or any(row[key] != stored[receipt][key] for key in ("stream", "start_byte", "end_byte"))):
            raise ValueError("An SQLite Receipt does not match the actual SDK range")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("--branch", choices=("recorded", "unresolved"), default="recorded")
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--live", action="store_true", help="Requires explicit Provider approval")
    parser.add_argument("--gda-prompt", choices=("baseline", "revised"), default="baseline")
    parser.add_argument("--expected-runtime-sha256", help="Explicit source freeze for a later CA3 run")
    parser.add_argument("--ca3-total-calls", type=int, help="CA3 combined cap (default: 14)")
    parser.add_argument("--ca3-gda-calls", type=int, help="CA3 GDA cap (default: 8)")
    parser.add_argument("--ca3-hva-calls", type=int, help="CA3 HVA cap (default: 6)")
    parser.add_argument("--ca3-feedback-calls", type=int, help="CA3 report reserve (default: 2)")
    args = parser.parse_args()
    if args.phase != "ca2" and args.branch != "recorded":
        parser.error("--branch is only available for CA2")
    overrides = {key: value for key, value in (
        ("total", args.ca3_total_calls), ("gda", args.ca3_gda_calls), ("hva", args.ca3_hva_calls),
        ("feedback", args.ca3_feedback_calls),
    ) if value is not None}
    try:
        budget = CA3Budget(**overrides) if overrides else None
        result = asyncio.run(run(args.phase, args.branch, args.run_dir, live=args.live,
                                 ca3_budget=budget, gda_prompt=args.gda_prompt,
                                 expected_runtime_sha256=args.expected_runtime_sha256))
    except ValueError as exc:
        parser.error(str(exc))
    return 2 if (any(row.get("error") for row in result["wire"])
                 or not args.live and result["report_deliveries"] != 1) else 0


if __name__ == "__main__":
    raise SystemExit(main())
