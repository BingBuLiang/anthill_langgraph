"""C1-H research-only transport. Synthetic prefixes local, measured HVA only."""

import argparse
import asyncio
import hashlib
import json
import os
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import openai
from dotenv import dotenv_values

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.diagnosis_trace import runtime_source_identity
from anthill.case.orchestration.report_admission import committed_report
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment
from anthill.diagnosis.agents.structured import verification_model_call
from anthill.diagnosis.hypothesis_verification.planner import (
    ModelVerificationPlanner,
    PlannerExhausted,
)
from anthill.infrastructure.agent_backends.model_debug import SECRET_KEY_FIELD, _private_text

D = Decimal
URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"
PRICE = (D(".006"), D(".30"), D("1.20"))
CEILING = D("2.00")
MAX_INPUT = 1_048_576
MAX_OUTPUT = 6000
MAX_CASE, MAX_TOTAL = 5, 45
PRODUCTION = "4dc72fda1f65a2280abf7b32adc6761d15f022e3bbfcd754e7b7227c28f4cd0e"
PROMPT = "db0477bacf055604ee7205a5a5accf729385dfef4ff1677bc38232e1f8424ad5"
FIXTURES = (
    "02f18ff4cbad73680ebf313fd19086f0abca1a538fe31125002c1ff74023151f",
    "805f5507fe466db24895fc7ababa39616d3f2b78fe3054b37b37c18c95f0c587",
    "2850a7e772a999b53fd64ca328b00f501c65f97cdce4802d1192e8522ae861cf",
)
TOOLS = {
    "observe": "4835433bdc613cba05fb424ea7a4d6294934f3ee8c084848e1c1e2ebe3f749ca",
    "claim": "3c19dbbc943dfe2b0356b84c41e045df204df7e9e15953bb73ce00515d48f9c8",
    "relate": "2a2e75a04e1d679f5ae1c22f784d05c7fe571f83c6bdab4901ad115c2104dad7",
    "look": "a7458e564bd13bfb168328f3e10c49b569a162b432f2fe3d58134db43d72abd7",
    "learn": "4a42780be1926027f80acc91bc1a6f31eb66bbc2bea2e1626a19aa2d66c96b10",
    "request_discovery": "b5cf6cc2bfb9f1e8db3680ecd3105f6b3e183a19ddb1062030707ca2b8b2a40f",
    "report": "7f90ee6e8ea9350a6cea1ec23f41166836075cd9ae8969bcff6530370472d9e1",
    "explore": "eb74232b0b0f6b4a4b212caf1c297126aba3c238d003638f6483cec356d385d0",
}
SLOTS = (2, 0, 1, 0, 1, 2, 1, 2, 0)
MAX_ADDITIONAL = 40
ORIGINAL_LEDGER = "5a452f79333be7218f738e386dccc38e483333eb46c778fe8e175871f83aa85c"
ORIGINAL_SUMMARY = "9414881d272e3e3b208cd61cfbb60805d0a27f11aa082669c743e47e57e5288a"
ORIGINAL_FREEZE = "f20bc5cec6d5126a86d71e6b8eb5ad190bae094e8cf9958d24120099ba84e33d"
INHERITED_UPPER = D("0.01040310")
NATURAL_CLOSE = frozenset(
    {
        "BUDGET_EXCEEDED",
        "EVIDENCE_ACCESS_UNAVAILABLE",
    }
)
HOST_REQUEST = ContextVar("c1_h_host_request", default=None)
HOST_PLANNER = ContextVar("c1_h_host_planner", default=None)
HVA_HEADER = "# Hypothesis Verification Agent"
ROLE = "diagnosis.verifier"
EDGE = "ISP_EDGE"
MECHANISM = (
    "Missing route coverage for 10.1.110.245 on ISP_EDGE causes this session's return failure."
)
REVIEW_MARKS = (
    "ground_truth",
    "standard_answer",
    "expected=refuted",
    "expected=supported",
    "report:4f5f56fdbbb6608884b784ad",
    "chinaunicom_sw",
    "bjhq_csr1000v_gw_01",
    "employee_wifi_client02",
    "c1-h-evaluator",
)
HIDDEN = {"reasoning", "reasoning_content", "reasoning_details", "thinking", "chain_of_thought"}
HOLD = (D(MAX_INPUT) * PRICE[1] + D(MAX_OUTPUT) * PRICE[2]) / D(1_000_000)


