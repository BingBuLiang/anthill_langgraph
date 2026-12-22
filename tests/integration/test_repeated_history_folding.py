"""Capacity-only offline SDK checks with real receipts and persisted checkpoints."""

import json
from dataclasses import replace

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, B
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, WAIT, inconclusive

from anthill.context.checkpoint import _digest, _valid_boundary, checkpoint
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def count(messages, tools):
    return 100 + sum(len(m.get("content") or "") for m in messages if m["role"] == "assistant")


async def run_reads(tmp_path, monkeypatch, name, *, counter=count, texts=None, script=None):
    store = SQLiteDomainStore(tmp_path / name)
    wires = []
    steps = iter(script or [[read("ip addr")], *([[A, B]] * 8)])

    def reply(ctx, payload):
        if len(wires) > 1:
            content = texts[len(wires) - 2] if texts else "Check the trunk. " * 12
            payload["choices"][0]["message"]["content"] = content

    await run_captures(store, monkeypatch, lambda ctx: next(steps), CAPTURE, submitted=wires,
                       wire_reply=reply, provider_options={"provider_input_token_count": counter})
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    return store, wires, log


def events(log, kind):
    return [e for e in log if e["kind"] == kind]


@pytest.mark.parametrize("percent", [8, 30, 69])
async def test_native_history_and_p0_receipts(tmp_path, monkeypatch, percent):
    prepare = loop.prepare

    def measured(tx, case, actor, context, project, cost, **kwargs):
        def fixed(view):
            return replace(cost(view), tokens=percent * 10, work=1000, hard=1100)

        return prepare(tx, case, actor, context, project, fixed, **kwargs)

    monkeypatch.setattr(loop, "prepare", measured)
    store, wires, log = await run_reads(tmp_path, monkeypatch, "repeat.db")
    turns = [e["turn"] for e in events(log, "invoked")]
    assert not events(log, "context_checkpoint") and not events(log, "context_no_gain")
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        state = checkpoint(tx, CASE, tx.execution(CASE)[0])
    assert state["version"] == 2 and not state["folded"]
    assert not state["light"] and "exits" not in state
    assert len(wires) == 9
    manifest = events(log, "provider_request")[6]["payload"]["presentation"]
    assert manifest["native"] == turns[:6] and not manifest["folded"]
    rows = [json.loads(m["content"])["result"] for m in wires[6]["messages"] if m["role"] == "tool"]
    assert len(rows) == 11
    assert rows[0]["restore"] == {"observation": "O1", "byte_range": [0, 34]}
    for i, row in enumerate(rows[1:9]):
        assert row["restore"] == {"observation": "O1", "byte_range": [0, 16 if i % 2 else 8]}
    assert rows[-2]["text"] == "command\n"
    assert rows[-1]["text_segments"] == [{"byte_range": [8, 16], "text": "version\n"}]
    assert rows[-1]["covered_by"] == ["window:O1:0:8"]
    assert sum(e.get("reason_code") == BLOCK for e in events(log, "action")) == 6
    assert events(log, "stopped")[0]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_pressure_and_repeats_share_checkpoint(tmp_path, monkeypatch):
    def pressure(messages, tools):
        last = json.loads(messages[-1]["content"])
        index = last["projection"].get("history_index", [])
        if not last.get("stall_feedback"):
            return 100
        if any(row["actions"][0]["name"] == "read_cli" for row in index):
            return count(messages, tools)
        return 1750 if index else 1900

    initial = [read("ip addr"), ("query_topology", {"purpose": "Check links."}), ("query_topology", {"purpose": "Check links."})]
    store, wires, log = await run_reads(
        tmp_path, monkeypatch, "joint.db", counter=pressure,
        script=[initial, *([[A, B]] * 8)],
    )
    turns = [e["turn"] for e in events(log, "invoked")]
    first = events(log, "context_checkpoint")[0]
    assert first["before_tokens"] == 1900
    assert first["state"]["folded"] == [turns[0]]
    assert "repeated_content_sources" not in first["state"]
    for r in events(log, "provider_request")[4:]:
        assert turns[1] in r["payload"]["presentation"]["native"]
    assert len(wires) == 9


async def test_no_gain_preserves_native_history(tmp_path, monkeypatch):
    _, _, log = await run_reads(tmp_path, monkeypatch, "plain.db", counter=lambda *_: 100)
    assert not events(log, "context_checkpoint")
    assert not events(log, "context_no_gain")


