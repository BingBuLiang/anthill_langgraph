"""Offline fault injection at the SDK transport and the production Host boundary."""

from collections import Counter
from pathlib import Path

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive

from anthill.ctbench import CTBenchCase
from anthill.host import loop
from anthill.host.budget import BudgetResource
from anthill.host.history import SCOPING, formal_reports
from anthill.host.inference import current_attempt
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))
    return SQLiteDomainStore(tmp_path / "retry.db")


@pytest.mark.parametrize(
    "limit,failures,revise",
    [(1, 1, False), (2, 2, False), (1, 3, False), (2, 3, False), (2, 3, True)],
)
async def test_q37_verifier_connect_timeout(store, monkeypatch, limit, failures, revise):
    root = Path(__file__).resolve().parents[2] / "CTBench_question"
    case = CTBenchCase.load(root / "q37_full_question_information.json")
    device = "BJHQ_CSR1000V_GW_01"
    mechanism = "Gi1 faces the Internet but has ip nat inside, preventing source translation."
    command = "show running-config"
    config = (root / "37" / device / "show_running-config.txt").read_text()
    calls = Counter()
    attempts = []
    transport = httpx.MockTransport.handle_async_request

    async def inject(self, wire):
        attempt = current_attempt.get()
        if (
            attempt
            and attempt.binding["actor"] == "A3"
            and calls[HVA] == 1
            and (not attempts or attempt.turn == attempts[0][0])
        ):
            attempts.append((attempt.turn, attempt.number, attempt.reservation))
            if len(attempts) <= failures:
                raise httpx.ConnectTimeout("private network detail", request=wire)
        return await transport(self, wire)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", inject)

    def verify(version):
        return (
            "request",
            {
                "receiver": HVA,
                "hypothesis": f"H1@{version}",
                "instruction": "Verify NAT for 114.114.114.114.",
            },
        )

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        n = calls[role]
        if role == SCOPING:
            return [("handoff", {"receiver": GDA, "references": []})]
        if role == HVA:
            assert ctx["instance_handle"] == "A3"
            [rid] = ctx["inbound"]
            if n == 1:
                assert rid == "Q1"
                return [read(command, device)]
            assert rid == ("Q2" if failures == 3 else "Q1")
            if rid == "Q2" and n == 2:
                assert ctx["events"][0]["message"]["hypothesis"] == ("H1@2" if revise else "H1@1")
                return [inconclusive("Q1", "Stale report.")]
            if rid == "Q2":
                assert ctx["projection"]["feedback"][0]["reason_code"] == "REQUEST_CLOSED"
            return [inconclusive(rid, "Packet handling remains unobserved."), WAIT]
        if n == 1:
            return [
                (
                    "update_hypothesis",
                    {
                        "hypotheses": [
                            {"mechanism": mechanism, "fault_targets": [device]},
                        ]
                    },
                )
            ]
        if n == 2:
            return [verify(1), WAIT]
        if n == 3 and failures == 3:
            [notice] = ctx["events"]
            assert notice["system"]["request_id"] == "Q1"
            assert notice["system"]["reason_code"] == "VERIFICATION_UNAVAILABLE"
            assert notice["system"]["can_request_again"] is True
            assert "No REPORT" in notice["system"]["guidance"]
            assert "unverified" in notice["system"]["guidance"]
            assert "actor" not in notice["system"]
            with store.transaction(write=False) as tx:
                assert tx.instances(CASE)["A3"]["status"] == "SUSPENDED"
                assert not tx.relations(CASE)
            if revise:
                return [
                    ("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": mechanism + " Check Gi1."}]})
                ]
            return [verify(1), WAIT]
        if revise and n == 4:
            return [verify(2), WAIT]
        if ctx["projection"]["feedback"][0]["name"] == "save_diagnosis":
            return [("finish_diagnosis", {"results": ["R1"]})]
        [report] = ctx["events"]
        assert report["message"]["request_id"] == ("Q2" if failures == 3 else "Q1")
        return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Insufficient evidence."})]

    submitted = []
    result, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {device: {command: config}},
        root=SCOPING,
        question=case.question,
        submitted=submitted,
        max_concurrent_model_calls=limit,
    )
    assert result.status == "ABSTAINED"
    assert "PROVIDER_ERROR" not in str(submitted)
    assert "CONNECT_TIMEOUT" not in str(submitted)
    if failures == 3:
        historical = [m["content"] for body in submitted for m in body["messages"]
                      if m["role"] == "user" and "historical_events" in m["content"]]
        assert any("VERIFICATION_UNAVAILABLE" in message for message in historical)
        assert all("can_request_again" not in message for message in historical)
    assert reads == [(device, command)]
    turn = attempts[0][0]
    assert [(t, n) for t, n, _ in attempts] == [
        (turn, n) for n in range(1, min(failures + 1, 3) + 1)
    ]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert "private network detail" not in str(events)
        errors = [e["payload"] for e in events if e["kind"] == "provider_failure"]
        assert [e["reason_code"] for e in events
                if e["kind"] == "closed" and e["outcome"] == "FAILED"] == (
            ["PROVIDER_ERROR"] if failures == 3 else []
        )
        assert len(errors) == failures
        assert len({e["reservation"] for e in errors}) == failures
        assert all(
            e["error_type"] == "CONNECT_TIMEOUT" and e["retryable"] and e["elapsed_ms"] >= 0
            for e in errors
        )
        assert len(tx.instances(CASE)) == 3 and not tx.relations(CASE)
        assert not any(e["kind"] == "agent_failed" for e in events)
        assert [(e["request_id"], e["outcome"]) for e in events if e["kind"] == "closed"] == (
            [("Q1", "FAILED"), ("Q2", "REPORTED")] if failures == 3 else [("Q1", "REPORTED")]
        )
        assert [r["request_id"] for r in formal_reports(tx, CASE)] == [
            "Q2" if failures == 3 else "Q1"
        ]
        held = tx.budget(CASE)[1].reservations
        assert {k for k, v in held.items() if v.get(BudgetResource.LLM_CALL)} == {
            key for _, _, key in attempts[:failures]
        }