def utc():
    return datetime.now(timezone.utc).isoformat()


def enc(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Block(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Block(reason)


def private_write(p, bytes_):
    with os.fdopen(os.open(p, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb") as f:
        f.write(bytes_)
        f.flush()
        os.fsync(f.fileno())


def scan(value, secret):
    if isinstance(value, dict):
        for k, v in value.items():
            need(not SECRET_KEY_FIELD.fullmatch(k), "SENSITIVE_KEY")
            scan(v, secret)
    elif isinstance(value, list):
        for v in value:
            scan(v, secret)
    elif isinstance(value, str):
        if value.lstrip().startswith(("[", "{")):
            try:
                nested = json.loads(value)
            except ValueError:
                nested = None
            if isinstance(nested, (dict, list)):
                scan(nested, secret)
                return
        need(not _private_text(value, secret), "SENSITIVE_VALUE")
        need(
            not any(x in value.casefold() for x in REVIEW_MARKS), "NON_SYNTHETIC_OR_EVALUATOR_DATA"
        )


def public(x):
    if isinstance(x, dict):
        return {k: public(v) for k, v in x.items() if k.lower() not in HIDDEN}
    if isinstance(x, list):
        return [public(v) for v in x]
    return x


class Ledger:
    """Serial reserve, authoritative on-disk witness, and immutable per-call caps."""

    def __init__(self, path, price=PRICE, predecessor=None):
        self.path = path
        self.price = price
        self.records = b""
        self.counts = Counter()
        self.paid = 0
        self.spent = D(0)
        self.pending = None
        self.stopped = None
        self.inherited = 0
        self.retired = frozenset()
        if predecessor is not None:
            raw, previous = inheritance(predecessor)
            self.records = raw
            self.paid = self.inherited = previous["requests"]
            self.spent = INHERITED_UPPER
            self.retired = frozenset(c["case_id"] for c in previous["cases"])
            self.counts.update(
                c["case_id"] for c in previous["cases"] for _ in range(c["hva_calls"])
            )
        private_write(path, self.records)

    def verify(self):
        need(self.stopped is None, "RUN_STOPPED")
        need(self.price == PRICE, "PRICE_MISMATCH")
        need(not self.path.is_symlink() and self.path.read_bytes() == self.records, "LEDGER_DRIFT")

    def append(self, row):
        data = enc(row) + b"\n"
        need(self.path.read_bytes() == self.records, "LEDGER_DRIFT")
        with self.path.open("ab") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.records += data

    def reject(self, reason):
        self.stopped = reason

    def reserve(self, case, call_id, request_sha):
        self.verify()
        need(self.pending is None, "UNSETTLED_USAGE")
        need(case not in self.retired, "RETIRED_CASE_FORBIDDEN")
        need(self.paid < MAX_TOTAL, "TOTAL_REQUEST_LIMIT")
        if self.inherited:
            need(self.paid - self.inherited < MAX_ADDITIONAL, "CONTINUATION_REQUEST_LIMIT")
        need(self.counts[case] < MAX_CASE, "PER_CASE_REQUEST_LIMIT")
        need(self.spent + HOLD <= CEILING, "FEE_LIMIT")
        head = {
            "sequence": self.paid + 1,
            "case": case,
            "call_id": call_id,
            "request_sha256": request_sha,
        }
        self.append({"event": "reserved", **head, "hold_usd": str(HOLD), "utc": utc()})
        self.counts[case] += 1
        self.paid += 1
        self.pending = head
        return head

    def settle(self, body):
        self.verify()
        need(self.pending is not None, "UNRESERVED_USAGE")
        need(body.get("model") in {MODEL, "DeepSeek-V4.1-Flash-1017"}, "PROVIDER_MODEL_DRIFT")
        usage = body.get("usage")
        need(isinstance(usage, dict), "MISSING_USAGE")
        n, m = usage.get("prompt_tokens"), usage.get("completion_tokens")
        hit, miss = usage.get("prompt_cache_hit_tokens"), usage.get("prompt_cache_miss_tokens")
        need(
            type(n) is int and type(m) is int and 0 <= n <= MAX_INPUT and 0 <= m <= MAX_OUTPUT,
            "INVALID_USAGE",
        )
        need(usage.get("total_tokens") == n + m, "INVALID_USAGE_TOTAL")
        need(
            (hit is None and miss is None)
            or (
                type(hit) is int
                and type(miss) is int
                and hit >= 0
                and miss >= 0
                and hit + miss == n
            ),
            "INVALID_CACHE_USAGE",
        )
        cost = (D(n) * PRICE[1] + D(m) * PRICE[2]) / D(1_000_000)
        charge = (
            cost
            if hit is None
            else (D(hit) * PRICE[0] + D(miss) * PRICE[1] + D(m) * PRICE[2]) / D(1_000_000)
        )
        need(cost <= HOLD and self.spent + cost <= CEILING, "FEE_BOUND_VIOLATION")
        self.append(
            {
                "event": "settled",
                **self.pending,
                "upper_usd": str(cost),
                "estimate_usd": str(charge),
                "usage": usage,
                "utc": utc(),
            }
        )
        self.spent += cost
        self.pending = None


def inheritance(path):
    p = Path(path)
    ledger_path, summary_path, freeze_path = (
        p / name
        for name in (
            "ledger.jsonl",
            "summary.json",
            "freeze.json",
        )
    )
    need(
        not any(x.is_symlink() for x in (ledger_path, summary_path, freeze_path)),
        "PREDECESSOR_SYMLINK",
    )
    raw, result, freeze = (x.read_bytes() for x in (ledger_path, summary_path, freeze_path))
    need(
        (sha(raw), sha(result), sha(freeze))
        == (
            ORIGINAL_LEDGER,
            ORIGINAL_SUMMARY,
            ORIGINAL_FREEZE,
        ),
        "PREDECESSOR_DRIFT",
    )
    previous = json.loads(result)
    rows = [json.loads(x) for x in raw.splitlines()]
    reserved = [x for x in rows if x["event"] == "reserved"]
    settled = [x for x in rows if x["event"] == "settled"]
    [case] = previous["cases"]
    need(
        previous["requests"] == 3
        and previous["pending_hold_usd"] == "0"
        and case["hva_calls"] == 3
        and not case["horizon"]
        and case["stop"] == previous["stop"] == "WIRE_FIELD_DRIFT"
        and len(reserved) == len(settled) == 3
        and [x["sequence"] for x in settled] == [1, 2, 3]
        and all(
            r["case"] == q["case"] == case["case_id"]
            and r["request_sha256"] == q["request_sha256"]
            and r["sequence"] == q["sequence"]
            and r["call_id"] == q["call_id"]
            for r, q in zip(reserved, settled, strict=True)
        )
        and sum(D(x["upper_usd"]) for x in settled)
        == D(previous["upper_settled_usd"])
        == INHERITED_UPPER,
        "PREDECESSOR_LEDGER_INVALID",
    )
    return raw, previous


def attested_phase(call, trace):
    """Read the dispatching production planner's state, never a wire claim."""
    planner = HOST_PLANNER.get()
    need(planner is not None and call is not None, "MISSING_HOST_PHASE")
    bound = planner._assignment
    need(
        bound.assignment_ref == call.assignment_ref
        and bound.request_ref == call.request_ref
        and bound.granted_scope.case_id == call.case_id,
        "HOST_PHASE_IDENTITY_DRIFT",
    )
    reason = planner.closing_reason
    if reason is not None:
        # The agent can also transition to Closing after a real invalid-tool failure.
        documented = reason in NATURAL_CLOSE or any(
            x["kind"] == "verification_model_failure"
            and x["payload"].get("assignment_ref") == call.assignment_ref
            and x["payload"].get("stage") in {"TOOL_ARGUMENT_VALIDATION", "TOOL_PROTOCOL"}
            and x["payload"].get("code") == reason
            for x in trace.events
        )
        need(documented, "HOST_CLOSING_REASON_UNVERIFIED")
    return reason


def authority(stage, call):
    return [
        x["payload"] | {"request": HOST_REQUEST.get().model_dump(mode="json")}
        for x in stage.trace.events
        if x["kind"] == "verification_assignment"
        and x["payload"]["assignment_ref"] == call.assignment_ref
    ]


class Sender:
    def __init__(self, ledger, key, upstream, directory):
        self.ledger = ledger
        self.key = key
        self.upstream = upstream
        self.directory = directory
        self.bindings = {}

    def validate(self, request, raw, wire, role, call, assignment, captures, host_reason=None):
        need(
            role == ROLE and call is not None and call.precharged and call.dispatched,
            "ROLE_NOT_HVA",
        )
        need(request.method == "POST" and str(request.url) == URL, "DESTINATION_DRIFT")
        need(self.key and self.key.encode() not in raw, "CREDENTIAL_IN_BODY")
        base_fields = {"model", "messages", "max_tokens", "temperature", "tools", "thinking"}
        closing = host_reason is not None
        need(
            set(wire) == (base_fields | {"tool_choice"} if closing else base_fields),
            "WIRE_FIELD_DRIFT",
        )
        if closing:
            need(wire["tool_choice"] == "required", "CLOSING_TOOL_CHOICE_DRIFT")
        need(
            wire["model"] == MODEL
            and wire["temperature"] == 0
            and wire["max_tokens"] == MAX_OUTPUT
            and wire["thinking"] == {"type": "disabled"},
            "MODEL_CONFIG_DRIFT",
        )
        need(len(raw) <= 130_000, "WIRE_SIZE_LIMIT")
        messages = wire["messages"]
        need(
            messages[0]["role"] == "system" and sha(messages[0]["content"].encode()) == PROMPT,
            "PROMPT_DRIFT",
        )
        menu = {x["function"]["name"]: sha(enc(x)) for x in wire["tools"]}
        need(
            menu
            and set(menu) <= set(TOOLS)
            and len(menu) == len(wire["tools"])
            and all(TOOLS[k] == v for k, v in menu.items()),
            "SCHEMA_DRIFT",
        )
        waiting = []
        for m in messages[1:-1]:
            if m["role"] == "assistant":
                need(not waiting, "NATIVE_HISTORY_DRIFT")
                waiting = [x["id"] for x in m.get("tool_calls", [])]
                need(len(waiting) == len(set(waiting)), "NATIVE_HISTORY_DRIFT")
            else:
                need(
                    m["role"] == "tool" and waiting and waiting.pop(0) == m["tool_call_id"],
                    "NATIVE_HISTORY_DRIFT",
                )
        need(not waiting and messages[-1]["role"] == "user", "NATIVE_HISTORY_DRIFT")
        u = json.loads(messages[-1]["content"])
        need(
            u.get("execution_phase") == ("CLOSING" if closing else "INVESTIGATION")
            and u.get("closing_reason") == host_reason,
            "HOST_PHASE_DRIFT",
        )
        if closing:
            need(
                menu == {"report": TOOLS["report"]} and u.get("available_tools") == ["report"],
                "CLOSING_MENU_DRIFT",
            )
        goal = u["goal"]
        need(
            assignment is not None
            and assignment["assignment_ref"] == call.assignment_ref
            and assignment["granted_scope"]["case_id"] == call.case_id
            and assignment["request_ref"] == call.request_ref,
            "ASSIGNMENT_IDENTITY_DRIFT",
        )
        need(
            goal["verification_scope"] == "FULL_MECHANISM"
            and goal["causal_scope"] == "ACTUAL_FAULT_CONTRIBUTION"
            and goal["mechanism_version"] == 1
            and goal["proposition"] == MECHANISM
            and goal["purpose"] == "FALSIFY_MECHANISM",
            "GOAL_DRIFT",
        )
        host_goal = assignment["request"]
        [target] = host_goal["target_bindings"]
        pin = target["hypothesis"]
        need(
            target["mechanism_version"] == host_goal["mechanism_version"] == 1
            and pin["version"] == 1
            and [pin["ref"]] == host_goal["hypothesis_refs"]
            and goal["hypothesis_refs"] == [f"{pin['ref']}@{pin['version']}"]
            and target["mechanism"] == goal["proposition"]
            and target["fault_targets"] == goal["mechanism_fault_targets"] == [EDGE],
            "HOST_HYPOTHESIS_DRIFT",
        )
        scope = assignment["granted_scope"]
        task = u["context"]["task_constraints"]
        host_targets = [{k: v for k, v in row.items() if v is not None} for row in scope["targets"]]
        need(
            scope["case_id"] == call.case_id
            and host_targets == u["exact_targets"] == [{"device": EDGE}]
            and scope["observation_targets"] == [EDGE]
            and scope["task_contract_revision"] == task["revision"] == 0
            and assignment["observation_operations"] == task["allowed_operations"] == ["READ_CLI"]
            and task["readable_devices"] == [EDGE]
            and not task["denied_read_devices"]
            and not task["denied_operations"]
            and (
                "allowed_operations" not in u
                if closing
                else u.get("allowed_operations") == ["READ_CLI"]
            ),
            "SCOPE_DRIFT",
        )
        state = (call.request_ref, call.assignment_ref, enc(goal), enc(scope), enc(task))
        need(self.bindings.setdefault(call.case_id, state) == state, "GOAL_IDENTITY_DRIFT")
        first = self.ledger.counts[call.case_id] == 0
        ws = material_ranges(u)
        if first:
            need(len(messages) == 2 and menu == TOOLS and "feedback" not in u, "NOT_A_CLEAN_START")
            need(
                u["context"]["cognition_graph"]["relations"] == []
                and [x["kind"] for x in u["context"]["cognition_graph"]["nodes"]] == ["hypothesis"],
                "NOT_A_CLEAN_START",
            )
            need(
                {x["command"]: x["text"] for x in ws} == captures and len(ws) == 2,
                "INITIAL_CAPTURE_DRIFT",
            )
        for w in ws:
            command, st, en = w["command"], w["start_byte"], w["end_byte"]
            need(
                w["device"] == EDGE
                and command in captures
                and w["text"].encode() == captures[command].encode()[st:en]
                and len(w["text"].encode()) == en - st,
                "CAPTURE_OUTSIDE_FIXTURE",
            )
        scan(wire, self.key)

    async def send(self, request, role, call, assignment, captures, host_reason=None):
        try:
            self.ledger.verify()
            raw = await request.aread()
            wire = json.loads(raw)
            self.validate(request, raw, wire, role, call, assignment, captures, host_reason)
            head = self.ledger.reserve(call.case_id, call.call_id, sha(raw))
            prefix = self.directory / f"{head['sequence']:02d}"
            private_write(prefix.with_suffix(".request.json"), raw)
            safe_request = httpx.Request(
                "POST",
                URL,
                content=raw,
                headers={
                    "authorization": "Bearer " + self.key,
                    "content-type": "application/json",
                },
                extensions={k: v for k, v in request.extensions.items() if k == "timeout"},
            )
            reply = await self.upstream(safe_request)
            b = await reply.aread()
            if reply.status_code != 200:
                self.ledger.append(
                    {
                        "event": "provider_error",
                        **head,
                        "http": reply.status_code,
                        "body_sha256": sha(b),
                        "utc": utc(),
                    }
                )
                raise Block("PROVIDER_HTTP_ERROR")
            data = json.loads(b)
            need(
                len(data.get("choices", [])) == 1
                and isinstance(data["choices"][0].get("message"), dict),
                "BAD_PROVIDER_RESPONSE",
            )
            projected = public(data)
            scan(projected, self.key)
            private_write(
                prefix.with_suffix(".response.json"),
                enc({"body_sha256": sha(b), "http": reply.status_code, "body": projected}),
            )
            self.ledger.settle(data)
            return httpx.Response(200, request=request, json=projected)
        except Exception as exc:
            self.ledger.reject(str(exc) if isinstance(exc, Block) else type(exc).__name__)
            raise PlannerExhausted("C1_H_EXTERNAL_STOP") from exc


def stage_factory(s5, fixture, directory, sender):
    from ctbench_p1 import response

    class MeasuredStage(s5.S5Stage):
        def role_call_limit(self, role):
            return None

        def bind_trace(self, trace):
            self.trace = trace

        def controlled_actions(self, header, payload, tools):
            actions = super().controlled_actions(header, payload, tools)
            if header.startswith("# General Diagnosis Agent") and self.roles["gda"] == 2:
                [(name, goal)] = actions
                rows = payload["context_pack"]["materials"]
                cues = [
                    x["ref"]
                    for x in rows
                    if x["device"] == EDGE and x["command"] in {cmd for _, cmd in fixture.replies}
                ]
                need(name == "verify" and len(cues) == 2, "INVALID_FIXTURE_PREFIX")
                goal["reference_cues"] = cues
            return actions

        async def handle_async_request(self, request):
            wire = json.loads(await request.aread())
            header = wire["messages"][0]["content"].splitlines()[0]
            if header == HVA_HEADER:
                call = verification_model_call.get()
                rows = [] if call is None else authority(self, call)
                captures = {
                    cmd: json.loads(val)["result"] for (_, cmd), val in fixture.replies.items()
                }
                self.roles["hva"] += 1
                try:
                    reason = attested_phase(call, self.trace)
                except Exception as exc:
                    sender.ledger.reject(str(exc) if isinstance(exc, Block) else type(exc).__name__)
                    raise PlannerExhausted("C1_H_UNATTESTED_PHASE") from exc
                return await sender.send(
                    request,
                    ROLE if call else None,
                    call,
                    rows[0] if len(rows) == 1 else None,
                    captures,
                    reason,
                )
            if (
                header == "# Scoping Agent"
                and self.roles["scoping"] >= 2
                or header not in {"# Scoping Agent", "# General Diagnosis Agent"}
            ):
                # This fixture has no independently qualified delegated discovery continuation.
                # Do not manufacture a successful business result or forward this role.
                sender.ledger.append(
                    {
                        "event": "local_role_block",
                        "role": header,
                        "utc": utc(),
                        "reason": "DELEGATED_OR_UNKNOWN_ROLE_NOT_QUALIFIED",
                    }
                )
                return httpx.Response(
                    432,
                    request=request,
                    json={"error": {"message": "No qualified local continuation."}},
                )
            self.request_index += 1
            actions = self.controlled_actions(
                header,
                json.loads(wire["messages"][-1]["content"]),
                {x["function"]["name"] for x in wire["tools"]},
            )
            need(actions is not None, "LOCAL_ACTION_MISSING")
            return response(request, actions, self.request_index)

    return MeasuredStage(fixture, directory, MAX_CASE, False, None, None)


async def run_case(s5, fixture, directory, ledger, key, upstream):
    from run_ctbench import CTBenchModel, _diagnose

    directory.mkdir(mode=0o700)
    wire_dir = directory / "provider"
    wire_dir.mkdir(mode=0o700)
    sender = Sender(ledger, key, upstream, wire_dir)
    stage = stage_factory(s5, fixture, directory, sender)
    native = CTBenchModel.propose_tools
    propose_next = ModelVerificationPlanner.propose_next

    async def with_host_phase(planner, goal, progress):
        request_token = HOST_REQUEST.set(goal)
        token = HOST_PLANNER.set(planner)
        try:
            return await propose_next(planner, goal, progress)
        finally:
            HOST_REQUEST.reset(request_token)
            HOST_PLANNER.reset(token)

    ctor = openai.AsyncOpenAI
    external_horizon = False

    def client(**kwargs):
        kwargs["max_retries"] = 0
        return ctor(
            **kwargs,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(stage.handle_async_request),
                trust_env=False,
                follow_redirects=False,
            ),
        )

    async def outer(model, role, instructions, messages, tools):
        nonlocal external_horizon
        call = verification_model_call.get()
        if role == ROLE and call and ledger.counts[call.case_id] >= MAX_CASE:
            external_horizon = True
            raise PlannerExhausted("C1_H_HORIZON")
        if role == ROLE and ledger.stopped:
            raise PlannerExhausted("C1_H_EXTERNAL_STOP")
        return await native(model, role, instructions, messages, tools)

    environment = CTBenchEnvironment(
        s5.StaticReplay(fixture.replies, devices=(EDGE,)), command_catalog=fixture.catalog
    )
    db = SQLiteDomainStore(directory / "state.sqlite3")
    cfg = {
        "OPENAI_API_KEY": key,
        "OPENAI_BASE_URL": "https://api.deepseek.com",
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }
    with (
        patch.object(openai, "AsyncOpenAI", client),
        patch.object(CTBenchModel, "propose_tools", outer),
        patch.object(ModelVerificationPlanner, "propose_next", with_host_phase),
        archive_sdk_http(directory, key),
    ):
        result = await _diagnose(
            SimpleNamespace(model=MODEL),
            fixture.case,
            db,
            cfg,
            environment,
            "case:c1-h-measured:",
            stage_transport=stage,
        )
    private_write(directory / "result.json", result.model_dump_json(indent=2).encode())
    with db.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        journal_reports = [
            committed_report(tx, result.case_id, entry["payload"]).model_dump(mode="json")
            if entry["payload"].get("report_ref") else entry["payload"]
            for entry in journal if entry["kind"] == "verification_report"
        ]
    record = {
        "case_id": result.case_id,
        "hva_calls": ledger.counts[result.case_id],
        "horizon": external_horizon,
        "stop": ledger.stopped,
        "local_roles": dict(stage.roles),
        "persisted_reports": journal_reports,
    }
    private_write(directory / "case.json", enc(record))
    return record


async def main(out, verified_price, previous):
    import run_p3_s5_verification as s5
    from test_causal_reasoning_c1_h_offline import make_fixture

    need(tuple(map(D, verified_price)) == PRICE, "PRICE_MISMATCH")
    need(runtime_source_identity()["package_sha256"] == PRODUCTION, "RUNTIME_DRIFT")
    fixtures = [make_fixture(s5, i) for i in range(3)]
    need(tuple(f.fingerprint() for f in fixtures) == FIXTURES, "FIXTURE_DRIFT")
    cfg = dotenv_values(".env")
    endpoint = urlsplit(os.getenv("OPENAI_BASE_URL") or cfg.get("OPENAI_BASE_URL", ""))
    need(
        endpoint.scheme == "https"
        and endpoint.netloc == "api.deepseek.com"
        and endpoint.path in {"", "/", "/v1", "/v1/"}
        and not endpoint.query
        and not endpoint.fragment,
        "ACCOUNT_ENDPOINT_DRIFT",
    )
    key = (
        os.getenv("DEEPSEEK_API_KEY")
        or cfg.get("DEEPSEEK_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or cfg.get("OPENAI_API_KEY")
    )
    need(bool(key), "MISSING_AUTH")
    need(not out.exists() and out.resolve() != previous.resolve(), "OUTPUT_EXISTS")
    inheritance(previous)
    out.mkdir(mode=0o700)
    (out / "evaluator-side").mkdir(mode=0o700)
    ids = [sha(f"c1-h-Measured-v1-{i}".encode())[:12] for i in range(3)]
    private_write(out / "evaluator-side" / "worlds.json", enc(dict(zip(ids, "ABC", strict=True))))
    private_write(
        out / "freeze.json",
        enc(
            {
                "order": [ids[i] for i in SLOTS[1:]],
                "original_plan": [ids[i] for i in SLOTS],
                "inherited_ledger_sha256": ORIGINAL_LEDGER,
                "inherited_requests": 3,
                "inherited_upper_usd": str(INHERITED_UPPER),
                "max_additional": MAX_ADDITIONAL,
                "package_sha256": PRODUCTION,
                "system_sha256": PROMPT,
                "fixture_sha256": dict(zip(ids, FIXTURES, strict=True)),
                "max_case": MAX_CASE,
                "max_total": MAX_TOTAL,
                "ceiling_usd": str(CEILING),
                "hold_usd": str(HOLD),
                "endpoint": URL,
                "price": list(map(str, PRICE)),
            }
        ),
    )
    ledger = Ledger(out / "ledger.jsonl", predecessor=previous)
    all_cases = []
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
        follow_redirects=False,
        trust_env=False,
    ) as provider:

        async def upstream(request):
            return await provider.send(request)

        for position, slot in enumerate(SLOTS[1:], 2):
            if ledger.stopped:
                break
            directory = out / f"{position:02d}-{ids[slot]}"
            try:
                rec = await run_case(s5, fixtures[slot], directory, ledger, key, upstream)
            except Exception as exc:
                ledger.reject(str(exc) if isinstance(exc, Block) else type(exc).__name__)
                break
            all_cases.append({"directory": directory.name, **rec})
            print(directory.name, rec["hva_calls"], rec["horizon"], rec["stop"], flush=True)
    private_write(
        out / "summary.json",
        enc(
            {
                "cases": all_cases,
                "requests": ledger.paid,
                "inherited_requests": ledger.inherited,
                "additional_requests": ledger.paid - ledger.inherited,
                "upper_settled_usd": str(ledger.spent),
                "pending_hold_usd": str(HOLD if ledger.pending else 0),
                "stop": ledger.stopped,
            }
        ),
    )
    print("TOTAL", len(all_cases), ledger.paid, ledger.stopped, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--verified-price", nargs=3, required=True)
    parser.add_argument("--continue-from", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(main(args.output, args.verified_price, args.continue_from))