async def test_p0_equivalence(tmp_path, monkeypatch):
    with monkeypatch.context() as baseline:
        _, plain, p0 = await run_reads(tmp_path, baseline, "plain.db", counter=lambda *_: 100)
    assert not events(p0, "context_checkpoint")
    _, repeated, p1 = await run_reads(tmp_path, monkeypatch, "folded.db")
    assert len(plain) == len(repeated) == 9
    for a, b in zip(plain, repeated, strict=True):
        left, right = (json.loads(w["messages"][-1]["content"]) for w in (a, b))
        for k in ("repetition_feedback", "stall_feedback", "remaining_budget"):
            assert left.get(k) == right.get(k)
    for kind, fields in [
        ("material_delivered", ("raw_spans", "refs")),
        ("action", ("outcome", "reason_code", "name")),
        ("stopped", ("outcome", "reason_code")),
    ]:
        assert [[e.get(k) for k in fields] for e in events(p0, kind)] == [
            [e.get(k) for k in fields] for e in events(p1, kind)
        ]


@pytest.mark.parametrize("variant", ["digits", "order", "mixed", "progress"])
async def test_protect_distinct_interactions(tmp_path, monkeypatch, variant):
    script = [[A, B] for _ in range(4)]
    texts = ["VRID 6"] * 7
    if variant == "digits":
        texts = [f"VRID {i}" for i in range(7)]
    elif variant == "order":
        script[1] = [B, A]
        script.pop()
    elif variant == "mixed":
        script = [[A, B, ("query_topology", {"purpose": "Check links."})] for _ in range(4)]
    else:
        script.insert(2, [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})])
    _, _, log = await run_reads(
        tmp_path, monkeypatch, variant, texts=texts,
        script=[[read("ip addr")], *script, [WAIT], [WAIT]],
    )
    assert not events(log, "context_checkpoint")


@pytest.fixture
def legacy_v3(monkeypatch):
    """Persist a legacy snapshot after four turns without a production repeat planner."""
    prepare = loop.prepare

    def seed(tx, case, actor, context, project, cost, **kwargs):
        revision = context["projection"]["source_revision"]
        units = revision["units"]
        state = checkpoint(tx, case, actor)
        if len(units) == 4 and not state["folded"]:
            journal = list(tx.actor_events(case, actor, kinds=("response", "action", "delivery")))
            source, copy = units[1][0], units[2][0]
            state.pop("checkpoint_ref")
            state.update(version=3, boundary=journal[-1][0], folded=[copy],
                         repeated_content_sources={copy: source})
            state["checkpoint_ref"] = _digest(case, actor, state)[:24]
            snapshot = {k: revision[k] for k in ("case", "topology", "execution", "units")}
            snapshot["dependencies"] = revision.get("dependencies", [])
            initial = cost(context)
            tx.record(case, kind="context_checkpoint", actor=actor, state=state,
                      source_boundary=snapshot, before_tokens=initial.tokens,
                      input_digest=initial.wire_digest,
                      digest=_digest(case, actor, [state, snapshot, initial.wire_digest]))
            view = project(tx, case, actor, tx.history(case, actor), events=context["events"])
            view.pop("skill_catalog", None)
            context = {**context, "projection": view}
        return prepare(tx, case, actor, context, project, cost, **kwargs)

    monkeypatch.setattr(loop, "prepare", seed)


async def test_restart_recalls_original_turn_without_synthetic_calls(tmp_path, monkeypatch, legacy_v3):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    wires = []
    run, dispatch = runtime.run_case, loop.dispatch
    target = []

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if tx.invocation(case, turn)["basis"]["presentation"]["folded"]:
            raise RuntimeError("interrupt after v3")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupt after v3"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n < 5:
            return [A, B]
        if n == 5:
            [row] = ctx["projection"]["history_index"]
            assert all("restore" in action["result"] for action in row["actions"])
            target.append(row["turn"])
            assert "repeated_content_sources" not in json.dumps(ctx)
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": row["turn"]})]
        if n == 6:
            recalled = ctx["projection"]["feedback"][0]["result"]
            rows = recalled["actions"]
            original = wires[3]["messages"][-4]
            assert rows[0]["assistant"] == original["content"]
            assert [r["arguments"] for r in rows[1:]] == [
                json.loads(c["function"]["arguments"]) for c in original["tool_calls"]
            ]
            assert recalled["ref"] == "T3"
        return [WAIT]

    def reply(ctx, payload):
        payload["choices"][0]["message"]["content"] = "Exact text retained. " * 10

    monkeypatch.setattr(runtime, "run_case", restart)
    await run_captures(store, monkeypatch, respond, CAPTURE, submitted=wires, wire_reply=reply,
                       provider_options={"provider_input_token_count": count})
    assert len(wires) >= 6
    with store.transaction(write=False) as tx:
        assert len(tx.actions(CASE, target[0])) == 2