@pytest.mark.parametrize(
    "status,code,retryable",
    [
        (401, "invalid_api_key", False),
        (429, "insufficient_quota", False),
        (429, "rate_limit_exceeded", True),
        (503, "overloaded", True),
    ],
)
async def test_retry_classification_and_accounting(store, monkeypatch, status, code, retryable):
    calls = []

    def respond(ctx):
        calls.append(ctx)
        return httpx.Response(status, json={"error": {"code": code, "message": "secret detail"}})

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.termination["reason_code"] == "PROVIDER_ERROR"
    errors = [e["payload"] for e in result.diagnosis_trace if e["kind"] == "provider_failure"]
    assert len(errors) == len(calls) == (3 if retryable else 1)
    assert all(e["http_status"] == status and e["retryable"] == retryable for e in errors)
    assert "secret detail" not in str(errors)
    assert len({e["turn"] for e in errors}) == 1
    assert len({e["reservation"] for e in errors}) == len(errors)


@pytest.mark.parametrize("limit", [1, 2])
async def test_retry_after_stops_at_deadline(store, monkeypatch, limit):
    def respond(ctx):
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": {"code": "busy"}})

    result, wires = await diagnose(
        store, monkeypatch, respond, case_timeout_seconds=1, max_concurrent_model_calls=limit
    )
    assert result.termination["reason_code"] == "CASE_DEADLINE_REACHED"
    assert len(wires) == 1
    [retry] = [e for e in result.diagnosis_trace if e["kind"] == "retry"]
    assert retry["delay_seconds"] == 30
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert retry["reservation"] in ledger.released
        assert retry["turn"] in ledger.reservations


async def test_retry_budget_exhaustion(store, monkeypatch):
    result, wires = await diagnose(
        store, monkeypatch, lambda ctx: httpx.Response(503), quotas={BudgetResource.LLM_CALL: 1}
    )
    assert len(wires) == 1
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    [error] = [e["payload"] for e in result.diagnosis_trace if e["kind"] == "provider_failure"]
    assert error["http_status"] == 503 and error["retryable"]
    assert not any(e["kind"] == "retry" for e in result.diagnosis_trace)


