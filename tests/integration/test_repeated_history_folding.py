"""P1 offline SDK checks with real receipts and persisted checkpoints."""

import json

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, B
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, WAIT, inconclusive

from anthill.context.checkpoint import _digest, _repeat_plan, _valid_boundary, checkpoint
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


async def test_native_history_and_p0_receipts(tmp_path, monkeypatch):
    store, wires, log = await run_reads(tmp_path, monkeypatch, "repeat.db")
    turns = [e["turn"] for e in events(log, "invoked")]
    checkpoints = events(log, "context_checkpoint")
    assert checkpoints
    first = checkpoints[0]
    assert first["before_tokens"] < 1000 and first["tokens"] < first["before_tokens"]
    assert first["state"]["repeated_content_sources"] == {turns[2]: turns[1]}
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        state = checkpoint(tx, CASE, tx.execution(CASE)[0])
    assert state["version"] == 3
    assert state["repeated_content_sources"] == {t: turns[1] for t in turns[2:5]}
    assert state["folded"] == turns[2:5]
    assert not state["light"] and not state["exits"]
    assert len(wires) == 9
    manifest = events(log, "provider_request")[6]["payload"]["presentation"]
    assert manifest["native"] == [turns[0], turns[1], turns[5]]
    assert manifest["folded"] == turns[2:5]
    projection = json.loads(wires[6]["messages"][-1]["content"])["projection"]
    assert [r["turn"] for r in projection["history_index"]] == turns[2:5]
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

    initial = [read("ip addr"), ("query_topology", {}), ("query_topology", {})]
    store, wires, log = await run_reads(
        tmp_path, monkeypatch, "joint.db", counter=pressure,
        script=[initial, *([[A, B]] * 8)],
    )
    turns = [e["turn"] for e in events(log, "invoked")]
    first = events(log, "context_checkpoint")[0]
    assert first["before_tokens"] == 1900
    assert first["state"]["folded"] == [turns[2], turns[0]]
    assert first["state"]["repeated_content_sources"] == {turns[2]: turns[1]}
    for cp in events(log, "context_checkpoint"):
        state = cp["state"]
        assert not set(state["folded"]).intersection(state["repeated_content_sources"].values())
    for r in events(log, "provider_request")[4:]:
        assert turns[1] in r["payload"]["presentation"]["native"]
    assert len(wires) == 9


async def test_no_gain_preserves_native_history(tmp_path, monkeypatch):
    _, _, log = await run_reads(tmp_path, monkeypatch, "plain.db", counter=lambda *_: 100)
    assert not events(log, "context_checkpoint")
    assert events(log, "context_no_gain")


async def test_p0_equivalence(tmp_path, monkeypatch):
    prepare = loop.prepare

    def capacity_only(*args, **kwargs):
        kwargs.pop("repeated_reads", None)
        return prepare(*args, **kwargs)

    with monkeypatch.context() as baseline:
        baseline.setattr(loop, "prepare", capacity_only)
        _, plain, p0 = await run_reads(tmp_path, baseline, "plain.db")
    assert not events(p0, "context_checkpoint")
    _, folded, p1 = await run_reads(tmp_path, monkeypatch, "folded.db")
    assert len(plain) == len(folded) == 9
    for a, b in zip(plain, folded, strict=True):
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
        script = [[A, B, ("query_topology", {})] for _ in range(4)]
    else:
        script.insert(2, [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})])
    _, _, log = await run_reads(
        tmp_path, monkeypatch, variant, texts=texts,
        script=[[read("ip addr")], *script, [WAIT], [WAIT]],
    )
    assert not events(log, "context_checkpoint")


async def test_restart_recalls_original_turn_without_synthetic_calls(tmp_path, monkeypatch):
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
            target.append(row["turn"])
            assert "repeated_content_sources" not in json.dumps(ctx)
            return [("recall_context", {"ref": row["turn"]})]
        if n == 6:
            rows = ctx["projection"]["feedback"][0]["result"]["interactions"]
            assert rows[0]["assistant"] == wires[3]["messages"][-4]
            assert rows[0]["turn"] == target[0]
        return [WAIT]

    def reply(ctx, payload):
        payload["choices"][0]["message"]["content"] = "Exact text retained. " * 10

    monkeypatch.setattr(runtime, "run_case", restart)
    await run_captures(store, monkeypatch, respond, CAPTURE, submitted=wires, wire_reply=reply,
                       provider_options={"provider_input_token_count": count})
    assert len(wires) >= 6
    with store.transaction(write=False) as tx:
        assert len(tx.actions(CASE, target[0])) == 2


async def test_invalid_sources_rejected_even_with_recomputed_digest(tmp_path, monkeypatch):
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


async def test_v2_can_resume_and_upgrade(tmp_path, monkeypatch):
    def pressure(messages, tools):
        if len(messages) == 6 and "history_index" not in messages[-1]["content"]:
            return 1900
        return count(messages, tools)

    store, _, log = await run_reads(
        tmp_path, monkeypatch, "upgrade.db", counter=pressure,
        script=[[("query_topology", {})], [read("ip addr")], *([[A, B]] * 8)],
        texts=[None, *(["Read the same lines. " * 10] * 8)],
    )
    cps = events(log, "context_checkpoint")
    assert cps[0]["state"]["version"] == 2
    assert "repeated_content_sources" not in cps[0]["state"]
    with store.transaction(write=False) as tx:
        state = checkpoint(tx, CASE, tx.execution(CASE)[0])
    assert state["version"] == 3
    assert set(cps[0]["state"]["folded"]) <= set(state["folded"])


async def test_separate_raw_and_projected_eligibility(tmp_path, monkeypatch):
    prepare = loop.prepare
    checked = []

    def verify(tx, case, actor, context, project, cost, **kwargs):
        repeated = kwargs.get("repeated_reads")
        if repeated and not checked:
            view = context["projection"]
            state = checkpoint(tx, case, actor)
            history = tx.history(case, actor)
            turns = [a[0]["turn"] for _, a in history]
            original = _repeat_plan(view, state, history, repeated, [])
            assert original["folded"] == [turns[2]]
            assert not _repeat_plan(view, state, history, repeated, [
                (0, {"turn": turns[2], "kind": "delivery"})
            ])
            assert not _repeat_plan(view, state, history, repeated - {(turns[2], 0)}, [])
            # Same projected locators, distinct archived bytes.
            history[2][1][0]["result"]["text"] = "changed"
            assert not _repeat_plan(view, state, history, repeated, [])
            history = tx.history(case, actor)
            # Same archived reads, but one acquisition is still partly outstanding.
            manifest = view["source_revision"]["presentation"]
            changed = [row if row[0] != turns[2] else [*row[:4], [[1, 2]]]
                       for row in manifest["closed"]]
            revision = {**view["source_revision"], "presentation": {**manifest, "closed": changed}}
            assert not _repeat_plan({**view, "source_revision": revision}, state, history,
                                    repeated, [])
            checked.append(True)
        return prepare(tx, case, actor, context, project, cost, **kwargs)

    monkeypatch.setattr(loop, "prepare", verify)
    await run_reads(tmp_path, monkeypatch, "raw.db")
    assert checked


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
        cps = events(tx.diagnosis_events(CASE), "context_checkpoint")
        assert len({cp["actor"] for cp in cps}) == 2
        for cp in cps:
            for copy, source in cp["state"]["repeated_content_sources"].items():
                assert tx.turn(CASE, copy)[0] == tx.turn(CASE, source)[0] == cp["actor"]
