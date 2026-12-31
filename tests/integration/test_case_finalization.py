"""Exercise the actual Host, SDK launch gate and SQLite with a controlled Case clock."""

from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from test_incremental_delivery import OUTPUT, READ, hypothesis, request, save
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
)

from anthill.entrypoints import application, task_admission
from anthill.host import loop, runtime, time_budget
from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from scripts.run_ctbench import _configure_case

OPTIONS = dict(case_timeout_seconds=3600, finalization_reserve_seconds=300)
PARTIAL = (
    "finish_diagnosis",
    {"results": [], "reason": "TIME_BUDGET", "unresolved": ["Gi2 unknown."]},
)


@pytest.fixture
def clock(monkeypatch):
    elapsed = SimpleNamespace(seconds=0)
    monkeypatch.setattr(runtime, "time", lambda: 10000 + elapsed.seconds)
    monkeypatch.setattr(application, "time", runtime.time)
    monkeypatch.setattr(task_admission, "time", runtime.time)
    monkeypatch.setattr(time_budget, "wall_time", runtime.time)
    monkeypatch.setattr(time_budget, "monotonic", lambda: elapsed.seconds)
    return elapsed


@pytest.mark.parametrize("value", [None, "0", "300", "-1", "3600", "4000", "2.5", ""])
def test_config(value):
    args = SimpleNamespace(
        probe=None, no_case_call_limit=False, archive_sdk=None, topology_show=None
    )
    key = "CTBENCH_CASE_FINALIZATION_RESERVE_SECONDS"
    config = {"CTBENCH_CASE_TIMEOUT_SECONDS": "3600"}
    if value is not None:
        config[key] = value
    if value in (None, "0", "300"):
        _configure_case(args, config)
        assert args.finalization_reserve_seconds == int(value or 0)
    else:
        with pytest.raises(ValueError, match=key):
            _configure_case(args, config)


@pytest.mark.parametrize("mode", ["early", "partial", "complete", "deadline", "disabled", "stall"])
async def test_verified_at_boundary(tmp_path, monkeypatch, clock, mode):
    store = SQLiteDomainStore(tmp_path / "case.db")
    counts = Counter()
    menus = []
    notices = []

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        view = ctx.get("time_budget")
        if mode == "disabled":
            assert view is None
        else:
            assert view["remaining_seconds"] == 3600 - clock.seconds
            assert view["finalization_reserve_seconds"] == 300
            assert view["phase"] == ("FINALIZING" if clock.seconds >= 3300 else "INVESTIGATING")
            if view["phase"] == "FINALIZING":
                assert "request" not in menus[-1]
                if "finalization_notice" in ctx:
                    notices.append(role)
        if role == HVA:
            if n == 1:
                return [READ]
            if n == 2:
                return [
                    ("update_claim", {"claims": [{"statement": "Gi1 closed.", "sources": ["E1"]}]})
                ]
            assert n == 3
            if mode not in {"early", "disabled", "stall"}:
                clock.seconds = 3300
            return [
                (
                    "report",
                    {
                        "request_id": "Q1",
                        "coverage": "FULL_MECHANISM",
                        "verdict": "SUPPORTED",
                        "references": ["C1@1"],
                        "reason": "Closed port blocks traffic.",
                    },
                ),
                WAIT,
            ]
        if n == 1:
            append_observation(store, data=b"Gi1 closed")
            return [READ, hypothesis(1)]
        if n == 2:
            clock.seconds = 3299
            return [RECORD_SAMPLE]
        if n == 3:
            return [request(1), WAIT]
        if n == 4:
            assert any(e.get("message", {}).get("verdict") == "SUPPORTED" for e in ctx["events"])
            review = next(
                e["message"] for e in ctx["events"] if e.get("type") == "DIAGNOSTIC_REVIEW"
            )
            if ctx.get("time_budget", {}).get("phase") == "FINALIZING":
                assert "收尾" in review and "建立独立假设" not in review
            else:
                assert "建立独立假设" in review
            return [save(1)]
        assert ctx["projection"]["current_result_ref"] == "R1"
        if mode == "deadline":
            clock.seconds = 3600
            return [("finish_diagnosis", {"results": ["R1"]})]
        if mode == "stall":
            clock.seconds += 1
            assert n < 26
            return [save(1)]
        if mode == "partial":
            return [("finish_diagnosis", {**PARTIAL[1], "results": ["R1"]})]
        return [("finish_diagnosis", {"results": ["R1"]})]

    options = OPTIONS if mode != "disabled" else {"case_timeout_seconds": 3600}
    result, _ = await diagnose(
        store, monkeypatch, respond, menus=menus, output_spec=OUTPUT, **options
    )
    assert result.rendered_answer == "EXAMPLE;Gi1;shutdown"
    assert result.diagnostic_decision == (
        "partial" if mode in {"partial", "deadline", "stall"} else "complete"
    )
    if mode in {"stall", "deadline"}:
        assert result.termination["finalized_by"] == "HOST"
        assert result.termination["reason_code"] == (
            "EXECUTION_LOOP_STALLED" if mode == "stall" else "CASE_DEADLINE_REACHED"
        )
    else:
        assert result.termination["kind"] == "finished"
    assert notices == ([GDA] if mode in {"partial", "complete", "deadline", "stall"} else [])
    assert not any(
        e.get("reason_code") == "MODEL_WIRE_AUTHORITY_CHANGED" for e in result.diagnosis_trace
    )