async def test_verifier_failure_rollback(store, monkeypatch):
    from test_hva_runtime import hypotheses, request

    fail = loop._fail_verification

    def interrupt(tx, case, actor, context):
        fail(tx, case, actor, context)
        assert tx.instances(case)[actor]["status"] == "SUSPENDED"
        assert not tx.relations(case)
        raise RuntimeError("interrupt after suspend")

    monkeypatch.setattr(loop, "_fail_verification", interrupt)

    def respond(ctx):
        if ctx["capability"] == HVA:
            return httpx.Response(503)
        if not ctx["projection"]["feedback"]:
            return [hypotheses(1)]
        return [request("H1", "Check."), WAIT]

    with pytest.raises(RuntimeError, match="interrupt after suspend"):
        await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.relations(CASE) == {"Q1": ("A1", "A2")}
        assert tx.instances(CASE)["A2"]["status"] == "RUNNING"
        assert not any(e["kind"] == "closed" for e in tx.diagnosis_events(CASE))


@pytest.mark.parametrize("statuses", [(400, 503, 503), (503, 400, 503)])
async def test_capacity_and_transport_share_attempt_bound(store, monkeypatch, statuses):
    from test_ca_a_structural_discovery import query

    calls = []

    def respond(ctx):
        calls.append(ctx)
        if len(calls) == 1:
            return [read("ip addr")]
        if len(calls) == 2:
            return [query()]
        status = statuses[len(calls) - 3]
        return httpx.Response(status, json={"error": {"code": "context_length_exceeded"}})

    result, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "local sample\n"}},
    )
    assert len(reads) == 1 and len(calls) == 5
    assert result.termination["reason_code"] == "PROVIDER_ERROR"
    failures = [e["payload"] for e in result.diagnosis_trace if e["kind"] == "provider_failure"]
    assert [e["attempt"] for e in failures] == [1, 2, 3]
    assert len({e["reservation"] for e in failures}) == 3
    assert {e["turn"] for e in result.diagnosis_trace if e["kind"] == "usage_uncertain"} == {
        e["reservation"] for e in failures
    }


async def test_cancel_during_backoff_preserves_next_request(store, monkeypatch):
    import asyncio

    from test_hva_runtime import hypotheses, request

    sleeping = asyncio.Event()
    launch = loop._launch
    transport = httpx.MockTransport.handle_async_request
    calls = Counter()

    async def observe(inflight, prepared, tools, attempt, invoke):
        await launch(inflight, prepared, tools, attempt, invoke)
        if attempt.backoff:
            sleeping.set()

    async def gate(self, wire):
        attempt = current_attempt.get()
        if attempt and attempt.binding["actor"] == "A1" and calls[GDA] == 2:
            await sleeping.wait()
        return await transport(self, wire)

    monkeypatch.setattr(loop, "_launch", observe)
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.15, 0.3))
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", gate)

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        if role == HVA:
            if calls[role] == 1:
                assert ctx["inbound"] == ["Q1"]
                return httpx.Response(503)
            assert ctx["inbound"] == ["Q2"]
            return [inconclusive("Q2", "More evidence needed."), WAIT]
        if calls[role] == 1:
            return [hypotheses(1)]
        if calls[role] == 2:
            return [request("H1", "First"), request("H1", "Next")]
        if calls[role] == 3:
            return [("cancel_request", {"request_id": "Q1"}), WAIT]
        return [WAIT]

    async with asyncio.timeout(5):
        result, _ = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2)
    events = result.diagnosis_trace
    assert calls[HVA] == 2
    assert [(e["request_id"], e["outcome"]) for e in events if e["kind"] == "closed"] == [
        ("Q1", "CANCELLED"),
        ("Q2", "REPORTED"),
    ]
    [retry] = [e for e in events if e["kind"] == "retry"]
    assert any(e["kind"] == "not_dispatched" and e["turn"] == retry["reservation"] for e in events)


