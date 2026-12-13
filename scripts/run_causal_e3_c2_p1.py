"""Single post-REPORT GDA egress behind the unchanged P0 production harness."""
import argparse
import asyncio
import json
import os
import sqlite3
import sys
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from ipaddress import ip_address, ip_network
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from dotenv import dotenv_values

from ctbench_p1 import response
from run_causal_e3_c1_h import Block, Ledger as ResearchLedger, enc, need, private_write, scan, utc
from run_ctbench import CTBenchModel, _diagnose
from anthill.workbench.projection import material_ranges
from anthill.infrastructure.diagnosis_trace import runtime_source_identity
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench.sdk_audit import archive_sdk_http
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.structured import model_delivery

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/integration"))
import run_p3_s5_verification as s5
from test_causal_reasoning_c1_h_offline import make_fixture
from test_causal_reasoning_c2_p0 import REASONS, STATUS, ResearchHorizon, measured_actions, rib
from test_causal_reasoning_e0_worlds import CLIENT, COMMON, EDGE, GAP, MATERIAL, POOL, RIB, TABLE
from test_p3_s5_verification import working_windows

D = Decimal
URL = "https://api.deepseek.com/chat/completions"
PRICE = (D(".006"), D(".30"), D("1.20"))
HOLD = D(".3217728")
CAP = D("2.90")
PLAN = (0, 1, 2, 1, 2, 0, 2, 0, 1)
DATA = ROOT / ".anthill/causal-reasoning-e3-c2"
FREEZE = "d59f460bf97ee06e3e5915aa918a14244e91e9f157b0f4f8cd27c6da6f93804c"
MAX_INPUT, MAX_OUTPUT = 1048576, 6000
MODEL = "deepseek-flash"
PLACEHOLDER = "c2-p0-offline-placeholder"


def digest(data):
    return sha256(data).hexdigest()


def normalized(wire, case):
    """Map generated identities using their actual typed fields; compare all other bytes/values."""
    obj = json.loads(json.dumps(wire))
    for row in obj["messages"]:
        if row["role"] in {"tool", "user"}:
            row["content"] = json.loads(row["content"])
        for call in row.get("tool_calls", ()):
            call["function"]["arguments"] = json.loads(call["function"]["arguments"])
    p = obj["messages"][-1]["content"]
    replacements = {case: "<case>"}
    need(465 < p.pop("remaining_case_seconds") <= 480, "CLOCK_DRIFT")
    [hyp] = p["context_pack"]["epistemic_state"]["hypotheses"]
    replacements[hyp["ref"]] = "<h>"
    for row in p["context_pack"]["materials"]:
        need(row.pop("collected_at").endswith("Z"), "CLOCK_DRIFT")
        replacements[row["ref"]] = "<obs:" + row["command"] + ">"
    for row in material_ranges(p):
        replacements[row["source_ref"].removeprefix("receipt:")] = "<receipt:" + row["command"] + ">"
        replacements[row["evidence_ref"]] = "<span:" + row["command"] + ">"
    f = p["feedback"]
    replacements[f["assignment_ref"]] = "<assignment>"
    replacements[f["report_ref"]] = "<report>"
    serial = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    for a, b in replacements.items():
        serial = serial.replace(a, b)
    return serial


class Ledger(ResearchLedger):
    def reserve(self, case, call_id, request_sha):
        self.verify()
        need(self.pending is None, "UNSETTLED_USAGE")
        need(case not in self.retired, "RETIRED_CASE_FORBIDDEN")
        need(self.paid < 9, "TOTAL_REQUEST_LIMIT")
        need(self.counts[case] < 1, "PER_CASE_REQUEST_LIMIT")
        need(self.spent + HOLD <= CAP, "FEE_LIMIT")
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
        need(cost <= HOLD and self.spent + cost <= CAP, "FEE_BOUND_VIOLATION")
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