async def test_restrictions_and_time_reason(tmp_path, monkeypatch, clock):
    store = SQLiteDomainStore(tmp_path / "gate.db")
    count = 0

    def respond(ctx):
        nonlocal count
        count += 1
        if count == 1:
            return [PARTIAL]
        if count == 2:
            assert ctx["projection"]["feedback"][0]["status"] == "FAILED"
            clock.seconds = 3300
            return [hypothesis(1), request(1)]
        assert count == 3 and "finalization_notice" in ctx
        return [PARTIAL]

    result, _ = await diagnose(store, monkeypatch, respond, **OPTIONS)
    assert result.diagnostic_decision == "partial"
    assert [e.get("reason_code") for e in result.diagnosis_trace if e["kind"] == "action"] == [
        "NOT_FINALIZING",
        "FINALIZATION_NO_HYPOTHESIS",
        "FINALIZATION_NO_REQUEST",
        None,
    ]


@pytest.mark.parametrize("k", [1, 2])
async def test_backoff_and_wait(tmp_path, monkeypatch, clock, k):
    store = SQLiteDomainStore(tmp_path / "waiting.db")
    turns = Counter()
    sleep = loop.asyncio.sleep

    async def advance(delay, *args, **kwargs):
        if delay >= 1:
            assert delay <= 1
            clock.seconds = 3300
            delay = 0
        return await sleep(delay, *args, **kwargs)

    monkeypatch.setattr(loop.asyncio, "sleep", advance)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                clock.seconds = 3299
                return [hypothesis(1)]
            if n == 2:
                return [request(1), WAIT]
            assert ctx["time_budget"]["phase"] == "FINALIZING"
            if n == 3:
                assert "finalization_notice" in ctx
                return [WAIT]
            assert n < 7 and "finalization_notice" not in ctx
            if turns[HVA] < 2:
                return [WAIT]
            return [PARTIAL]
        if n == 1:
            return httpx.Response(
                503, headers={"retry-after": "90"}, json={"error": {"message": "busy"}}
            )
        assert "finalization_notice" in ctx
        return [
            (
                "report",
                {
                    "request_id": "Q1",
                    "coverage": "PARTIAL",
                    "verdict": "UNDETERMINED",
                    "reason": "No observation available.",
                },
            ),
            WAIT,
        ]

    result, _ = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=k, **OPTIONS)
    assert result.diagnostic_decision == "partial" and turns[HVA] == 2
    assert sum(e["kind"] == "phase_changed" for e in result.diagnosis_trace) == 1
    assert any(
        e.get("name") == "report" and e["outcome"] == "ACCEPTED" for e in result.diagnosis_trace
    )