async def test_q37_concurrent_ledger_refresh(store, monkeypatch):
    import asyncio

    from test_diagnostic_ledger import item, update

    device = "BJHQ_CSR1000V_GW_01"
    root = Path(__file__).resolve().parents[2] / "CTBench_question"
    case = CTBenchCase.load(root / "q37_full_question_information.json")
    calls = Counter()
    updated = asyncio.Event()
    transport = httpx.MockTransport.handle_async_request
    attempts = []

    async def inject(self, wire):
        attempt = current_attempt.get()
        if attempt and attempt.binding["actor"] == "A3":
            attempts.append((attempt.turn, attempt.number))
            if len(attempts) == 1:
                await updated.wait()
                raise httpx.ConnectTimeout("offline", request=wire)
        return await transport(self, wire)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", inject)

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        if role == SCOPING:
            from test_structural_assertions_k4 import record_nodes
            if calls[role] == 1:
                return [record_nodes(["task:question"], dict(id=device, type="device"),
                                     basis="unresolved", note="Check NAT.")]
            if calls[role] == 2:
                return [("query_topology", {"purpose": "Check links."})]
            return [("handoff", {"receiver": GDA, "references": [device]})]
        if role == HVA:
            assert ctx["inbound"] == ["Q1"]
            ledger = ctx["projection"]["diagnostic_ledger"]
            assert next(row for row in ledger if row["device"] == device)["status"] == "INVESTIGATING"
            return [inconclusive("Q1", "More evidence needed."), WAIT]
        if calls[GDA] == 1:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "NAT inside on Internet port.", "fault_targets": [device]}
            ]})]
        if calls[GDA] == 2:
            return [("request", {"receiver": HVA, "hypothesis": "H1@1",
                                 "instruction": "Verify NAT."})]
        if calls[GDA] == 3:
            return [update(item(device, status="INVESTIGATING"))]
        if calls[GDA] == 4:
            assert ctx["projection"]["feedback"][0]["status"] == "UPDATED"
            updated.set()
        return [WAIT]

    async with asyncio.timeout(10):
        result, _, _ = await run_captures(
            store, monkeypatch, respond, {device: {"show running-config": "hostname offline"}},
            root=SCOPING, question=case.question, max_concurrent_model_calls=2,
        )
    assert [(e["request_id"], e["outcome"]) for e in result.diagnosis_trace
            if e["kind"] == "closed"] == [("Q1", "REPORTED")]
    assert attempts == [(attempts[0][0], 1), (attempts[0][0], 2)]
    events = result.diagnosis_trace
    assert [e["reason_code"] for e in events if e["kind"] == "retry"] == ["PROVIDER_ERROR"]
    assert sum(e.get("name") == "update_ledger" for e in events) == 1
    assert sum(e.get("name") == "report" for e in events) == 1
    for kind in ("invoked", "delivery", "response"):
        assert sum(e["kind"] == kind and e["turn"] == attempts[0][0] for e in events) == 1


@pytest.mark.parametrize("role,changes", [(GDA, [1]), (HVA, [1]), (HVA, [2]), (HVA, [1, 2])])
async def test_wire_ledger_race_is_bounded_per_turn(store, monkeypatch, role, changes):
    from test_diagnostic_ledger import handoff, scenario, topology
    from test_hva_runtime import request

    from anthill.case.ledger import LedgerEntry
    from anthill.context.working_set_facts import read_attempts
    from anthill.host import runtime

    validate = runtime.validate_runtime_input
    transport = httpx.MockTransport.handle_async_request
    calls = Counter()
    sent, rejected = [], []
    actor = "A2" if role == GDA else "A3"

    def race(db, case, ctx, *args, **kwargs):
        attempt = current_attempt.get()
        if (ctx["instance_handle"] == actor and attempt.number in changes
                and attempt.number not in rejected):
            rejected.append(attempt.number)
            with db.transaction() as tx:
                status = "INVESTIGATING" if len(rejected) == 1 else "PENDING"
                tx.upsert_ledger(case, tx.instances(case)[actor]["task_id"],
                                 [LedgerEntry(device="B", feature=None, status=status)])
        return validate(db, case, ctx, *args, **kwargs)

    async def inject(self, wire):
        attempt = current_attempt.get()
        if attempt and attempt.binding["actor"] == actor:
            sent.append((attempt.turn, attempt.number, attempt.reservation))
            if attempt.number == 1 and 2 in changes:
                raise httpx.ConnectTimeout("offline", request=wire)
        return await transport(self, wire)

    monkeypatch.setattr(runtime, "validate_runtime_input", race)
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", inject)

    def respond(ctx):
        current = ctx["capability"]
        calls[current] += 1
        if current == SCOPING:
            return {1: [topology()], 2: [("query_topology", {"purpose": "Check links."})], 3: [handoff("B")]}[calls[current]]
        if current == role:
            ledger = ctx["projection"]["diagnostic_ledger"]
            assert next(row for row in ledger if row["device"] == "B")["status"] == "INVESTIGATING"
            if role == GDA:
                return [WAIT]
            assert ctx["inbound"] == ["Q1"]
            return [inconclusive("Q1", "More evidence needed."), WAIT]
        if calls[GDA] == 1:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "Routing loop at B.", "fault_targets": ["B"]}
            ]})]
        if calls[GDA] == 2:
            return [request("H1", "Verify routing."), WAIT]
        if len(changes) == 2 and calls[GDA] == 3:
            [notice] = ctx["events"]
            assert notice["system"]["reason_code"] == "VERIFICATION_UNAVAILABLE"
            assert notice["system"]["can_request_again"] is True
            with store.transaction(write=False) as tx:
                assert tx.instances(CASE)[actor]["status"] == "SUSPENDED"
        return [WAIT]

    submitted = []
    result, _, _ = await scenario(store, monkeypatch, respond, submitted=submitted)
    assert "MODEL_WIRE_AUTHORITY_CHANGED" not in str(submitted)
    assert "MODEL_INPUT_LEDGER_CHANGED" not in str(submitted)
    events = result.diagnosis_trace
    assert rejected == changes
    turn = sent[0][0]
    assert [n for t, n, _ in sent if t == turn] == ([1, 2] if changes == [2] else [1])
    blocked = [e["payload"] for e in events if e["kind"] == "provider_failure"
               and e["payload"].get("cause_code") == "MODEL_INPUT_LEDGER_CHANGED"]
    assert [e["attempt"] for e in blocked] == changes
    assert all(e["stage"] == "BEFORE_DISPATCH" for e in blocked)
    assert sum(e["kind"] == "retry" and e["reason_code"] == "MODEL_INPUT_LEDGER_CHANGED"
               for e in events) == 1
    assert all(e["turn"] == turn for e in blocked)
    assert sum(e["kind"] == "invoked" and e["turn"] == turn for e in events) == 1
    with store.transaction(write=False) as tx:
        if len(changes) == 2:
            assert blocked[-1]["reservation"] in tx.budget(CASE)[1].released
            assert not tx.relations(CASE)
            assert not any(e["kind"] == "agent_failed" for e in events)
        else:
            attempts = read_attempts(tx, CASE, actor, require_protection=True)
            turns = list(dict.fromkeys(t for t, _, _ in sent))
            assert [a.turn for a in attempts if a.completed] == turns
            assert sum(e["kind"] == "delivery" and e["turn"] == turn for e in events) == 1


