"""Check the real SQLite write boundary and the offline SDK wire."""

import os
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from json import dumps, loads
from pathlib import Path
from threading import Barrier
from time import time

import pytest
from test_communication_runtime import allow, ask, create, role
from test_runtime_evaluation import (
    CASE,
    GDA,
    HVA,
    RECORD_SAMPLE,
    WAIT,
    append_observation,
    diagnose,
    feedback_from_wire,
)

from anthill.agents.registry import AgentRoleRegistry
from anthill.ctbench import CTBenchCase
from anthill.host.dispatch import dispatch, start
from anthill.host.history import delivered_messages, material_delivered, record_reply
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCP = "diagnosis.scoping"


async def test_public_question_and_same_batch_idempotency(tmp_path, monkeypatch):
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
    from test_runtime_evaluation import CANDIDATE
    request = ("request", {"receiver": HVA, "hypothesis": "H1", "instruction": "Check the symptom."})

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        wire = wires[-1]
        assert ctx["task"] == question
        assert not any(token in dumps(wire) for token in hidden)
        menu = {t["function"]["name"] for t in wire["tools"]}
        assert ("finish_diagnosis" in menu) == (actor == GDA and ctx["instance_handle"] == ctx["owner"])
        if actor == SCP:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE]
            if "handoff" in ctx:
                return [("handoff", {"receiver": GDA, "references": []})]
            if n > 2:
                return [WAIT]
            [result] = feedback_from_wire(ctx, wire)
            pins.append(result["result"]["evidence_refs"][0])
            return [WAIT]
        if actor == HVA:
            assert ctx["owner"] == "A2" and private not in dumps(wire)
            assert len(ctx["events"]) == int(n == 1) and len(ctx["inbound"]) == 1
            if n == 1:
                return [("finish_diagnosis", {"note": "Attempt", "results": ["R99"]})]
            return [WAIT]
        if n == 1:
            return [CANDIDATE, ("inform", {"receiver": SCP, "note": private})]
        n -= 1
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
                   question=public.question)
    assert turns[SCP] == 4 and turns[HVA] == 2 and turns[GDA] >= 3
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        [pin] = pins
        assert pin in material_delivered(tx, CASE, "A1")
        assert all(pin not in material_delivered(tx, CASE, role) for role in ("A2", "A3"))
        assert len(list(delivered_messages(tx, CASE, "A3"))) == 1
        [denied] = [e for e in log if e.get("name") == "finish_diagnosis"]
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
            tx.add_instance(case, "other", fingerprint=roles.get("other").configuration_fingerprint)

    def send(turn, action, *, actor="A1", case=CASE, barrier=None, authorize=allow):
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
        assert tx.relations(CASE) == {original: ("A1", "A3")}
        assert len(tx.pending(CASE, "A3")) == 1
    assert send("order", ask(refs=["b", "a", "b"]))["request_id"] == original
    denied = send("denied", request, authorize=lambda tx, c, a, op, t: op != "disclose")
    assert denied["reason_code"] == "REFERENCE_DENIED"
    for i, action in enumerate((ask(refs=["a"]), ask(content="Check the record. ", refs=["a", "b"]),
                                ask("other", refs=["a", "b"]))):
        assert not send(f"changed-{i}", action)["reused"]
    assert not send("role", request, actor="A2")["reused"]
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
    # Re-create the recorded intent with a new Case-local pin. Never relabel the old DB.
    [pin] = args[0]["references"]
    archive = directory / "state.sqlite3"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        rows = source.execute(
            "SELECT payload FROM diagnosis_events WHERE json_extract(payload,'$.kind')='cognition_committed'"
        )
        [mechanism] = [h["mechanism"] for (raw,) in rows for h in loads(raw)["payload"]["hypotheses"]
                       if f"{h['ref']}@{h['version']}" == pin]
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    turns = Counter()
    adopted = []

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        if actor == GDA and n == 1:
            return [("record_hypotheses", {"hypotheses": [{"mechanism": mechanism}]})]
        if actor == GDA and n <= 4:
            if n == 2:
                adopted.extend(ctx["projection"]["feedback"][0]["result"]["hypotheses"])
            original = args[n - 2]
            return [("request", {"receiver": original["receiver"], "hypothesis": adopted[0],
                                 "instruction": original["content"]})]
        return [WAIT]

    _, wires = await diagnose(store, monkeypatch, respond, question=question)
    case = CASE
    assert all(w["task"] == question for w in wires)
    [receiver] = [w for w in wires if w["capability"] == HVA]
    [msg] = [e["message"] for e in receiver["events"]]
    assert msg["instruction"] == args[0]["content"] and msg["hypothesis"] == adopted[0]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(case)
        calls = [e for e in log if e["kind"] == "action" and e["name"] == "request"]
        assert all(e["request_status"] == "OPEN" and e["outcome"] == "ACCEPTED" for e in calls)
        assert [e["reused"] for e in calls] == [False, True, True]
        assert [e["delivery_status"] for e in calls] == ["PENDING", "DELIVERED", "DELIVERED"]
        assert {e["request_id"] for e in calls} == {msg["message_id"]}
        assert len(list(delivered_messages(tx, case, "A2"))) == 1
        assert sum(e["kind"] == "sent" and e["actor"] == "A1" for e in log) == 1
        assert not any(e.get("outcome") == "REPORTED" for e in log)
    notices = [w["repetition_feedback"] for w in wires if "repetition_feedback" in w]
    assert any(n["count"] == 3 and n["request_id"] == msg["message_id"] for n in notices)
