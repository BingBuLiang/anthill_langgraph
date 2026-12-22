"""Receipt-ordered history on the actual offline SDK transport."""

import os
import sqlite3
from collections import Counter
from json import loads
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace

import pytest
from test_interaction_c0_native_wire import response
from test_runtime_evaluation import (
    CANDIDATE,
    CASE,
    GDA,
    HVA,
    WAIT,
    diagnose,
    feedback_from_wire,
    inconclusive,
)
from test_runtime_provider import install_transport

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import current_epochs
from anthill.context.projection import load_context
from anthill.host.executor import runtime_hooks
from anthill.host.history import delivered_messages
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"


def suspended_verifier(store):
    # These disclosure tests start with a known recipient, independent of REQUEST routing.
    from anthill.host.instances import create_agent

    with store.transaction() as tx:
        owner, _ = tx.execution(CASE)
        task_id = tx.instances(CASE)[owner]["task_id"]
        verifier = create_agent(tx, CASE, AgentRoleRegistry.from_package().get(HVA), task_id=task_id, hypothesis_id="hyp:fixture")
        assert tx.change_status(CASE, verifier.agent_id, "RUNNING", "SUSPENDED")
        return verifier.agent_id


def historical_messages(wire):
    pending, messages = [], []
    for row in wire["messages"][1:-1]:
        if row["role"] == "tool":
            assert pending.pop(0) == row["tool_call_id"]
            continue
        assert not pending
        if row["role"] == "assistant":
            pending = [call["id"] for call in row.get("tool_calls", ())]
            continue
        assert row["role"] == "user"
        envelope = loads(row["content"])
        assert set(envelope) == {"historical_events"}
        messages.extend(e["message"] for e in envelope["historical_events"] if "message" in e)
    assert not pending
    return messages


def recall(ref, kind="message"):
    return "recall_context", {"purpose": "Recheck prior findings.", "ref": ref}


async def test_deliveries_survive_truncation_and_closed_requests(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "history.db")
    wires, turns, ids = [], Counter(), {}
    received = {role: [] for role in (SCOPING, GDA, HVA)}

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        prior = historical_messages(wires[-1])
        assert prior == received[actor]
        new = [e["message"] for e in ctx["events"] if "message" in e]
        assert not {m["message_id"] for m in prior} & {m["message_id"] for m in new}
        received[actor].extend(new)
        feedback = feedback_from_wire(ctx, wires[-1])
        if actor == SCOPING:
            return [("handoff", {"receiver": GDA, "references": []})]
        if actor == HVA:
            if n == 1:
                assert [m.get("instruction", m.get("note")) for m in new] == ["Check A", "Note B"]
                assert all(m["sender"] == ctx["owner"] for m in new)
                ids["first"], ids["note"] = [m["message_id"] for m in new]
                return [recall(ids["first"]), recall(ids["handoff"])]
            if n == 2:
                success, denied = feedback
                assert success["result"]["messages"] == prior[:1]
                assert denied["reason_code"] == "RECALL_UNAVAILABLE"
                assert "Start with the two observations." not in str(wires[-1])
                return [recall(success["turn"], "interaction")]
            if n == 4:
                [last] = new
                assert last["instruction"] == "Check C" and last["sender"] == ctx["owner"]
                ids["last"] = last["message_id"]
                assert ctx["inbound"] == [ids["last"]]
                return [inconclusive(ids["last"], "Reviewed 1. Limits remain."), WAIT]
            assert ctx["inbound"] == [ids["first"]]
            assert feedback[0]["result"]["actions"][0]["message_id"] == ids["first"]
            return [inconclusive(ref, f"Reviewed {i}. Limits remain.")
                    for i, ref in enumerate(ctx["inbound"])] + [WAIT]
        if n == 1:
            ids["handoff"] = new[0]["message_id"]
            return [WAIT]  # Truncated after receipt, before recording a reply.
        if n == 2:
            assert [m["primitive"] for m in prior] == ["HANDOFF"]
            assert all(row["role"] != "assistant" for row in wires[-1]["messages"])
            return [CANDIDATE]
        if n == 3:
            return [(name, {"receiver": HVA, **({"note": content} if name == "inform" else {"hypothesis": "H1", "instruction": content})}) for name, content in
                    (("request", "Check A"), ("inform", "Note B"), ("request", "Check C"))] + [WAIT]
        if n == 4:
            assert [m["request_id"] for m in new] == [ids["first"]]
            assert len(ctx["outbound"]) == 1
            return [WAIT]
        assert not ctx["outbound"]
        if n == 5:
            assert [m["request_id"] for m in new] == [ids["last"]]
            return [recall(ids["note"]), recall(new[0]["message_id"])]
        if n == 6:
            assert [m["primitive"] for m in prior] == ["HANDOFF", "REPORT", "REPORT"]
            assert feedback[0]["result"]["messages"] == received[HVA][1:2]
            assert feedback[1]["result"]["in_historical_events"]
            assert prior[2]["message_id"] == feedback[1]["result"]["target"]["ref"]
            assert "Limits remain." in prior[1]["reason"]
        return [WAIT]

    def truncate(ctx, payload):
        if ctx["capability"] == GDA and turns[GDA] == 1:
            payload["choices"][0]["finish_reason"] = "length"

    await diagnose(store, monkeypatch, respond, submitted=wires, root=SCOPING,
                   wire_reply=truncate)
    assert turns[GDA] >= 6 and turns[HVA] == 4
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        for actor, row in tx.instances(CASE).items():
            messages = received[row["capability"]]
            assert [ref for ref, _ in delivered_messages(tx, CASE, actor)] == [
                m["message_id"] for m in messages
            ]
        assert all("messages" not in e.get("result", {}) for e in tx.diagnosis_events(CASE)
                   if e.get("name") == "recall_context")