@pytest.mark.parametrize("reason", [
    "MODEL_INPUT_VIEW_CHANGED", "MODEL_INPUT_POLICY_CHANGED", "MODEL_INPUT_REFERENCE_CHANGED",
    "MODEL_INPUT_EVIDENCE_CHANGED", "MODEL_INPUT_INACTIVE", "private unknown failure",
])
async def test_no_refresh_for_unauthorized_input(store, monkeypatch, reason):
    from anthill.contracts.errors import PermissionDenied
    from anthill.host import runtime

    def deny(*args, **kwargs):
        raise PermissionDenied(reason)

    monkeypatch.setattr(runtime, "validate_runtime_input", deny)
    result, _ = await diagnose(store, monkeypatch, lambda _: pytest.fail("unauthorized dispatch"))
    events = result.diagnosis_trace
    [failure] = [e["payload"] for e in events if e["kind"] == "provider_failure"]
    assert failure["reason_code"] == "MODEL_WIRE_AUTHORITY_CHANGED"
    assert not any(e["kind"] in {"retry", "provider_request", "delivery"} for e in events)
    if reason.startswith("MODEL_"):
        assert failure["cause_code"] == reason
    else:
        assert reason not in str(events)


def during_backoff(monkeypatch, writer):
    import asyncio
    import json

    ready = asyncio.Event()
    retry = loop._provider_retry
    transport = httpx.MockTransport.handle_async_request

    def reserve(*args):
        result = retry(*args)
        ready.set()
        return result

    async def gate(self, wire):
        ctx = json.loads(json.loads(wire.content)["messages"][-1]["content"])
        if ctx.get("capability") == writer and (ctx["outbound"] or ctx["inbound"]):
            await asyncio.wait_for(ready.wait(), 3)
        return await transport(self, wire)

    monkeypatch.setattr(loop, "_provider_retry", reserve)
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.25, 0.5))
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", gate)


def explore(note):
    return "request", {"receiver": SCOPING, "instruction": note}