class Sender:
    def __init__(self, ledger, key, upstream, expected, expected_case):
        self.ledger, self.key, self.upstream = ledger, key, upstream
        self.expected = normalized(expected, expected_case)

    async def send(self, request, stage, store, directory, authority):
        try:
            self.ledger.verify()
            need(authority is not None and authority.role == "diagnosis.general"
                 and authority.invocation == "diagnosis:2" and authority.actor
                 and authority.actor.startswith("diagnosis.general:"), "NOT_POST_REPORT_GDA")
            need(str(request.url) == URL and request.method == "POST", "ENDPOINT_DRIFT")
            raw = await request.aread()
            need(len(raw) <= 60000, "REQUEST_SIZE")
            wire = json.loads(raw)
            p = json.loads(wire["messages"][-1]["content"])
            f = p["feedback"]
            with sqlite3.connect(f"file:{directory / 'state.sqlite3'}?mode=ro", uri=True) as db:
                [case] = [x[0] for x in db.execute("SELECT case_id FROM cases")]
            with store.transaction(write=False) as tx:
                events = tx.diagnosis_events(case)
            [report] = [x["payload"] for x in events if x["kind"] == "verification_report"]
            need(report["report_ref"] == f["report_ref"] and report["case_id"] == case
                 and report["conclusion"] == f["status"] and report["agent_reported"]
                 and report["native_call_id"] == "p1-6-0", "REPORT_AUTHORITY_DRIFT")
            need(normalized(wire, case) == self.expected, "FROZEN_WIRE_DRIFT")
            scan(wire, self.key)
            stage.request_index += 1
            stage.roles["gda"] += 1  # Close both model entry points before a retry can start.
            head = self.ledger.reserve(case, authority.invocation, digest(raw))
            outbound = directory / "provider"
            outbound.mkdir(mode=0o700)
            private_write(outbound / "request.json", raw)
            outbound_request = httpx.Request("POST", URL, content=raw, headers={
                "authorization": "Bearer " + self.key, "content-type": "application/json",
            })
            reply = await self.upstream(outbound_request, wire)
            body = await reply.aread()
            need(self.key.encode() not in body, "PROVIDER_SECRET_ECHO")
            private_write(outbound / "response.json", body)
            if reply.status_code != 200:
                self.ledger.append({"event": "provider_error", **head, "http_status": reply.status_code})
                raise Block("PROVIDER_HTTP_" + str(reply.status_code))
            decoded = json.loads(body)
            self.ledger.settle(decoded)
            [choice] = decoded["choices"]
            need(choice["finish_reason"] in {"tool_calls", "stop"}, "PROVIDER_FINISH_INVALID")
            need(choice["message"]["role"] == "assistant", "PROVIDER_CHOICE_INVALID")
            return reply
        except Exception as exc:
            self.ledger.reject(str(exc) if isinstance(exc, Block) else type(exc).__name__)
            raise