async def test_expired_recovery(tmp_path, monkeypatch, clock):
    store = SQLiteDomainStore(tmp_path / "expired.db")
    invoke = loop._invoke

    async def interrupt(*args):
        clock.seconds = 3600
        raise RuntimeError("worker stopped")

    monkeypatch.setattr(loop, "_invoke", interrupt)
    with pytest.raises(RuntimeError, match="worker stopped"):
        await diagnose(
            store, monkeypatch, lambda _: pytest.fail("unexpected model call"), **OPTIONS
        )
    monkeypatch.setattr(loop, "_invoke", invoke)
    reopened = SQLiteDomainStore(store.path)
    assert runtime.recovery_state(reopened, CASE, True) is None
    with reopened.transaction(write=False) as tx:
        assert tx.execution(CASE)[1]["deadline"] == 13600
        assert tx.get(CASE).diagnosis_result is None
        assert tx.get(CASE).status == "STOPPED"
        assert any(
            e.get("reason_code") == "CASE_DEADLINE_REACHED" for e in tx.diagnosis_events(CASE)
        )


async def test_phase_change_at_launch(tmp_path, monkeypatch, clock):
    store = SQLiteDomainStore(tmp_path / "launch.db")
    validate = runtime.validate_runtime_input

    def advance(*args, **kwargs):
        clock.seconds = 3300
        return validate(*args, **kwargs)

    monkeypatch.setattr(runtime, "validate_runtime_input", advance)

    def respond(ctx):
        assert ctx["time_budget"]["phase"] == "FINALIZING"
        assert "finalization_notice" in ctx
        if ctx["capability"] == SCOPING:
            return [("handoff", {"receiver": GDA, "references": []})]
        return [PARTIAL]

    result, wires = await diagnose(store, monkeypatch, respond, root=SCOPING, **OPTIONS)
    assert [w["capability"] for w in wires] == [SCOPING, GDA]
    assert result.diagnostic_decision == "partial"
    assert any(e.get("reason_code") == "MODEL_INPUT_STALE" for e in result.diagnosis_trace)


