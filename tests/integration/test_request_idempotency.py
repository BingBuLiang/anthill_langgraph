"""Check the real SQLite write boundary and the offline SDK wire."""

import os
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from json import dumps, loads
from pathlib import Path
from shutil import copytree
from threading import Barrier
from time import time
from types import SimpleNamespace

import httpx
import pytest
from test_interaction_history_completion import copy_history_fixture
from test_communication_runtime import allow, ask, create, role
from test_interaction_c0_native_wire import response
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
    feedback_from_wire,
)
from test_runtime_provider import install_transport

from anthill.agents.registry import AgentRoleRegistry
from anthill.ctbench import CTBenchCase
from anthill.evidence.epochs import current_epochs
from anthill.host.dispatch import dispatch, start
from anthill.host.executor import runtime_hooks, validate_runtime_input
from anthill.host.history import delivered_messages, material_delivered, record_reply
from anthill.host.loop import run_case
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCP = "diagnosis.scoping"


@pytest.mark.parametrize("workbench", [True, False])
async def test_public_question_and_same_batch_idempotency(tmp_path, monkeypatch, workbench):
    path = tmp_path / "question.json"
    question = ("EXAMPLE cannot reach 192.0.2.10.\nCategories: route faults and port faults.\n"
                "Inspect EXAMPLE only. Do not change configuration. Output one fault per line.")
    hidden = ["hidden-root-cause", "internal-score-key", "private-injection-log"]
    path.write_text(dumps({
        "question_number": 1, "scenario_id": "00000000-0000-4000-8000-000000000001",
        "question": {"text": question, "answer": hidden[0]},
        "scoring": hidden[1], "injections": hidden[2],
    }))
    public = CTBenchCase.load(path)
    store = SQLiteDomainStore(tmp_path / "shared.db")
    turns, wires, pins = Counter(), [], []
    private = "Private handoff details."
    request = ask(HVA, "Check the symptom.")

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        wire = wires[-1]
        assert ctx["task"] == question
        assert not any(token in dumps(wire) for token in hidden)
        menu = {t["function"]["name"] for t in wire["tools"]}
        assert ("finish" in menu) == (actor == GDA)
        if actor == SCP:
            if n == 1:
                append_observation(store)
                return [INSPECT]
            [result] = feedback_from_wire(ctx, wire)
            pins.append(result["result"]["material_ref"])
            return [("handoff", {"receiver": GDA, "content": private})]
        if actor == HVA:
            assert ctx["owner"] == GDA and private not in dumps(wire)
            assert len(ctx["events"]) == int(n == 1) and len(ctx["inbound"]) == 1
            if n == 1:
                return [("finish", {"note": "Attempt", "results": ["result:x"]})]
            return [WAIT]
        if n == 1:
            return [request] * 3
        if n == 2:
            rows = feedback_from_wire(ctx, wire)
            assert [r["reused"] for r in rows] == [False, True, True]
            assert all(r["delivery_status"] == "PENDING" for r in rows)
            assert len({r["request_id"] for r in rows}) == 1
            assert len(ctx["outbound"]) == 1 and ctx["repetition_feedback"]["count"] == 3
            return [request]
        if n == 3:
            [row] = feedback_from_wire(ctx, wire)
            assert row["reused"] and row["delivery_status"] == "DELIVERED"
            assert ctx["repetition_feedback"]["count"] == 4
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCP, submitted=wires,
                   question=public.question, workbench_enabled=workbench)
    assert turns[SCP] == 2 and turns[HVA] == 2 and turns[GDA] >= 3
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        [pin] = pins
        assert pin in material_delivered(tx, CASE, SCP)
        assert all(pin not in material_delivered(tx, CASE, role) for role in (GDA, HVA))
        assert len(list(delivered_messages(tx, CASE, HVA))) == 1
        [denied] = [e for e in log if e.get("name") == "finish"]
        assert denied["outcome"] == "REJECTED"
        assert not any(e.get("outcome") == "REPORTED" for e in log)


def test_exact_bindings_close_reopen_and_concurrent_writers(tmp_path):
    store = SQLiteDomainStore(tmp_path / "race.db")
    roles = AgentRoleRegistry(map(role, ("origin", "worker", "other")))
    versions = {"a": "a@1", "b": "b@1"}
    for case in (CASE, "another"):
        create(store, case)
        with store.transaction() as tx:
            start(tx, case, "origin", roles, allow, {"deadline": time() + 60}, {})
            tx.add_instance(case, "other")

    def send(turn, action, *, actor="origin", case=CASE, barrier=None, authorize=allow):
        name, args = action
        if barrier:
            barrier.wait(timeout=10)
        with store.transaction() as tx:
            tx.claim_turn(case, actor, turn)
            tx.record(case, kind="invoked", actor=actor, turn=turn, selected=[], basis=None)
            record_reply(tx, case, actor, turn, {"role": "assistant", "tool_calls": [{
                "id": turn, "type": "function", "function": {"name": name, "arguments": dumps(args)}
            }]})
            row = dispatch(tx, case, turn, 0, roles=roles, authorize=authorize,
                           resolve=lambda *args: versions.get(args[-1]))
            tx.end_turn(case, turn)
            return row

    request = ask(refs=["a", "b"])
    barrier = Barrier(3)
    with ThreadPoolExecutor(3) as pool:
        rows = list(pool.map(lambda i: send(str(i), request, barrier=barrier), range(3)))
    [original] = {r["request_id"] for r in rows}
    assert sum(r["reused"] for r in rows) == 2
    with store.transaction() as tx:
        assert tx.relations(CASE) == {original: ("origin", "worker")}
        assert len(tx.pending(CASE, "worker")) == 1
    assert send("order", ask(refs=["b", "a", "b"]))["request_id"] == original
    denied = send("denied", request, authorize=lambda tx, c, a, op, t: op != "disclose")
    assert denied["reason_code"] == "REFERENCE_DENIED"
    for i, action in enumerate((ask(refs=["a"]), ask(content="Check the record. ", refs=["a", "b"]),
                                ask("other", refs=["a", "b"]))):
        assert not send(f"changed-{i}", action)["reused"]
    assert not send("role", request, actor="other")["reused"]
    assert not send("case", request, case="another")["reused"]
    versions["a"] = "a@2"
    assert not send("updated", request)["reused"]
    versions["a"] = "a@1"
    assert send("cancel", ("cancel_request", {"request_id": original}))["outcome"] == "ACCEPTED"
    assert send("again", request)["request_id"] != original


