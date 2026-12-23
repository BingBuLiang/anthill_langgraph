"""Protocol failures at the native SDK boundary, without live inference."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_scoping_handoff import PARTIAL, SCOPE

from anthill.context.decision_history import reconstruct
from anthill.host import loop
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def leak(name, field):
    return (
        f'<assessment>private attempt</assessment>\n<{name}">\n'
        f'<parameter name="{field}">secret</parameter>\n</{name}>'
    )


def replace(payload, content):
    payload["choices"][0].update(
        finish_reason="stop",
        message={"role": "assistant", "content": content},
    )


def events(store):
    with store.transaction(write=False) as tx:
        return tx.diagnosis_events(CASE)


async def test_handoff_limit_and_native_history(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "handoff.db")
    submitted = []
    texts = [leak("handoff", "receiver").split("</parameter>")[0] + "</｜｜DSML｜｜ parameter>"] + [
        leak("handoff", "receiver")
    ] * 3

    def wire(ctx, payload):
        if len(submitted) > 1:
            replace(payload, texts[len(submitted) - 2])

    _, wires = await diagnose(
        store,
        monkeypatch,
        lambda _: [query()],
        root=SCOPE,
        submitted=submitted,
        wire_reply=wire,
        quotas={BudgetResource.LLM_REGULAR_CALL: 3},
    )
    log = events(store)
    assert len(wires) == 5
    assert [ctx["handoff"]["attempt"] for ctx in wires[2:]] == [1, 2, 3]
    assert [ctx["protocol_feedback"]["tool_name"] for ctx in wires[2:]] == ["handoff"] * 3
    assert log[-1]["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    failures = [e for e in log if e["kind"] == "model_failure"]
    assert len(failures) == 4
    for e in failures:
        assert (e["reason_code"], e["cause_code"], e["finish_reason"], e["tool_name"]) == (
            "INVALID_MODEL_OUTPUT",
            "TOOL_CALL_IN_CONTENT",
            "stop",
            "handoff",
        )
        assert any(
            d["kind"] == "provider_response" and d["payload"]["turn"] == e["turn"] for d in log
        )
    assert [e["name"] for e in log if e["kind"] == "action"] == ["query_topology"]
    assert sum(e["kind"] == "response" for e in log) == 1
    with store.transaction(write=False) as tx:
        assert len(tx.history(CASE, failures[0]["actor"])) == 1
        [decision] = reconstruct(tx, CASE, failures[0]["actor"]).turns
        assert decision.actions[0]["name"] == "query_topology"
        for failure in failures:
            assert tx.turn(CASE, failure["turn"]) == (failure["actor"], None, True)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == 5
        assert ledger.used[BudgetResource.LLM_REGULAR_CALL] == 2
        assert ledger.used[BudgetResource.LLM_TOKEN] == 125
        assert not ledger.reservations
    for body in submitted[1:]:
        messages = body["messages"]
        assert [m["role"] for m in messages if m["role"] in ("assistant", "tool")] == [
            "assistant",
            "tool",
        ]
        assert all(
            text not in m.get("content", "") for text in texts for m in messages if m.get("content")
        )
        assert "<parameter " not in messages[-1]["content"]


async def test_scoping_exploration_and_recovery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    steps = iter([[WAIT], [query()], [WAIT], [PARTIAL]])

    submitted = []

    def wire(ctx, payload):
        if len(submitted) == 1:
            replace(payload, leak("record_topology", "sources"))

    _, wires = await diagnose(
        store,
        monkeypatch,
        lambda c: next(steps) if c["capability"] == SCOPE else [WAIT],
        root=SCOPE,
        submitted=submitted,
        wire_reply=wire,
    )
    assert wires[1]["protocol_feedback"]["tool_name"] == "record_topology"
    assert "handoff" not in wires[1]
    assert all("protocol_feedback" not in c for c in wires[2:])


@pytest.mark.parametrize("name, field", [("query_topology", "purpose"), ("save_diagnosis", "kind")])
async def test_owner_quiescence(tmp_path, monkeypatch, name, field):
    store = SQLiteDomainStore(tmp_path / "quiet.db")
    _, wires = await diagnose(
        store,
        monkeypatch,
        lambda _: [WAIT],
        wire_reply=lambda c, p: replace(p, leak(name, field)),
    )
    log = events(store)
    assert len(wires) == 2 and "protocol_feedback" in wires[1]
    assert wires[1]["protocol_feedback"]["tool_name"] == name
    assert sum(e["kind"] == "quiescence" for e in log) == 1
    assert log[-1]["reason_code"] == "GLOBAL_QUIESCENCE"
    assert not any(e["kind"] in ("response", "action", "retry") for e in log)


@pytest.mark.parametrize("verifier", [False, True])
async def test_last_correction_is_charged(tmp_path, monkeypatch, verifier):
    store = SQLiteDomainStore(tmp_path / "boundary.db")
    turns = {}
    limit = loop.NO_PROGRESS_LIMIT

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] = n = turns.get(actor, 0) + 1
        if verifier and ctx["capability"] == GDA:
            if n == 1:
                return [hypotheses(1)]
            if n == 2:
                return [request("H1", "Check the path."), WAIT]
            return [WAIT]
        assert "protocol_feedback" not in ctx
        return [query()]

    def wire(ctx, payload):
        if turns[ctx["instance_handle"]] == limit + 1:
            replace(
                payload,
                leak("report", "request_id") if verifier else leak("finish_diagnosis", "results"),
            )

    await diagnose(
        store, monkeypatch, respond, wire_reply=wire, quotas={BudgetResource.LLM_CALL: 60}
    )
    log = events(store)
    failures = [e for e in log if e["kind"] == "model_failure"]
    assert len(failures) == (2 if verifier else 1)
    for failure in failures:
        invocations = [e for e in log if e["kind"] == "invoked" and e["actor"] == failure["actor"]]
        assert [e.get("no_progress_rounds", 0) for e in invocations[1:]] == list(range(limit))
        assert invocations[-1]["turn"] == failure["turn"]
        assert any(
            e.get("reason_code") == "EXECUTION_LOOP_STALLED" and e["actor"] == failure["actor"]
            for e in log
        )
    assert sum(e["kind"] == "request_reassigned" for e in log) == int(verifier)
    assert not any(e.get("name") in ("report", "finish_diagnosis") for e in log)


async def test_failed_report_does_not_close_or_wake(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "report.db")
    steps = iter([[hypotheses(1)], [request("H1", "Verify it."), WAIT], [WAIT]])

    def wire(ctx, payload):
        if ctx["capability"] == HVA:
            replace(payload, leak("report", "request_id"))

    _, wires = await diagnose(
        store,
        monkeypatch,
        lambda c: [WAIT] if c["capability"] == HVA else next(steps),
        wire_reply=wire,
    )
    log = events(store)
    [failure] = [e for e in log if e["kind"] == "model_failure"]
    assert failure["tool_name"] == "report"
    assert any(
        e["kind"] == "delivery" and e["turn"] == failure["turn"] and e["confirmed"] for e in log
    )
    assert not any("protocol_feedback" in c for c in wires)
    assert not any(e["kind"] in ("agent_failed", "request_reassigned") for e in log)
    assert sum(e["kind"] == "quiescence" for e in log) == 1
    assert any(e.get("reason_code") == "GLOBAL_QUIESCENCE" for e in log)
    assert [e["reason_code"] for e in log if e["kind"] == "closed"] == ["CASE_TERMINAL"]


def test_only_standalone_offered_structure():
    from anthill.host.tools import detect_tool_call_in_content

    menu = [
        {"function": {"name": "future", "parameters": {"properties": {"arg": {}}}}},
        {"function": {"name": "empty", "parameters": {}}},
    ]

    def detect(text, finish="stop", calls=None):
        return detect_tool_call_in_content(
            {"content": text, "tool_calls": calls}, finish, menu=menu
        )

    block = '<future>\n<parameter name="arg">value</parameter>\n</future>'
    assert detect(block) == "future"
    assert detect(leak("future", "arg")) == "future"
    for text in (
        None,
        "Use future next",
        f"Example:\n{block}",
        f"> {block}",
        f"```xml\n{block}\n```",
        f"{block}\nother",
        leak("hidden", "arg"),
        leak("empty", "arg"),
        leak("future", "missing"),
        block.replace("</future>", "</other>"),
        *(f"<{tag}>\n{block}\n</{tag}>" for tag in ("plan", "gap", "assessment")),
    ):
        assert detect(text) is None
    assert detect(block, "length") is None
    assert detect(block, calls=[{"id": "real"}]) is None


async def test_scoping_idle_and_successful_native_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "idle.db")
    limit = loop.STALL_ROUNDS + loop.SCOPING_CORRECTIONS

    def wire(ctx, payload):
        if ctx["capability"] == SCOPE:
            if "handoff" in ctx:
                payload["choices"][0]["message"]["content"] = leak("handoff", "receiver")
            else:
                replace(payload, leak("record_topology", "sources"))

    _, wires = await diagnose(
        store,
        monkeypatch,
        lambda c: [PARTIAL] if "handoff" in c else [WAIT],
        wire_reply=wire,
        root=SCOPE,
    )
    assert wires[limit]["handoff"]["reason_code"] == "SCOPING_STALLED"
    assert wires[limit + 1]["capability"] == GDA
    assert "protocol_feedback" not in wires[limit + 1]
    log = events(store)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert [e.get("no_progress_rounds", 0) for e in turns[:limit]] == list(range(limit))
    assert sum(e["kind"] == "model_failure" for e in log) == limit
    assert sum(e.get("name") == "handoff" and e["outcome"] == "ACCEPTED" for e in log) == 1


async def test_guarded_read_failure_on_last_correction(tmp_path, monkeypatch):
    from test_host_read_loop import CAPTURE, A

    store = SQLiteDomainStore(tmp_path / "read.db")
    submitted = []

    def wire(ctx, payload):
        if len(submitted) == loop.NO_PROGRESS_LIMIT + 1:
            replace(payload, leak("read_observation", "observation"))

    await run_captures(
        store,
        monkeypatch,
        lambda _: [read("ip addr") if len(submitted) == 1 else A],
        CAPTURE,
        submitted=submitted,
        wire_reply=wire,
    )
    log = events(store)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert [e["blocked_rounds"] for e in turns if e.get("read_guard")] == list(
        range(loop.READ_RECOVERY_ROUNDS)
    )
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    assert any(e["kind"] == "material_delivered" and e["turn"] == turns[-1]["turn"] for e in log)
    assert [e["turn"] for e in log if e["kind"] == "model_failure"] == [turns[-1]["turn"]]


async def test_q87_full_native_replay(tmp_path, monkeypatch):
    from anthill.evidence.raw_outputs import RawOutputStore

    root = Path(".anthill_runs/session-20261223-011753/20261223-014318-Q87")
    if not root.is_dir():
        pytest.skip("Private Q87 archive unavailable")

    def sdk(n, kind):
        return json.loads((root / "sdk" / f"{n:04}-{kind}.json").read_bytes())["body"]

    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as db:
        rows = [json.loads(v) for (v,) in db.execute("SELECT payload FROM observations")]
        original = [
            json.loads(v)
            for (v,) in db.execute("SELECT payload FROM diagnosis_events ORDER BY sequence")
        ]
    raw = RawOutputStore(root / "state.sqlite3.raw_outputs", rows[0]["case_id"])
    captures, platforms = {}, {}
    for row in rows:
        device = row["device"]
        platforms[device] = row["payload"]["platform"]
        ref = next(r for r in row["raw_output_refs"] if r["stream"] == "stdout")
        captures.setdefault(device, {})[row["request"]["command"]] = raw.read_capture(
            ref["digest"],
            ref["captured_bytes"],
            account=lambda _: None,
        ).decode()

    submitted = []
    store = SQLiteDomainStore(tmp_path / "q87.db")
    question = json.loads(sdk(1, "request")["messages"][-1]["content"])["task"]

    def replay(ctx, payload):
        payload["choices"] = sdk(len(submitted), "response")["choices"]

    _, wires, reads = await run_captures(
        store,
        monkeypatch,
        lambda _: [],
        captures,
        platforms=platforms,
        root=SCOPE,
        question=question,
        submitted=submitted,
        wire_reply=replay,
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.NETWORK_READ: 50},
    )
    log = events(store)

    def actions(journal):
        return [
            (e["name"], e["outcome"], e.get("reason_code"))
            for e in journal
            if e["kind"] == "action"
        ]

    assert len(reads) == len(rows) == 34
    assert actions(log) == actions(original)
    assert [e["tool_name"] for e in log if e["kind"] == "model_failure"] == ["handoff"] * 4
    assert log[-1]["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    assert len(wires) == 23
    for attempt, wire in enumerate(wires[20:], 1):
        assert wire["protocol_feedback"]["tool_name"] == "handoff"
        assert wire["handoff"]["attempt"] == attempt
        assert '<handoff">' not in str(submitted[19 + attempt]["messages"])
    with store.transaction(write=False) as tx:
        turns = reconstruct(tx, CASE, "A1").turns
        assert len(turns) == 19
        for i, turn in enumerate(turns, 1):
            message = sdk(i, "response")["choices"][0]["message"]
            assert turn.message["tool_calls"] == message["tool_calls"]
            assert turn.message.get("content") == message.get("content")


@pytest.mark.parametrize("failed", [(), (8, 9), (16,)])
async def test_scoping_guard_charges_each_failed_attempt_once(tmp_path, monkeypatch, failed):
    from test_host_read_loop import CAPTURE, A

    store = SQLiteDomainStore(tmp_path / "guard.db")
    submitted = []

    def respond(ctx):
        if "handoff" in ctx:
            return [PARTIAL]
        if ctx["capability"] == GDA:
            return [WAIT]
        return [read("ip addr") if len(submitted) == 1 else A]

    def wire(ctx, payload):
        if len(submitted) in failed:
            replace(payload, leak("read_observation", "observation"))

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, CAPTURE, root=SCOPE, submitted=submitted, wire_reply=wire
    )
    turns = [e for e in events(store) if e["kind"] == "invoked"]
    assert [e["blocked_rounds"] for e in turns if e.get("read_guard")] == list(
        range(loop.READ_RECOVERY_ROUNDS)
    )
    assert [i for i, ctx in enumerate(wires, 1) if "protocol_feedback" in ctx] == [
        n + 1 for n in failed if n < len(wires)
    ]
    assert [e.get("no_progress_rounds", 0) for e in turns[1:]] == list(
        range(loop.NO_PROGRESS_LIMIT)
    )
    assert events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