async def run_case(directory, slot, sender):
    # Actual C1-H captures: defer packet acquisition until HVA, without editing the materials.
    fixture = make_fixture(s5, slot)
    fixture = replace(fixture, actions=fixture.actions[:1], label="synthetic-c2-reference-v1")
    directory.mkdir(mode=0o700)
    replay = s5.StaticReplay(fixture.replies, devices=(EDGE,), unavailable_missing=True)
    env = CTBenchEnvironment(replay, command_catalog=fixture.catalog)
    store = SQLiteDomainStore(directory / "state.sqlite3")
    errors, boundaries, measured = [], [], []
    ctor, native = openai.AsyncOpenAI, CTBenchModel.propose_tools
    structured = CTBenchModel.propose

    def reference(turn, payload, menu):
        if turn == 1:
            assert rib(payload)["text"] == TABLE and not working_windows(payload, MATERIAL)
            return [("observe", {"device": EDGE, "command": MATERIAL, "purpose": "Match the return packet."})]
        assert turn == 2 and "report" in menu
        [packet] = working_windows(payload, MATERIAL)
        body = json.loads(packet["text"])
        assert body["observation_scope"] == COMMON and body["configured_nat_pool_address"] == POOL
        observation = body["observed_packet"]
        if slot == 2:
            assert observation is None
        else:
            assert {key: observation[key] for key in COMMON} == COMMON
            assert observation["lookup_destination"] == (POOL, CLIENT)[slot]
            assert observation["forwarding_result"] == ("FORWARDED", "DROPPED_NO_MATCHING_ROUTE")[slot]
        assert not any(ip_address(CLIENT) in ip_network(line.split()[1])
                       for line in TABLE.splitlines() if line.startswith("C "))
        return [("report", {
            "status": STATUS[slot], "rationale": REASONS[slot],
            "basis_refs": [rib(payload)["evidence_ref"], packet["evidence_ref"]],
            "unresolved": [GAP] if slot == 2 else [],
        })]

    class Stage(s5.S5Stage):
        def role_call_limit(self, role):
            return None

        def controlled_actions(self, role, payload, tools):
            actions = super().controlled_actions(role, payload, tools)
            assert actions is not None
            return actions

    stage = Stage(fixture, directory, 5, False, reference,
                  None)

    async def handler(request):
        try:
            assert stage.roles["gda"] < 3, "HTTP sent after observation window"
            raw = await request.aread()
            assert str(request.url) == "https://api.deepseek.com/chat/completions"
            wire = json.loads(raw)
            title = wire["messages"][0]["content"].splitlines()[0]
            if title == "# Task Interpretation":
                return httpx.Response(200, request=request, json={
                    "id": "c2-task", "object": "chat.completion", "created": 1,
                    "model": "local-c2-fixture",
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": json.dumps({"seed_hints": [EDGE]}),
                    }}],
                })
            if "General Diagnosis Agent" in title and stage.roles["gda"] == 2:
                scan(wire, PLACEHOLDER)
                measured.append(raw)
                (directory / "measured-request.bin").write_bytes(raw)
                return await sender.send(request, stage, store, directory, model_delivery.get())
            return await stage.handle_async_request(request)
        except Exception as exc:
            errors.append(exc)
            raise

    def client(**kwargs):
        kwargs["max_retries"] = 0
        return ctor(**kwargs, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False,
        ))

    async def gate(model, role, instructions, messages, tools):
        if stage.roles["gda"] >= 3:
            boundaries.append(role)
            raise ResearchHorizon(role)
        return await native(model, role, instructions, messages, tools)

    async def gate_structured(model, role, *args, **kwargs):
        if stage.roles["gda"] >= 3:
            boundaries.append(role)
            raise ResearchHorizon(role)
        return await structured(model, role, *args, **kwargs)

    config = {
        "OPENAI_API_KEY": "c2-p0-offline-placeholder", "OPENAI_BASE_URL": s5.PROVIDER,
        "ANTHILL_DEEPSEEK_THINKING": "false",
    }
    result = None
    with (patch.object(openai, "AsyncOpenAI", client),
          patch.object(CTBenchModel, "propose_tools", gate),
          patch.object(CTBenchModel, "propose", gate_structured),
          archive_sdk_http(directory, config["OPENAI_API_KEY"])):
        try:
            result = await _diagnose(SimpleNamespace(model=s5.MODEL), fixture.case, store, config, env,
                                     "case:c2-p0:", stage_transport=stage)
        except ResearchHorizon:
            pass
    if errors:
        raise errors[0]
    assert stage.paid_requests == 0 and len(measured) == 1
    with sqlite3.connect(f"file:{directory / 'state.sqlite3'}?mode=ro", uri=True) as db:
        [case_id] = [x[0] for x in db.execute("SELECT case_id FROM cases")]
        schema = db.execute("PRAGMA user_version").fetchone()[0]
    with store.transaction(write=False) as tx:
        journal, case = tx.diagnosis_events(case_id), tx.get(case_id)
    (directory / "probe.json").write_text(json.dumps({
        "case_id": case_id, "horizon": boundaries,
        "reads": replay.reads, "fixture_sha256": fixture.fingerprint(), "schema": schema,
        "runtime": runtime_source_identity(), "journal": journal, "sdk_count": stage.request_index,
        "measured_sha256": sha256(measured[0]).hexdigest() if measured else None,
        "request_bytes": len(measured[0]) if measured else None,
        "decision": None if result is None else result.diagnostic_decision, "case_status": str(case.status),
    }, default=str, indent=2))
    assert stage.roles == {"scoping": 2, "gda": 3, "hva": 2}
    assert replay.reads[:2] == [(EDGE, RIB), (EDGE, MATERIAL)]
    assert set(replay.reads) <= {(EDGE, RIB), (EDGE, MATERIAL)}
    [ack] = [x["payload"] for x in journal if x["kind"] == "model_response_acknowledged"
             and x["payload"]["invocation"] == "diagnosis:2"]
    need(ack["sdk_body_sha256"] == digest(measured[0]), "MEASURED_ACK_DRIFT")
    return {"directory": directory.name, "case_id": case_id, "horizon": boundaries,
            "decision": result.diagnostic_decision if result else None,
            "request_sha256": digest(measured[0]), "reads": replay.reads}


