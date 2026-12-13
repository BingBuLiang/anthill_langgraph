"""C1-H negative egress controls. No real upstream is installed in these tests."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import run_causal_e3_c1_h as historical_runner
from ctbench_p1 import response
from run_causal_e3_c1_h import (
    CEILING,
    HOLD,
    HOST_PLANNER,
    INHERITED_UPPER,
    MAX_CASE,
    MAX_INPUT,
    MAX_OUTPUT,
    MAX_TOTAL,
    ORIGINAL_LEDGER,
    PRICE,
    ROLE,
    URL,
    Ledger,
    Sender,
    attested_phase,
    enc,
    run_case,
    sha,
    stage_factory,
)
from test_causal_reasoning_c1_h_offline import current_protocol_fixture, make_fixture
from test_p3_s5_verification import s5 as s5

from anthill.workbench.projection import material_ranges
from anthill.agents.hypothesis_verification.planner import PlannerExhausted


def packet(n=1000, m=30):
    return {
        "id": "mock-guard",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Synthetic guard response."},
            }
        ],
        "usage": {
            "prompt_tokens": n,
            "completion_tokens": m,
            "total_tokens": n + m,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": n,
        },
    }


def project_fixture(body, user):
    from anthill.workbench.projection import project_request

    view = user["context"]
    rows = {row["observation_id"]: row for row in view.get("observation_summary", ())}
    for locator in view.pop("evidence_catalog", ()):
        if locator["content_kind"] == "RAW_CAPTURE":
            rows.setdefault(locator["observation_id"], {}).update(locator)
    user.pop("executable_read_targets", None)
    return json.loads(project_request(body["messages"], user)[-1]["content"])


def request(case, *, mutate=None, url=URL):
    root = Path(".anthill/ctbench/causal-reasoning-e0-20261210/worlds-reviewed/model-side")
    body = json.loads((root / "2bf95fc42523-c1.json").read_bytes())
    body["messages"] = [body["messages"][0], body["messages"][-1]]
    user = json.loads(body["messages"][-1]["content"])
    call = SimpleNamespace(
        case_id=case,
        request_ref=case + ":goal",
        assignment_ref=case + ":a",
        call_id="call",
        precharged=True,
        dispatched=True,
    )
    [version_ref] = user["goal"]["hypothesis_refs"]
    href, version = version_ref.rsplit("@", 1)
    assignment = {
        "assignment_ref": call.assignment_ref,
        "request_ref": call.request_ref,
        "request": {
            "case_id": call.case_id,
            "request_ref": call.request_ref,
            "mechanism_version": 1,
            "hypothesis_refs": [href],
            "target_bindings": [
                {
                    "hypothesis": {"ref": href, "version": int(version)},
                    "mechanism_version": 1,
                    "mechanism": user["goal"]["proposition"],
                    "fault_targets": ["ISP_EDGE"],
                }
            ],
        },
        "granted_scope": {
            "case_id": call.case_id,
            "targets": [{"device": "ISP_EDGE"}],
            "observation_targets": ["ISP_EDGE"],
            "task_contract_revision": 0,
        },
        "observation_operations": ["READ_CLI"],
    }
    captures = {x["command"]: x["text"] for x in user["evidence_working_set"]}
    user = project_fixture(body, user)
    if mutate:
        mutate(body, user, call, assignment)
    body["messages"][-1]["content"] = json.dumps(user, separators=(",", ":"))
    return (httpx.Request("POST", url, content=enc(body)), call, assignment, captures)


@pytest.fixture
def guarded(tmp_path):
    ledger = Ledger(tmp_path / "ledger")
    seen = []
    packets = []

    async def upstream(req):
        seen.append(req)
        b = packets.pop(0) if packets else packet()
        return httpx.Response(200, request=req, json=b)

    return (
        ledger,
        Sender(ledger, "sk-guardtest-credential987654321", upstream, tmp_path),
        seen,
        packets,
    )


async def send(sender, case, role=ROLE, **kwargs):
    req, call, assignment, captures = request(case, **kwargs)
    return await sender.send(req, role, call, assignment, captures)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "allowed", "error"),
    [
        ("single", MAX_CASE, "PER_CASE_REQUEST_LIMIT"),
        ("total", MAX_TOTAL, "TOTAL_REQUEST_LIMIT"),
    ],
)
async def test_never_forwards_beyond_request_caps(guarded, scope, allowed, error):
    ledger, sender, seen, _ = guarded
    for i in range(allowed):
        key = "case-same" if scope == "single" else f"case-{i // MAX_CASE}"
        assert (await send(sender, key)).status_code == 200
    denied_case = "case-same" if scope == "single" else "case-new"
    with pytest.raises(PlannerExhausted):
        await send(sender, denied_case)
    assert len(seen) == allowed and ledger.paid == allowed and ledger.stopped == error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role", ["diagnosis.scoping", "diagnosis.general", "scoping.delegated", None]
)
async def test_no_non_hva_upstream(guarded, role):
    ledger, sender, seen, _ = guarded
    with pytest.raises(PlannerExhausted):
        await send(sender, "case", role=role)
    assert not seen and not ledger.paid and ledger.stopped == "ROLE_NOT_HVA"


@pytest.mark.asyncio
async def test_cumulative_fee_is_reserved_before_seventh_worst_case(guarded):
    ledger, sender, seen, packets = guarded
    packets.extend([packet(MAX_INPUT, MAX_OUTPUT)] * 6)
    for i in range(6):
        await send(sender, f"case-{i}")
    assert ledger.spent == 6 * HOLD <= CEILING
    with pytest.raises(PlannerExhausted):
        await send(sender, "later")
    assert len(seen) == 6 and ledger.stopped == "FEE_LIMIT"


@pytest.mark.asyncio
@pytest.mark.parametrize("anomaly", ["price", "ledger", "usage", "usage_total", "cache"])
async def test_anomaly_stops_before_any_further_send(guarded, anomaly):
    ledger, sender, seen, packets = guarded
    if anomaly == "price":
        ledger.price = PRICE[:-1]
    elif anomaly == "ledger":
        ledger.path.write_bytes(b"unexpected")
    else:
        b = packet()
        if anomaly == "usage":
            b.pop("usage")
        elif anomaly == "usage_total":
            b["usage"]["total_tokens"] += 1
        else:
            b["usage"]["prompt_cache_hit_tokens"] = 100000
        packets.append(b)
    with pytest.raises(PlannerExhausted):
        await send(sender, "first")
    sent = 0 if anomaly in {"price", "ledger"} else 1
    assert len(seen) == sent and ledger.paid == sent
    assert bool(ledger.pending) == bool(sent)
    with pytest.raises(PlannerExhausted):
        await send(sender, "second")
    assert len(seen) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "issue",
    [
        "credential",
        "q37",
        "answer",
        "model",
        "goal",
        "identity",
        "prompt",
        "schema",
        "endpoint",
        "window",
    ],
)
async def test_sensitive_or_drifted_request_never_leaves(guarded, issue):
    ledger, sender, seen, _ = guarded

    def mutate(body, user, call, assignment):
        if issue in {"credential", "q37", "answer"}:
            user["note"] = {
                "credential": "password=InternalPass113641",
                "q37": "CHINAUNICOM_SW",
                "answer": "standard_answer: supported",
            }[issue]
        elif issue == "model":
            body["temperature"] = 0.5
        elif issue == "goal":
            user["goal"]["proposition"] += " drift"
        elif issue == "identity":
            assignment["request_ref"] = "another goal"
        elif issue == "prompt":
            body["messages"][0]["content"] += " drift"
        elif issue == "schema":
            body["tools"][0]["function"]["description"] += " drift"
        elif issue == "window":
            next(row for row in user["context"]["materials"] if row.get("ranges"))["ranges"][0]["text"] += " drift"

    with pytest.raises(PlannerExhausted):
        await send(
            sender,
            "case",
            mutate=mutate,
            url="https://other.invalid/chat/completions" if issue == "endpoint" else URL,
        )
    assert not seen and not ledger.paid and ledger.stopped


@pytest.fixture
def current_topology_host_schema(monkeypatch):
    """Admit only the pinned new explore schema in current-host mock tests.

    The sender's original research freeze and the archived-wire negative controls
    intentionally retain the previous menu and still reject changed schemas.
    """
    # Only the three new-host executions using httpx.MockTransport use this
    # profile. The saved-wire and original egress freeze do not change.
    monkeypatch.setattr(historical_runner, "PROMPT",
                        "f5b1471cd289b516e7211aecf2208c1230fea0e6d01a3589633396e7ec34cfa6")
    monkeypatch.setattr(historical_runner, "TOOLS", {
        **historical_runner.TOOLS,
        "explore": "8c18dbf4ab74a20718e9a73e09c3b184300cc86270352c8e074be3ca56daa2f3",
        "request_discovery": "3c071503f732832657be2c1ff440b843f5487f1dc7fc1969398df213f7f6b392",
        "claim": "7d68323635a3ee534e1f3c78ed01de02c16f0f57b3be2288b9353a17c8187e1f",
        "look": "f8490ed531f47dd325567c74694e6053173cc1b8a08f626ce62228abc6c0dc73",
        "report": "c9cba0e01287efc8c8a51675ec945cf8d8bcd0510d4f28ed65a74ed4abdcff51",
    })


@pytest.mark.asyncio
async def test_production_host_with_guard_and_mocked_only_hva_upstream(
    s5, tmp_path, current_topology_host_schema,
):
    seen = []
    ledger = Ledger(tmp_path / "ledger")

    async def upstream(req):
        wire = json.loads(await req.aread())
        assert wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent")
        u = json.loads(wire["messages"][-1]["content"])
        seen.append(u)
        basis = [x["evidence_ref"] for x in material_ranges(u)]
        reply = response(
            req,
            [
                (
                    "report",
                    {
                        "status": "UNDETERMINED",
                        "basis_refs": basis,
                        "rationale": "Controlled guard plumbing test.",
                    },
                )
            ],
            1,
        )
        data = reply.json()
        data.update({"model": "deepseek-flash", "usage": packet()["usage"]})
        return httpx.Response(200, request=req, json=data)

    result = await run_case(
        s5, current_protocol_fixture(make_fixture(s5, 2)), tmp_path / "case", ledger, "synthetic-fake-key", upstream
    )
    assert not ledger.stopped and ledger.paid == len(seen) == 1
    [persisted] = [x for x in result["persisted_reports"] if x.get("agent_reported")]
    assert persisted["conclusion"] == "UNDETERMINED"
    assert result["local_roles"]["scoping"] == 2 and result["local_roles"]["gda"] == 3


@pytest.mark.asyncio
async def test_unqualified_delegated_scoping_returns_local_block(s5, tmp_path, guarded):
    ledger, sender, seen, _ = guarded
    stage = stage_factory(s5, make_fixture(s5, 0), tmp_path, sender)
    stage.roles["scoping"] = 2
    blocked = await stage.handle_async_request(
        httpx.Request(
            "POST",
            URL,
            json={
                "messages": [
                    {"role": "system", "content": "# Scoping Agent"},
                    {"role": "user", "content": "{}"},
                ],
            },
        )
    )
    assert blocked.status_code == 432 and "No qualified" in blocked.text
    assert (
        not seen
        and ledger.paid == 0
        and b"DELEGATED_OR_UNKNOWN_ROLE_NOT_QUALIFIED" in ledger.records
    )


ORIGINAL = Path(".anthill/ctbench/causal-reasoning-e0-20261210/e3-c1-h-nine-authorized")


def recorded_closing():
    case_dir = next(ORIGINAL.glob("01-*"))
    record = json.loads((case_dir / "sdk/0009-request.json").read_bytes())
    assert (
        record["body_sha256"] == "fa5708fb5bc43f26822f6ae6814b14e0629ef49b6a1fa27d93548bb14e52149a"
    )
    body = record["body"]
    arguments = {}
    for path in (case_dir / "provider").glob("*.response.json"):
        prior = json.loads(path.read_bytes())["body"]["choices"][0]["message"]
        for action in prior["tool_calls"]:
            arguments[action["id"]] = action["function"]["arguments"]
    for message in body["messages"]:
        for action in message.get("tool_calls", []):
            original_args = arguments[action["id"]]
            assert json.loads(original_args) == json.loads(action["function"]["arguments"])
            action["function"]["arguments"] = original_args
    exact = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    assert sha(exact) == record["body_sha256"] and len(exact) == record["body_bytes"]

    original = json.loads((case_dir / "result.json").read_bytes())
    [assignment] = [
        e["payload"] for e in original["diagnosis_trace"] if e["kind"] == "verification_assignment"
    ]
    recorded = assignment.pop("goal")
    assignment.update(request=recorded, request_ref=recorded["goal_id"])
    call = SimpleNamespace(
        case_id=recorded["case_id"],
        request_ref=recorded["goal_id"],
        assignment_ref=assignment["assignment_ref"],
        call_id="recorded-offline",
        precharged=True,
        dispatched=True,
    )
    start = json.loads((case_dir / "provider/01.request.json").read_bytes())
    context = json.loads(start["messages"][-1]["content"])
    return body, call, assignment, context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "valid",
        "unauthenticated",
        "reason_mismatch",
        "false_investigation",
        "bad_tool",
        "bad_choice",
        "unknown_field",
        "bad_h_version",
        "bad_scope",
        "bad_assignment",
        "spoofed_budget_ops",
    ],
)
async def test_saved_closing_is_phase_scoped_and_fail_closed(tmp_path, mode):
    ledger = Ledger(tmp_path / "mock-only-ledger")
    sent = []

    async def upstream(req):
        sent.append(await req.aread())
        return httpx.Response(200, request=req, json=packet())

    sender = Sender(ledger, "fake-guard-key", upstream, tmp_path)
    b, call, assignment, first = recorded_closing()
    ledger.counts[call.case_id] = 3  # offline simulation only; old Case is never resumed.
    if mode == "valid":
        note = "INVESTIGATION_NO_PROGRESS"
    elif mode == "unauthenticated":
        note = None
    else:
        note = "BUDGET_EXCEEDED" if mode == "reason_mismatch" else "INVESTIGATION_NO_PROGRESS"
    u = json.loads(b["messages"][-1]["content"])
    if mode == "false_investigation":
        u["execution_phase"] = "INVESTIGATION"
    elif mode == "bad_tool":
        b["tools"][0]["function"]["description"] += " drift"
    elif mode == "bad_choice":
        b["tool_choice"] = "auto"
    elif mode == "unknown_field":
        b["stream"] = False
    elif mode == "bad_h_version":
        u["goal"]["hypothesis_refs"][0] = u["goal"]["hypothesis_refs"][0].replace("@1", "@2")
    elif mode == "bad_scope":
        assignment["granted_scope"]["observation_targets"] += ["OTHER_DEVICE"]
    elif mode == "bad_assignment":
        call.assignment_ref += ":spoof"
    elif mode == "spoofed_budget_ops":
        u["allowed_operations"] = ["READ_CLI"]
    if mode not in {"valid", "unauthenticated", "reason_mismatch"}:
        b["messages"][-1]["content"] = json.dumps(u, separators=(",", ":"))
    raw = json.dumps(b, ensure_ascii=False, separators=(",", ":")).encode()
    req = httpx.Request("POST", URL, content=raw)
    captures = {x["command"]: x["text"] for x in first["evidence_working_set"]}
    if mode == "valid":
        # Never reuse this Case in a real continuation. The retained Closing is
        # evaluated only against the mock provider, with its recorded identity.
        assert (await sender.send(req, ROLE, call, assignment, captures, note)).status_code == 200
        assert sent == [raw] and ledger.paid == 1 and ledger.spent > 0
    else:
        with pytest.raises(PlannerExhausted):
            await sender.send(req, ROLE, call, assignment, captures, note)
        assert sent == [] and ledger.paid == 0 and ledger.spent == 0
    assert sha((ORIGINAL / "ledger.jsonl").read_bytes()) == ORIGINAL_LEDGER


def test_inheritance_rejects_partial_or_mutated_archive(tmp_path):
    for name in ("ledger.jsonl", "summary.json", "freeze.json"):
        (tmp_path / name).write_bytes((ORIGINAL / name).read_bytes())
    (tmp_path / "ledger.jsonl").write_bytes(b"")
    from run_causal_e3_c1_h import Block

    with pytest.raises(Block, match="PREDECESSOR_DRIFT"):
        Ledger(tmp_path / "new", predecessor=tmp_path)


def test_correction_closing_needs_real_prior_host_failure():
    from run_causal_e3_c1_h import Block

    _, call, _, _ = recorded_closing()
    planner = SimpleNamespace(
        _assignment=SimpleNamespace(
            assignment_ref=call.assignment_ref,
            granted_scope=SimpleNamespace(case_id=call.case_id), request_ref=call.request_ref,
        ),
        closing_reason="INVALID_VERIFY_TOOL_ARGUMENTS",
    )
    t = HOST_PLANNER.set(planner)
    try:
        with pytest.raises(Block, match="HOST_CLOSING_REASON_UNVERIFIED"):
            attested_phase(call, SimpleNamespace(events=[]))
        trace = SimpleNamespace(
            events=[
                {
                    "kind": "verification_model_failure",
                    "payload": {
                        "assignment_ref": call.assignment_ref,
                        "stage": "TOOL_ARGUMENT_VALIDATION",
                        "code": planner.closing_reason,
                    },
                }
            ]
        )
        assert attested_phase(call, trace) == planner.closing_reason
        planner._assignment.assignment_ref = "other"
        with pytest.raises(Block, match="HOST_PHASE_IDENTITY_DRIFT"):
            attested_phase(call, trace)
    finally:
        HOST_PLANNER.reset(t)


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", ["BUDGET_EXCEEDED"])
async def test_production_natural_closing_passes_and_persists(
    s5, tmp_path, closing, current_topology_host_schema,
):
    from unittest.mock import patch

    from anthill.host.verification_host import VerificationHost

    seen = []
    ledger = Ledger(tmp_path / "ledger")
    original_budget = VerificationHost.remaining_budget
    basis = []
    locator = []

    def restrict_only_for_offline_mock(self, assignment, *, role_limit=None):
        r = original_budget(self, assignment, role_limit=role_limit)
        if closing == "BUDGET_EXCEEDED" and ledger.paid:
            r["LLM_CALL"] = min(1, r["LLM_CALL"])
        return r

    async def upstream(req):
        b = json.loads(await req.aread())
        u = json.loads(b["messages"][-1]["content"])
        seen.append((b, u))
        if len(seen) == 1:
            basis.extend(w["evidence_ref"] for w in material_ranges(u))
            locator.extend(w["ref"] for w in material_ranges(u))
        if u["execution_phase"] == "CLOSING":
            assert u["closing_reason"] == closing and b["tool_choice"] == "required"
            assert u["available_tools"] == ["report"] and "allowed_operations" not in u
            assert {w["evidence_ref"] for w in material_ranges(u)} == set(basis)
            assert {t["function"]["name"] for t in b["tools"]} == {"report"}
            assert "delivered_windows" not in u["context"]["evidence_access_options"]
            actions = [
                (
                    "report",
                    {
                        "status": "UNDETERMINED",
                        "basis_refs": basis,
                        "rationale": "The RIB lacks the route; no packet was observed.",
                        "unresolved": ["The actual lookup address remains unknown."],
                    },
                )
            ]
        else:
            assert "tool_choice" not in b and "observe" in u["available_tools"]
            actions = [
                ("look", {"request": {"operation": "restore", "observation_ids": [locator[0]]}})
            ]
        reply = response(req, actions, len(seen)).json()
        reply.update({"model": "deepseek-flash", "usage": packet()["usage"]})
        return httpx.Response(200, request=req, json=reply)

    with patch.object(VerificationHost, "remaining_budget", restrict_only_for_offline_mock):
        r = await run_case(s5, current_protocol_fixture(make_fixture(s5, 2)), tmp_path / "case", ledger, "mock-key", upstream)
    assert ledger.stopped is None and ledger.paid <= MAX_CASE
    assert seen[-1][1]["execution_phase"] == "CLOSING"
    [report] = [x for x in r["persisted_reports"] if x["agent_reported"]]
    assert report["conclusion"] == "UNDETERMINED" and report["report_ref"]
    result = json.loads((tmp_path / "case" / "result.json").read_bytes())
    delivered = [
        x["payload"]
        for x in result["diagnosis_trace"]
        if x["kind"] == "verification_report_delivered"
    ]
    assert len(delivered) == 1 and delivered[0]["report_ref"] == report["report_ref"]


@pytest.mark.parametrize("blocked_by", ["retired", "additional_limit"])
def test_inherited_ledger_preserves_old_charge_and_refuses_extra_cases(tmp_path, blocked_by):
    from run_causal_e3_c1_h import Block

    ledger = Ledger(tmp_path / "ledger", predecessor=ORIGINAL)
    assert ledger.spent == INHERITED_UPPER and ledger.paid == ledger.inherited == 3
    assert ledger.path.read_bytes() == (ORIGINAL / "ledger.jsonl").read_bytes()
    if blocked_by == "retired":
        with pytest.raises(Block, match="RETIRED_CASE_FORBIDDEN"):
            ledger.reserve(next(iter(ledger.retired)), "forbidden", "digest")
    else:
        for i in range(40):
            ledger.reserve(f"fresh-{i // 5}", f"call-{i}", "digest")
            ledger.settle(packet(n=1, m=1))
        with pytest.raises(Block, match="CONTINUATION_REQUEST_LIMIT"):
            ledger.reserve("fresh-over-limit", "extra", "digest")
        assert ledger.paid == 43