@pytest.mark.parametrize("change", ["cancel", "partial", "add", "replace"])
async def test_scoping_retry_inbound(store, monkeypatch, change):
    during_backoff(monkeypatch, GDA)
    calls = Counter()

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        n = calls[role]
        if role == GDA:
            if n == 1:
                return [explore("first")] + ([explore("second")] if change == "partial" else [])
            if n == 2:
                actions = [] if change == "add" else [("cancel_request", {"request_id": "Q1"})]
                if change in {"add", "replace"}:
                    actions.append(explore("second"))
                return [*actions, WAIT]
        elif n == 1:
            return httpx.Response(503)
        elif ctx["inbound"]:
            return [("report", {"request_id": ctx["inbound"][0], "reason": "No links."}), WAIT]
        return [WAIT]

    result, wires = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2,
                                   inbox_capacity=2 if change == "partial" else 1)
    scope = [w for w in wires if w["capability"] == SCOPING]
    assert scope[0]["inbound"] == (["Q1", "Q2"] if change == "partial" else ["Q1"])
    expected = {"cancel": [], "partial": ["Q2"], "replace": ["Q2"], "add": ["Q1", "Q2"]}
    assert [rid for w in scope[1:] for rid in w["inbound"]] == expected[change]
    if change != "add":
        assert all(e.get("message", {}).get("message_id") != "Q1"
                   for w in scope[1:] for e in w["events"])
        assert scope[1]["backlog"] == int(change == "replace")
    events = result.diagnosis_trace
    assert [e["request_id"] for e in events if e["kind"] == "closed"
            and e["outcome"] == "REPORTED"] == expected[change]
    assert sum(e["kind"] == "not_dispatched" for e in events) == int(change != "add")
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE) and not tx.pending(CASE, "A2")
        if change != "add":
            assert tx.message(CASE, "Q1")["primitive"] == "REQUEST"
            assert not any(e.get("message_id") == "Q1" for _, e in tx.confirmed(CASE, "A2"))


@pytest.mark.parametrize("change", ["topology", "verifier_topology", "claim", "hypothesis"])
async def test_shared_projection_retry(store, monkeypatch, change):
    from test_hva_runtime import hypotheses, request
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation
    from test_runtime_p2a import ABSTAIN

    writer = {"claim": HVA, "hypothesis": GDA}.get(change, SCOPING)
    target = GDA if change in {"topology", "claim"} else HVA
    during_backoff(monkeypatch, writer)
    calls = Counter()

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        n = calls[role]
        if role == GDA:
            if n == 1:
                if change == "claim":
                    append_observation(store)
                return [hypotheses(1)]
            if n == 2:
                if change == "topology":
                    return [explore("Find EXAMPLE")]
                return [request("H1", "Check")] + ([WAIT] if change == "verifier_topology" else [])
            if change == "hypothesis" and n == 3:
                return [("update_hypothesis", {"hypotheses": [
                    {"ref": "H1@1", "mechanism": "New explanation"}]}), WAIT]
            if target == GDA and n == 3:
                return httpx.Response(503)
            feedback = ctx["projection"]["feedback"]
            if feedback and feedback[0]["name"] == "save_diagnosis":
                return [("finish_diagnosis", {"results": ["R1"]})]
            return [ABSTAIN]
        if role == SCOPING:
            if n == 1:
                return [("record_topology", {
                    "sources": ["task:question"], "basis": "unresolved", "note": "unknown",
                    "nodes": [{"id": "EXAMPLE", "type": "device"}],
                })]
            return [("report", {"request_id": ctx["inbound"][0], "reason": "No links."}), WAIT]
        if change == "claim":
            if n == 1:
                return [RECORD_SAMPLE]
            if n == 2:
                return [("read_evidence", {"evidence_id": "E1"})]
            if n == 3:
                claim = {"statement": "New finding", "sources": ["E1"]}
                return [("update_claim", {"claims": [claim]})]
        elif change == "verifier_topology" and n == 1:
            return [explore("Find EXAMPLE")]
        elif n == (2 if change == "verifier_topology" else 1):
            return httpx.Response(503)
        return [inconclusive("Q1", "Need more"), WAIT]

    result, wires = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2)
    events = result.diagnosis_trace
    assert result.status == "ABSTAINED"
    [retry] = [e for e in events if e["kind"] == "retry" and e["reason_code"] == "PROVIDER_ERROR"]
    attempts = [w for w in wires if w["capability"] == target]
    idx = 2 if target == GDA else int(change == "verifier_topology")
    old, new = attempts[idx:idx + 2]
    assert old["instance_handle"] == new["instance_handle"] == retry["actor"]
    assert old["owner"] == new["owner"]
    field = "topology" if "topology" in change else "cognition"
    assert old["projection"][field] != new["projection"][field]
    if target == HVA:
        assert new["inbound"] == ["Q1"]
    closed = [e["outcome"] for e in events if e["kind"] == "closed"]
    assert closed == ["REPORTED"] * (2 if change == "verifier_topology" else 1)
    with store.transaction(write=False) as tx:
        assert tx.turn(CASE, retry["turn"]) == (retry["actor"], None, True)
        assert retry["reservation"] in tx.budget(CASE)[1].released
        assert not tx.relations(CASE)
    assert not any(e["kind"] in {"delivery", "model_failure", "response"}
                   and e["turn"] == retry["turn"] for e in events)
    delivered = [seq for e in events if e["kind"] == "delivery" for seq in e["confirmed"]]
    assert len(set(delivered)) == len(delivered)
    assert all(e["sequence"] in delivered for e in new["events"])