def copy_history_fixture(source, db):
    """Fork only non-topology state. Never migrate or write an archived Case."""
    from anthill.infrastructure.storage.sqlite_schema import SCHEMA, SCHEMA_VERSION
    source.backup(db)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("DROP TABLE topology_edges")
    db.execute("DROP TABLE topology_nodes")
    for statement in SCHEMA.split(";"):
        if statement.strip().startswith("CREATE TABLE topology_"):
            db.execute(statement)
    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@pytest.mark.parametrize(("turn", "sources"), [(45, [44]), (58, [52, 54, 56]), (68, [44, 66])])
async def test_q37_sdk_history(tmp_path, monkeypatch, turn, sources):
    root = os.environ.get("ANTHILL_TRACE_ROOT")
    if not root:
        pytest.skip("Set ANTHILL_TRACE_ROOT to the CTBench archive directory.")
    directory = Path(root).resolve() / "20261214-095450-Q37"

    def original(n):
        return loads((directory / f"sdk/{n:04}-request.json").read_text())["body"]

    expected = [e["message"] for n in sources
                for e in loads(original(n)["messages"][-1]["content"])["events"]]
    old = original(turn)
    assert not historical_messages(old)
    assert all(not any(m["content"] in (item.get("content") or "") for item in old["messages"])
               for m in expected)
    archive, replay = directory / "state.sqlite3", tmp_path / "state.sqlite3"
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as source:
        with sqlite3.connect(replay) as db:
            copy_history_fixture(source, db)
            case, = db.execute("SELECT case_id FROM cases").fetchone()
            cutoff, actor = db.execute("""
                SELECT sequence,json_extract(payload,'$.actor') FROM diagnosis_events
                WHERE json_extract(payload,'$.kind')='invoked' ORDER BY sequence LIMIT 1 OFFSET ?
            """, (turn - 1,)).fetchone()
            db.execute("DELETE FROM diagnosis_events WHERE sequence>=?", (cutoff,))
            db.execute("""
                DELETE FROM model_turns WHERE rowid IN
                (SELECT rowid FROM model_turns ORDER BY rowid LIMIT -1 OFFSET ?)
            """, (turn - 1,))
    copytree(directory / "state.sqlite3.raw_outputs", tmp_path / "state.sqlite3.raw_outputs")
    store = SQLiteDomainStore(replay)
    roles = AgentRoleRegistry.from_package()
    with store.transaction(write=False) as tx:
        hooks = runtime_hooks(
            roles=roles,
            read_gateway=lambda *_: SimpleNamespace(replay_commands=lambda *a, **kw: ()),
             epochs=current_epochs(tx, case), store=store,
            allow_model_raw_output=True,
        )
        context = load_context(
            tx, case, actor, roles, hooks["authorize"], hooks["resolve"], hooks["project"],
        )
        assert not context["events"]
    wires = []

    async def upstream(request):
        wires.append(loads(request.content))
        return response(WAIT)

    install_transport(monkeypatch, upstream)
    model = OpenAIStructuredModel(
        DiagnosisTrace(case, None), api_key="offline-test-token-987654321",
        base_url="https://mock.invalid/v1", model="offline", roles=roles,
    )
    _, _, _, confirmed, _ = await model.invoke(roles.get(actor), context, old["tools"], 8192)
    assert not confirmed
    [wire] = wires
    messages = historical_messages(wire)
    assert len(messages) == len(expected)
    for actual, source in zip(messages, expected, strict=True):
        for key in ("message_id", "primitive", "sender", "receiver", "request_id"):
            assert actual[key] == source[key]
        if source["primitive"] == "REPORT":
            # These archived reports rely solely on retired, unresolvable pins.
            assert actual["body_withheld"] and "content" not in actual
            assert source["content"] not in str(messages)
        else:
            assert actual["content"] == source["content"]
        assert set(actual["references"]) <= set(source["references"])