async def test_invalid_sources_rejected_even_with_recomputed_digest(tmp_path, monkeypatch, legacy_v3):
    store, _, log = await run_reads(tmp_path, monkeypatch, "tamper.db")
    turns = [e["turn"] for e in events(log, "invoked")]
    cp = events(log, "context_checkpoint")[-1]
    state = cp["state"]
    units = cp["source_boundary"]["units"]
    actor = cp["actor"]
    with store.transaction() as tx:
        journal = [(i, e) for i, e in tx.actor_events(CASE, actor) if i <= state["boundary"]]
        assert _valid_boundary(tx, CASE, actor, journal, state, units)
        for source in ("nonexistent", turns[0], turns[2], turns[3], turns[5]):
            links = {**state["repeated_content_sources"], turns[2]: source}
            bad = {**state, "repeated_content_sources": links}
            assert not _valid_boundary(tx, CASE, actor, journal, bad, units)
        assert not _valid_boundary(tx, CASE, actor, journal, {**state, "version": 2}, units)
        assert not _valid_boundary(tx, CASE, actor, journal, {
            **state, "folded": [turns[1], *state["folded"]]
        }, units)
        bad.pop("checkpoint_ref")
        bad["checkpoint_ref"] = _digest(CASE, actor, bad)[:24]
        digest = _digest(CASE, actor, [bad, cp["source_boundary"], cp["input_digest"]])
        tx.record(CASE, **{**cp, "state": bad, "digest": digest})
        assert checkpoint(tx, CASE, actor) == state


async def test_v2_resumes_without_repeat_upgrade(tmp_path, monkeypatch):
    def pressure(messages, tools):
        if len(messages) == 6 and "history_index" not in messages[-1]["content"]:
            return 1900
        return count(messages, tools)

    store, _, log = await run_reads(
        tmp_path, monkeypatch, "upgrade.db", counter=pressure,
        script=[[("query_topology", {"purpose": "Check links."})], [read("ip addr")], *([[A, B]] * 8)],
        texts=[None, *(["Read the same lines. " * 10] * 8)],
    )
    cps = events(log, "context_checkpoint")
    assert cps[0]["state"]["version"] == 2
    assert "repeated_content_sources" not in cps[0]["state"]
    with store.transaction(write=False) as tx:
        state = checkpoint(tx, CASE, tx.execution(CASE)[0])
    assert state["version"] == 2
    assert state["folded"] == cps[0]["state"]["folded"]


async def test_verifiers_do_not_share_content_sources(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "instances.db")
    counts = {}

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] = n = counts.get(actor, 0) + 1
        if ctx["capability"] == GDA:
            if n == 1:
                return [read("ip addr"), hypotheses(2)]
            if n == 2:
                return [request("H1", "Investigate."), request("H2", "Check."), WAIT]
            return [WAIT]
        if n <= 5:
            return [A, B]
        return [inconclusive(ctx["inbound"][0], "Insufficient evidence."), WAIT]

    def reply(ctx, payload):
        payload["choices"][0]["message"]["content"] = "Same analysis. " * 10

    await run_captures(store, monkeypatch, respond, CAPTURE, wire_reply=reply,
                       provider_options={"provider_input_token_count": count})
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert not events(log, "context_checkpoint")
        actors = {e["actor"] for e in events(log, "action") if e["name"] == "read_observation"}
        assert len(actors) == 2
        for actor in actors:
            for receipt in events(log, "material_delivered"):
                if receipt["actor"] == actor:
                    assert all(tx.turn(CASE, turn)[0] == actor for turn, _, _ in receipt.get("origins", ()))