def frozen():
    raw = (DATA / "manifest.json").read_bytes()
    need(digest(raw) == FREEZE, "P0_MANIFEST_DRIFT")
    manifest = json.loads(raw)
    current = runtime_source_identity()
    for k in ("commit", "package_sha256"):
        need(current[k] == manifest["production"][k], "PRODUCTION_DRIFT")
    for file, expected in manifest["source_identity"].items():
        need(digest((ROOT / file).read_bytes()) == expected, "FROZEN_FILE_DRIFT:" + file)
    for name in ("baseline.diff", "dependencies.txt", "rubric.json"):
        expect_key = {"baseline.diff": "dirty_diff_sha256"}.get(name, name.split(".")[0] + "_sha256")
        need(digest((DATA / name).read_bytes()) == manifest[expect_key], "P0_ARTIFACT_DRIFT")
    return manifest


async def offline_negative(root, manifest):
    ledger = Ledger(root / "negative-budget.jsonl")
    for i in range(9):
        ledger.reserve(f"test:{i}", "diagnosis:2", "0" * 64)
        ledger.settle({"model": MODEL, "usage": {"prompt_tokens": MAX_INPUT, "completion_tokens": MAX_OUTPUT,
                                               "total_tokens": MAX_INPUT + MAX_OUTPUT}})
    need(ledger.spent == D("2.8959552"), "COST_TEST")
    try:
        ledger.reserve("tenth", "diagnosis:2", "0" * 64)
    except Block as exc:
        need(str(exc) == "TOTAL_REQUEST_LIMIT", "CAP_TEST")
    else:
        raise AssertionError("tenth not stopped")
    ledger = Ledger(root / "negative-identity.jsonl")
    ledger.reserve("once", "diagnosis:2", "0" * 64)
    try:
        ledger.settle({"model": MODEL, "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 3}})
    except Block as exc:
        need(str(exc) == "INVALID_USAGE_TOTAL", "USAGE_TEST")
    else:
        raise AssertionError("malformed usage accepted")
    need(ledger.pending is not None, "MISSING_RESERVATION")
    ledger.settle({"model": MODEL, "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
    for other, wanted in (("once", "PER_CASE_REQUEST_LIMIT"), ("another", "FEE_LIMIT")):
        if other != "once":
            ledger.spent = CAP
        try:
            ledger.reserve(other, "diagnosis:2", "0" * 64)
        except Block as exc:
            need(str(exc) == wanted, "WRONG_GATE")
        else:
            raise AssertionError("extra request accepted")
    [sample, *_] = manifest["evaluator_only"]["cases"]
    wire = json.loads((DATA / "preflight/slot-01/measured-request.bin").read_bytes())
    changed = json.loads(json.dumps(wire))
    changed["temperature"] = 1
    need(normalized(wire, sample["case_id"]) != normalized(changed, sample["case_id"]), "DRIFT_TEST")
    # Use the original P0 private SQLite authority, in query-only DomainTransaction.
    sample_dir = DATA / "preflight/slot-01"
    class ExistingReadOnly:
        def transaction(self, *, write):
            need(not write, "TEST_WRITE")
            from anthill.infrastructure.storage.sqlite_store import DomainTransaction
            from contextlib import contextmanager
            @contextmanager
            def query():
                db = sqlite3.connect(f"file:{sample_dir / 'state.sqlite3'}?mode=ro&immutable=1", uri=True)
                db.row_factory = sqlite3.Row
                try:
                    yield DomainTransaction(db)
                finally:
                    db.close()
            return query()

    # Cases that must not reach even the fake upstream.
    host = SimpleNamespace(role="diagnosis.general", invocation="diagnosis:2", actor="diagnosis.general:test")
    no_role = SimpleNamespace(role="diagnosis.verifier", invocation="diagnosis:2", actor="diagnosis.general:test")
    async def should_never_send(*args):
        raise AssertionError("NEGATIVE_CONTROL_REACHED_UPSTREAM")
    for index, (body, url, auth, expected_reason) in enumerate((
        (wire, URL, no_role, "NOT_POST_REPORT_GDA"),
        (wire, "https://example.invalid/chat/completions", host, "ENDPOINT_DRIFT"),
        (changed, URL, host, "FROZEN_WIRE_DRIFT"),
    )):
        ledger = Ledger(root / f"negative-sender-{index}.jsonl")
        sender = Sender(ledger, "offline-secret", should_never_send, wire, sample["case_id"])
        try:
            await sender.send(httpx.Request("POST", url, json=body), None, ExistingReadOnly(), sample_dir, auth)
        except Block as exc:
            need(str(exc) == expected_reason and ledger.paid == 0, "NEGATIVE_CONTROL_WRONG_GATE")
        else:
            raise AssertionError("NEGATIVE_CONTROL_PASSED")
    try:
        scan({"notes": "offline-secret"}, "offline-secret")
    except Block as exc:
        need(str(exc) == "SENSITIVE_VALUE", "SENSITIVE_CONTROL")
    else:
        raise AssertionError("SENSITIVE_CONTROL_PASSED")


async def main(out, live, price):
    need(tuple(map(D, price)) == PRICE, "PRICE_MISMATCH")
    manifest = frozen()
    if live:
        cfg = dotenv_values(ROOT / ".env")
        base = os.getenv("OPENAI_BASE_URL") or cfg.get("OPENAI_BASE_URL")
        need(base in {"https://api.deepseek.com", "https://api.deepseek.com/",
                      "https://api.deepseek.com/v1", "https://api.deepseek.com/v1/"}, "ACCOUNT_ENDPOINT_DRIFT")
        key = os.getenv("DEEPSEEK_API_KEY") or cfg.get("DEEPSEEK_API_KEY") or (
            os.getenv("OPENAI_API_KEY") or cfg.get("OPENAI_API_KEY")
        )
        need(bool(key) and "\n" not in key and "\r" not in key and key != PLACEHOLDER, "MISSING_AUTH")
    else:
        key = "offline-c2-test-only"
    out.mkdir(mode=0o700)
    ledger = Ledger(out / "ledger.jsonl")
    if not live:
        await offline_negative(out, manifest)
    else:
        qualification = json.loads((DATA / "p1-qualification" / "summary.json").read_bytes())
        need(qualification["complete"] == 9 and not qualification["live"]
             and qualification["runner_sha256"] == digest(Path(__file__).read_bytes()), "PREFLIGHT_REQUIRED")
    rows = []
    provider = None
    if live:
        provider = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                                    follow_redirects=False, trust_env=False, timeout=60)
    try:
        for i, slot in enumerate(PLAN, 1):
            async def upstream(request, wire):
                if provider is not None:
                    return await provider.send(request)
                p = json.loads(wire["messages"][-1]["content"])
                actions = measured_actions(p, slot, ("revision", "state", "batch")[slot])
                reply = response(request, actions, 7).json()
                reply.update(model=MODEL, usage={
                    "prompt_tokens": 14000, "completion_tokens": 200, "total_tokens": 14200,
                })
                return httpx.Response(200, request=request, json=reply)
            ref = manifest["evaluator_only"]["cases"][i - 1]
            need(ref["slot"] == slot, "SLOT_DRIFT")
            raw = (DATA / "preflight" / f"slot-{i:02d}" / "measured-request.bin").read_bytes()
            need(digest(raw) == ref["measured_sha256"], "P0_RAW_DRIFT")
            directory = out / f"slot-{i:02d}"
            sender = Sender(ledger, key, upstream, json.loads(raw), ref["case_id"])
            try:
                rec = await run_case(directory, slot, sender)
            except Exception as exc:
                if ledger.stopped is None:
                    ledger.reject(str(exc) if isinstance(exc, Block) else type(exc).__name__)
                print(f"STOP slot {i}: {ledger.stopped}", flush=True)
                break
            rows.append(rec)
            print(f"slot {i}: archived (decision={rec['decision']})", flush=True)
    finally:
        if provider is not None:
            await provider.aclose()
        private_write(out / "summary.json", enc({
            "live": live, "complete": len(rows), "attempts": ledger.paid, "spent_uncached_usd": str(ledger.spent),
            "unsettled": ledger.pending is not None, "stop": ledger.stopped,
            "runner_sha256": digest(Path(__file__).read_bytes()), "cases": rows,
        }))
    need(len(rows) == 9, "INCOMPLETE_C2_RUN")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("offline", "authorized-live"), required=True)
    parser.add_argument("--verified-price", nargs=3, required=True, metavar=("HIT", "MISS", "OUTPUT"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    # No default to live; each live approval has its own exclusive artifact directory.
    if args.mode == "authorized-live":
        need(args.out.resolve() == DATA / "p1-authorized", "BAD_LIVE_DESTINATION")
    asyncio.run(main(args.out, args.mode == "authorized-live", args.verified_price))