def add_router(store):
    from anthill.topology.pool import Node, Support

    with store.transaction() as tx:
        before = tx.topology(CASE)
        after = before.model_copy(deep=True)
        name = f"R{len(before.nodes) + 1}"
        after.nodes[name] = Node(id=name, type="router", supports=[
            Support(sources=["task:question"], basis="unresolved", note="Check link")])
        tx.replace_topology(before, after)
        return name


@pytest.mark.parametrize("tamper", [True, False])
async def test_retry_after_topology_query(store, monkeypatch, tamper):
    from test_ca_a_structural_discovery import query

    refresh = loop._refresh_input
    calls = []

    def change(db, case, prepared, attempt, project):
        add_router(db)
        if tamper:
            prepared.context["projection"]["native_history"][-1]["content"] = '{"forged":true}'
        return refresh(db, case, prepared, attempt, project)

    def respond(ctx):
        calls.append(ctx)
        if len(calls) == 1:
            return [read("ip addr")]
        if len(calls) == 2:
            return [query()]
        if len(calls) == 4:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
        return httpx.Response(503)

    monkeypatch.setattr(loop, "_refresh_input", change)
    result, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "local sample\n"}})
    assert len(reads) == 1
    if tamper:
        assert len(calls) == 3
        assert result.termination["reason_code"] == "MODEL_WIRE_AUTHORITY_CHANGED"
    else:
        assert len(calls) == 5 and result.termination["reason_code"] == "PROVIDER_ERROR"
        assert sum(e["kind"] == "turn_abandoned" for e in result.diagnosis_trace) == 1


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("race", [
    "refresh", "wire", "tamper", "revoke", "wire_revoke", "wire_tamper", "restart", "handoff",
])
async def test_retry_projection_boundaries(store, monkeypatch, limit, race):
    from anthill.host import runtime

    validate = runtime.validate_runtime_input
    refresh = loop._refresh_input
    changes = []

    def during_refresh(db, case, prepared, attempt, project):
        if not race.startswith("wire"):
            changes.append(add_router(store))
            if race == "tamper":
                prepared.context["projection"]["topology"]["nodes"] = [{"id": "forged"}]
            if race == "revoke":
                original = prepared.authorize
                prepared.authorize = lambda tx, c, a, op, target: (
                    op != "discover" and original(tx, c, a, op, target))
        return refresh(db, case, prepared, attempt, project)

    def before_wire(db, case, ctx, resolve, authorize, **kwargs):
        if race.startswith("wire") and current_attempt.get().number == 2:
            changes.append(add_router(store))
            if race == "wire_revoke":
                original = authorize
                def authorize(tx, c, a, op, target):
                    return op != "invoke" and original(tx, c, a, op, target)
            if race == "wire_tamper":
                ctx["projection"]["topology"]["nodes"] = [{"id": "forged"}]
        return validate(db, case, ctx, resolve, authorize, **kwargs)

    monkeypatch.setattr(loop, "_refresh_input", during_refresh)
    monkeypatch.setattr(runtime, "validate_runtime_input", before_wire)
    if race == "restart":
        run = runtime.run_case

        async def restart(db, case, **options):
            with monkeypatch.context() as fault:
                def cut(*args):
                    if not during_refresh(*args):
                        raise RuntimeError("after abandon")
                    return True

                fault.setattr(loop, "_refresh_input", cut)
                with pytest.raises(RuntimeError, match="after abandon"):
                    await run(db, case, **options)
            with db.transaction(write=False) as tx:
                assert tx.instances(case)["A1"]["turn"] is None
                assert tx.instances(case)["A1"]["status"] == "RUNNING"
                assert len(tx.budget(case)[1].released) == 1
            return await run(SQLiteDomainStore(db.path), case, **options | {"recover": True})

        monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        if race == "handoff" and not ctx.get("handoff"):
            return [WAIT]
        return httpx.Response(503)

    result, wires = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=limit,
                                   root=SCOPING if race == "handoff" else GDA)
    events = result.diagnosis_trace
    if race == "handoff":
        wires = wires[1:]
        assert [w["handoff"]["remaining_corrections"] for w in wires] == [2, 2, 2]
    if race.endswith(("tamper", "revoke")):
        assert result.termination["reason_code"] == "MODEL_WIRE_AUTHORITY_CHANGED"
        assert changes == ["R1"] and len(wires) == 1
        cause = "MODEL_INPUT_INACTIVE" if race == "wire_revoke" else "MODEL_INPUT_VIEW_CHANGED"
        assert any(e.get("payload", {}).get("cause_code") == cause for e in events)
        assert not any(e["kind"] == "turn_abandoned" for e in events)
        return
    assert result.termination["reason_code"] == "PROVIDER_ERROR"
    graphs = [w["projection"]["topology"] for w in wires]
    assert [sum(len(c["members"]) for c in g["components"]) for g in graphs] == [0, 1, 2]
    delays = [e["delay_seconds"] for e in events if e["kind"] == "retry"]
    assert delays == list(loop.PROVIDER_BACKOFF)
    assert sum(e["kind"] == "usage_uncertain" for e in events) == 3
    assert sum(e["kind"] == "not_dispatched" for e in events) == 2
    assert not any(e.get("no_progress_rounds") for e in events)