async def test_blocking_inference(tmp_path, monkeypatch):
    import asyncio
    import json

    store = SQLiteDomainStore(tmp_path / "blocked.db")
    handle = httpx.MockTransport.handle_async_request
    phases = []

    async def block(self, request):
        ctx = json.loads(json.loads(await request.aread())["messages"][-1]["content"])
        if "time_budget" in ctx:
            phases.append(ctx["time_budget"]["phase"])
            if phases[-1] == "INVESTIGATING":
                await asyncio.sleep(10)
        return await handle(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", block)
    result, _ = await diagnose(
        store,
        monkeypatch,
        lambda _: [PARTIAL],
        case_timeout_seconds=4,
        finalization_reserve_seconds=3,
    )
    assert phases == ["INVESTIGATING", "FINALIZING"]
    assert result.termination["kind"] == "finished"


async def test_live_recovery_keeps_deadline_and_phase(tmp_path, monkeypatch, clock):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run = runtime.run_case
    invoke = loop._invoke

    async def interrupt(*args):
        raise RuntimeError("worker stopped")

    async def restart(store, case_id, **kwargs):
        clock.seconds = 3300
        monkeypatch.setattr(loop, "_invoke", interrupt)
        with pytest.raises(RuntimeError, match="worker stopped"):
            await run(store, case_id, **kwargs)
        monkeypatch.setattr(loop, "_invoke", invoke)
        clock.seconds = 3400
        reopened = SQLiteDomainStore(store.path)
        _, _, limits = runtime.recovery_state(reopened, case_id, True)
        assert limits["phase"] == "FINALIZING"
        kwargs.update(recover=True, limits=limits)
        return await run(reopened, case_id, **kwargs)

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        assert ctx["time_budget"]["remaining_seconds"] == 200
        assert "finalization_notice" in ctx
        return [PARTIAL]

    result, _ = await diagnose(store, monkeypatch, respond, **OPTIONS)
    assert result.diagnostic_decision == "partial"
    assert sum(e["kind"] == "phase_changed" for e in result.diagnosis_trace) == 1


@pytest.mark.parametrize(("args", "paths"), [
    ({"results": [], "reason": "Complete", "unresolved": []}, {"unresolved"}),
    ({"results": []}, {"reason", "unresolved"}),
    ({"results": [], "unresolved": ["Unknown path"]}, {"reason"}),
    ({"results": ["R1"], "unresolved": ["Unknown path"]}, {"reason"}),
    ({"results": [], "reason": 42}, {"reason", "unresolved"}),
    ({"results": "invalid"}, {"results"}),
])
async def test_finish_feedback_on_wire(tmp_path, monkeypatch, clock, args, paths):
    store = SQLiteDomainStore(tmp_path / "finish.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            clock.seconds = 3300
            return [("finish_diagnosis", args)]
        assert turns == 2
        assert ctx["projection"]["current_result_ref"] is None
        receipt = ctx["projection"]["feedback"][0]
        assert receipt["status"] == "FAILED"
        messages = {item["path"]: item["message"] for item in receipt["errors"]}
        assert messages.keys() == paths
        if "unresolved" in paths:
            assert "PARTIAL" in messages["unresolved"]
            assert "save_diagnosis" in messages["unresolved"]
        if "reason" in paths and "reason" not in args:
            assert "cannot continue" in messages["reason"]
        return [PARTIAL]

    result, _ = await diagnose(store, monkeypatch, respond, **OPTIONS)
    assert result.diagnostic_decision == "partial"
    assert [e.get("reason_code") for e in result.diagnosis_trace if e["kind"] == "action"] == [
        "INVALID_ACTION", None,
    ]


@pytest.mark.parametrize("mode", ["off", "assist"])
@pytest.mark.parametrize(("action", "reason"), [
    (READ, "REPEATED_READ"),
    (RECORD_SAMPLE, "REPEATED_NO_PROGRESS"),
])
async def test_finalizing_recovery_on_wire(tmp_path, monkeypatch, clock, mode, action, reason):
    store = SQLiteDomainStore(tmp_path / "closing.db")
    submitted = []

    def respond(ctx):
        if len(submitted) == 1:
            append_observation(store)
            clock.seconds = 3300
        assert len(submitted) <= 10
        return [PARTIAL] if len(submitted) == 10 else [action]

    result, wires = await diagnose(
        store, monkeypatch, respond, submitted=submitted, pos_wink=mode, **OPTIONS
    )
    assert result.diagnostic_decision == "partial"
    assert sum("finalization_notice" in ctx for ctx in wires) == 1
    assert "TIME_BUDGET" in submitted[-1]["messages"][0]["content"]
    reasons = {ctx["stall_feedback"]["reason_code"] for ctx in wires if "stall_feedback" in ctx}
    assert reason in reasons
    if mode == "assist":
        assert any("pos_wink" in ctx for ctx in wires)
    for ctx in wires[1:]:
        assert ctx["time_budget"]["phase"] == "FINALIZING"
        hints = [ctx[key].get("guidance", "") for key in
                 ("stall_feedback", "pos_wink", "investigation_feedback") if key in ctx]
        if hints:
            guidance = " ".join(hints)
            assert guidance.count("TIME_BUDGET") == 1
            assert "finish_diagnosis" in guidance
            assert "search_observations" not in guidance
            assert "different investigation strategy" not in guidance