async def test_receipt_limits_history_and_recall_after_authority_changes(tmp_path, monkeypatch):
    from test_runtime_evaluation import FACT, append_observation

    from anthill.host import runtime
    from anthill.host.history import material_delivered

    store = SQLiteDomainStore(tmp_path / "partial.db")
    turns, pins, wires = Counter(), [], []
    other = "ev:another:state"

    def narrow(**kwargs):
        hooks = runtime_hooks(**kwargs)
        resolve = hooks["resolve"]

        def policy(tx, case, actor, ref):
            if tx.instances(case)[actor]["capability"] == HVA and ref == pins[1]:
                return None
            return resolve(tx, case, actor, ref)

        hooks["resolve"] = policy
        return hooks

    monkeypatch.setattr(runtime, "runtime_hooks", narrow)

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = feedback_from_wire(ctx, wires[-1])
        if actor == GDA:
            if n == 1:
                for fact in (FACT, other):
                    append_observation(store, fact)
                return [("record_evidence", {"observation_id": oid, "line_ranges": [[1,1]]}) for oid in ("O1","O2")]
            if n == 2:
                suspended_verifier(store)
                pins.extend(row["result"]["evidence_refs"][0] for row in feedback)
                return [("inform", {"receiver": HVA, "note": "Compare.", "references": pins}), WAIT]
            return [WAIT]
        history = historical_messages(wires[-1])
        request = (history[0] if history else ctx["events"][0]["message"])["message_id"]
        if n == 1:
            assert not history
            assert ctx["events"][0]["message"]["references"] == pins[:1]
            with store.transaction(write=False) as tx:
                assert not list(delivered_messages(tx, CASE, ctx["instance_handle"]))
                assert tx.message(CASE, request)["references"] == pins
            return [recall(request)]
        [message] = history
        assert message["body_withheld"] and "note" not in message
        assert message["references_withheld"]
        assert feedback[0]["result"]["messages"] == history
        if n == 2:
            assert message["references"] == message["source_only_refs"] == pins[:1]
            with store.transaction() as tx:
                tx.record(CASE, kind="runtime_epochs",config_epoch="withdrawn",state_epoch="changed")
            return [recall(request)]
        assert not message["references"]
        assert pins[0] not in str(wires[-1]["messages"][1:-1])
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert turns[HVA] == 3
    with store.transaction(write=False) as tx:
        assert not set(pins) & material_delivered(tx, CASE, "A2")
        [(_, shown)] = delivered_messages(tx, CASE, "A2")
        assert shown == pins[:1]