async def test_q37_three_recorded_requests_one_delivery(tmp_path, monkeypatch):
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT for the Q37 SDK archive.")
    directory = Path(root).resolve() / "20261214-095450-Q37"
    question = loads((directory / "public_question.json").read_text())["question"]
    responses = [loads((directory / f"sdk/{n:04}-response.json").read_text())["body"]
                 for n in (51, 53, 55)]
    args = [loads(r["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
            for r in responses]
    assert args[0] == args[1] == args[2]
    archive, replay = directory / "state.sqlite3", tmp_path / "state.sqlite3"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as db:
            copy_history_fixture(source, db)
            case, limits = db.execute("SELECT case_id,limits FROM cases").fetchone()
            count = db.execute("SELECT count(*) FROM messages WHERE primitive='REQUEST'")
            assert count.fetchone() == (3,)
            cutoff, revision = db.execute("""
                SELECT sequence,json_extract(payload,'$.basis.case') FROM diagnosis_events
                WHERE json_extract(payload,'$.kind')='invoked' ORDER BY sequence LIMIT 1 OFFSET 50
            """).fetchone()
            db.execute("DELETE FROM inbox WHERE sequence>=?", (cutoff,))
            db.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            db.execute("DELETE FROM messages WHERE primitive IN ('REQUEST','REPORT')")
            db.execute("DELETE FROM model_turns WHERE rowid IN "
                       "(SELECT rowid FROM model_turns ORDER BY rowid LIMIT -1 OFFSET 50)")
            db.execute("DELETE FROM instances WHERE capability=?", (HVA,))
            db.execute("UPDATE instances SET status='RUNNING',ready=1 WHERE capability=?", (GDA,))
            db.execute("""
                UPDATE cases SET revision=?,
                    payload=json_set(payload,'$.status','RUNNING','$.revision',?), limits=?
            """, (revision, revision, dumps(loads(limits) | {"deadline": time() + 60})))
            # Allow only a short mocked continuation on the disposable branch.
            db.execute("UPDATE budget_ledgers SET payload=json_set(payload,'$.limits.LLM_CALL',88)")
    copytree(directory / "state.sqlite3.raw_outputs", tmp_path / "state.sqlite3.raw_outputs")
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        hooks = runtime_hooks(
            roles=roles, capabilities=None, epochs=current_epochs(tx, case), store=store,
            read_gateway=lambda *_: SimpleNamespace(replay_commands=lambda *a, **kw: ()),
            allow_model_raw_output=True, workbench_enabled=False,
        )
    wires = []

    async def upstream(request):
        ctx = loads(loads(request.content)["messages"][-1]["content"])
        wires.append(ctx)
        n = sum(w["capability"] == GDA for w in wires)
        if ctx["capability"] == GDA and n <= 3:
            return httpx.Response(200, json=responses[n - 1])
        return response(WAIT)

    install_transport(monkeypatch, upstream)
    model = OpenAIStructuredModel(
        DiagnosisTrace(case, None), api_key="offline-test-token-987654321",
        base_url="https://mock.invalid/v1", model="offline", roles=roles,
        validate_input=lambda ctx: validate_runtime_input(
            store, case, ctx, hooks["resolve"], hooks["authorize"], project=hooks["project"],
        ),
    )
    await run_case(store, case, root=GDA, roles=roles, invoke=model.invoke,
                   limits={}, quotas={}, **hooks)
    assert all(w["task"] == question for w in wires)
    [receiver] = [w for w in wires if w["capability"] == HVA]
    [msg] = [e["message"] for e in receiver["events"]]
    assert msg["content"] == args[0]["content"] and msg["references"] == args[0]["references"]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(case)
        calls = [e for e in log if e["kind"] == "action" and e["name"] == "request"]
        assert all(e["request_status"] == "OPEN" and e["outcome"] == "ACCEPTED" for e in calls)
        assert [e["reused"] for e in calls] == [False, True, True]
        assert [e["delivery_status"] for e in calls] == ["PENDING", "DELIVERED", "DELIVERED"]
        assert {e["request_id"] for e in calls} == {msg["message_id"]}
        assert len(list(delivered_messages(tx, case, HVA))) == 1
        assert sum(e["kind"] == "sent" and e["actor"] == GDA for e in log) == 1
        assert not any(e.get("outcome") == "REPORTED" for e in log)
    notices = [w["repetition_feedback"] for w in wires if "repetition_feedback" in w]
    assert any(n["count"] == 3 and n["request_id"] == msg["message_id"] for n in notices)