def test_abandoned_report_offer_is_still_available(monkeypatch):
    monkeypatch.setattr(loop, "verifier_action_fact",
                        lambda event, calls: (True, ("REPEATED_SEARCH",)))
    journal = []
    for i in range(loop.STALL_ROUNDS):
        journal.extend([dict(kind="invoked", turn=str(i), actor="A2", bindings={"report": "Q1"}),
                        dict(kind="action", turn=str(i), actor="A2")])
    journal.append(dict(kind="invoked", turn="old", actor="A2", bindings={"report": "Q1"},
                        report_opportunity="advisory"))
    assert loop.repeated_verifier_stall(journal, "A2", "Q1", None, execution=None) is None
    journal.append(dict(kind="turn_abandoned", turn="old", actor="A2"))
    reason = loop.repeated_verifier_stall(journal, "A2", "Q1", None, execution=None)
    assert reason == "REPEATED_SEARCH"


@pytest.mark.parametrize("phase", ["before_reserve", "before_wire"])
async def test_scoping_cancel_on_retry_boundary(store, monkeypatch, phase):
    from anthill.host import runtime

    validate = runtime.validate_runtime_input
    calls = Counter()

    def cancel():
        with store.transaction() as tx:
            loop.close_request(tx, CASE, "A1", "Q1", "A2", outcome="CANCELLED",
                               reason_code="CALLER_CANCELLED")

    def check(*args, **kwargs):
        if phase == "before_wire" and current_attempt.get().number == 2:
            cancel()
        return validate(*args, **kwargs)

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        if calls[role] == 1:
            if role == GDA:
                return [explore("first"), WAIT]
            if phase == "before_reserve":
                cancel()
            return httpx.Response(503)
        return [WAIT]

    monkeypatch.setattr(runtime, "validate_runtime_input", check)
    result, wires = await diagnose(store, monkeypatch, respond)
    first, notification = [w for w in wires if w["capability"] == SCOPING]
    assert first["inbound"] == ["Q1"] and notification["inbound"] == []
    assert notification["events"][0]["system"]["outcome"] == "CANCELLED"
    events = result.diagnosis_trace
    assert sum(e["kind"] == "usage_uncertain" for e in events) == 1
    assert sum(e["kind"] == "not_dispatched" for e in events) == int(phase == "before_wire")
    assert not any(e["kind"] == "agent_failed" for e in events)
