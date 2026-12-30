"""Read-only replay. The SDK artifact is parsed JSON, not the original HTTP buffer."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.context.checkpoint import prepare
from anthill.context.decision_history import Delivery, History, Receipt, reconstruct
from anthill.context.decision_projection import DecisionInputs, freeze_decisions
from anthill.context.decision_selection import select
from anthill.context.decision_source import decision_inputs
from anthill.context.projection import load_context, model_input, validate_projection
from anthill.context.working_set_facts import read_attempts
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.executor import runtime_hooks
from anthill.host.history import covered_spans, projected_results, raw_spans, search_index
from anthill.host.loop import _no_progress_rounds, _read_guard, _read_inputs
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import DomainTransaction

RUNS = {"20261222-030432-Q37": range(124, 131), "20261222-104715-Q37": range(130, 135)}
ACTOR = "A2"


def identity(row):
    return row["actor"], row["turn"], row["attempt"], row["wire_sha256"]


def calls(message):
    return [
        {**c, "function": {**c["function"], "arguments": json.loads(c["function"]["arguments"])}}
        for c in message.get("tool_calls", [])
    ]


def proof_inputs(tx, case, artifacts):
    """Match an actual feedback ACK to its exact native pair in the same successful input."""
    turns = {t.turn: t for t in reconstruct(tx, case, ACTOR).turns}
    attempts = {a.turn: a for a in read_attempts(tx, case, ACTOR, require_protection=True)}
    sequences = {
        (e["turn"], e["ordinal"]): seq for seq, e in tx.actor_events(case, ACTOR, kinds=("action",))
    }
    deliveries, revisions = [], {}
    for e in tx.diagnosis_events(case):
        if e["kind"] != "provider_response" or e["payload"]["actor"] != ACTOR:
            continue
        response = e["payload"]
        key = identity(response)
        request, body = artifacts[key]
        messages = body["messages"]
        ctx = json.loads(messages[-1]["content"])
        current = turns[response["turn"]]
        # Only compare sources for which revision and scope are recorded.
        if current.actions and all(a["name"] == "read_observation" for a in current.actions):
            sources = [a.get("result", {}).get("_source_digest") for a in current.actions]
            if all(sources):
                revisions[current.turn] = json.dumps(
                    [ctx["readable_devices"], request["role"], sources, body["tools"]],
                    sort_keys=True,
                )
        ack = response.get("acknowledged_feedback", [])
        if not ack:
            continue
        origins = {origin for origin, _ in ack}
        assert len(origins) == 1
        (origin,) = origins
        t = turns[origin]
        native = request["presentation"]["native"]
        positions = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
        assert len(native) == len(positions) and native.count(origin) == 1
        index = positions[native.index(origin)]
        reply = messages[index]
        assert reply.get("content") == t.message.get("content")
        assert calls(reply) == calls(t.message)
        receipts = []
        for _, i in ack:
            call = t.message["tool_calls"][i]
            action = t.actions[i]
            wire = messages[index + i + 1]
            assert wire["role"] == "tool" and wire["tool_call_id"] == call["id"]
            tool = json.loads(wire["content"])
            assert (tool["name"], tool["outcome"]) == (action["name"], action["outcome"])
            assert tool.get("reason_code") == action.get("reason_code")
            receipts.append(Receipt(i, call["id"], sequences[origin, i]))
        material = None
        if origin in revisions:
            before, after = attempts[origin].actual, attempts[current.turn].actual
            ranges = [
                s
                for s in after.spans
                if any(
                    a["result"]["observation_id"] == s.source.observation_id
                    and s.start <= a["result"]["start_byte"] < a["result"]["end_byte"] <= s.end
                    for a in t.actions
                )
            ]
            if len(ranges) == len(t.actions) and not (after - before):
                material = "unchanged"
        deliveries.append(
            Delivery(
                (case, ACTOR), origin, str(key), tuple(receipts), reply.get("content"), material
            )
        )
    return DecisionInputs(frozenset(turns), frozenset(), tuple(deliveries), revisions)


def check_o19(tx, case, projection, raw):
    pin = "window:O19:0:4437"
    refs = projection["material_refs"]
    parts = projected_results(
        projection,
        lambda: search_index(e for _, e in tx.actor_events(case, ACTOR, kinds=("action",))),
    )
    slices = raw_spans(tx, case, parts, refs)
    assert slices[0]["O19", "stdout"] == [(0, 4437, raw)]
    assert pin in covered_spans(tx, case, slices, refs)


def replay(tx, case, artifacts, request, number, first_run, invocation):
    inputs = proof_inputs(tx, case, artifacts)
    roles = AgentRoleRegistry.from_package()
    hooks = runtime_hooks(
        roles=roles,
        read_gateway=None,
        store=True,
        allow_model_raw_output=True,
        decision_source=lambda *_: inputs,
    )
    project = hooks["project"]
    ctx = load_context(tx, case, ACTOR, roles, hooks["authorize"], hooks["resolve"], project)
    body = artifacts[identity(request)][1]
    messages = body["messages"]
    original = json.loads(messages[-1]["content"])
    assert original["instance_handle"] == ACTOR
    for name in ("remaining_budget", "stall_feedback"):
        if name in original:
            ctx[name] = original[name]
    backend = OpenAIStructuredModel(
        Mock(),
        roles=roles,
        api_key="offline_key",
        base_url="https://api.deepseek.com",
        model=request["model"],
        deepseek_thinking=body["thinking"]["type"] == "enabled",
    )
    manifest = request["presentation"]
    limit = manifest["input_limit"] + manifest["output_reserve"] + manifest["safety_reserve"]

    def render(context):
        return backend._render(
            roles.get(ctx["capability"]),
            messages[0]["content"],
            model_input(context),
            body["tools"],
            limit,
        )

    result = prepare(tx, case, ACTOR, ctx, project, lambda c: render(c)[0])
    cost, candidate, _, _, _, rev = render(result)
    validate_projection(
        tx,
        case,
        ACTOR,
        ctx["owner"],
        model_input(result),
        hooks["resolve"],
        hooks["authorize"],
        project,
    )
    assert not cost.blocked and cost.hard == manifest["input_limit"]
    decisions = rev.decisions
    choice, coverage = decisions.selection, rev.coverage
    turns = decisions.history.turns
    assert len(turns) == len(manifest["native"]) == (number - (60 if first_run else 26))
    assert [t.turn for t in turns] == manifest["native"]
    assert coverage.independent | coverage.omitted == {group.key for group in choice.m}
    assert len(choice.m) == len(coverage.independent) + len(coverage.omitted)
    native = [m for m in candidate["messages"] if m["role"] == "assistant"]
    by_key = {t.turn: t for t in turns}
    exits = sum(
        m.get("content") != by_key[k].message.get("content")
        for m, (k, _) in zip(native, rev["units"], strict=True)
    )
    stats = [
        len(turns),
        choice.units,
        len(native),
        len(choice.protected),
        len(choice.m),
        len(choice.h),
        len(coverage.independent),
        len(coverage.omitted),
        exits,
    ]
    history = tx.history(case, ACTOR)
    task = tx.instances(case)[ACTOR]["task_id"]
    facts = _read_inputs(tx, case, ACTOR, history)
    basis = invocation["basis"]
    assert all(
        basis.get(k) == rev.get(k) for k in ("case", "execution", "topology", "dependencies")
    )
    rounds = _no_progress_rounds(tx, case, ACTOR, task, history, basis, invocation["menu"], facts)
    assert rounds == invocation["no_progress_rounds"]
    assert rounds == _no_progress_rounds(
        tx, case, ACTOR, task, history, rev, invocation["menu"], facts
    )
    guard = _read_guard(tx, case, ACTOR, task, basis, history=history, inputs=facts)
    assert guard == _read_guard(tx, case, ACTOR, task, rev, history=history, inputs=facts)
    assert ctx.get("investigation_feedback") == original.get("investigation_feedback")
    expected = original.get("repetition_feedback")
    if first_run and number == 130:
        # A pre-purpose request fails today's ReadObservation schema. It loses
        # only the optional echo of the selector, in either display mode.
        expected = expected.copy()
        assert expected.pop("arguments") == {"observation": "O19", "lines": [1, 63]}
    assert ctx.get("repetition_feedback") == expected
    positions = [manifest["native"].index(k) + 1 for k, _ in rev["units"]]
    print(
        number,
        stats,
        positions,
        len(messages),
        len(candidate["messages"]),
        cost.size,
        rounds,
        flush=True,
    )
    assert choice.units == len(turns)
    assert choice.h == tuple(manifest["native"][-5:])
    assert len(native) == 5
    assert positions == list(range(len(turns) - 4, len(turns) + 1))
    assert "investigation_memory" not in result["projection"]
    assert "current_investigation" not in result["projection"]
    assert [m["role"] for m in candidate["messages"] if m["role"] == "user"] == ["user"]
    assert "investigation_memory" not in candidate["messages"][-1]["content"]
    if not first_run:
        repeated = turns[103:]
        for t in repeated:
            assert not t.boundary and t.task == turns[103].task
            assert t.execution == turns[103].execution
            assert t.message["content"] == turns[103].message["content"]
            assert [c["function"] for c in calls(t.message)] == [
                c["function"] for c in calls(turns[103].message)
            ]
            assert [c["function"]["arguments"]["observation"] for c in calls(t.message)] == [
                "O25",
                "O26",
            ]
            assert all(c["function"]["arguments"]["purpose"] for c in calls(t.message))
            if t is turns[-1]:
                assert not t.ready
            else:
                assert t.ready and t.deliveries[0].material == "unchanged"
                assert inputs.revisions[t.turn] == inputs.revisions[turns[103].turn]
            if number == 134 and t is turns[-1]:
                assert all(a["reason_code"] == "REPEATED_READ_NO_NEW_MATERIAL" for a in t.actions)
            else:
                assert all(
                    a["outcome"] == "EXECUTED" and a["result"]["_redelivered"] for a in t.actions
                )
                assert [{k: v for k, v in a.items() if k != "turn"} for a in t.actions] == [
                    {k: v for k, v in a.items() if k != "turn"} for a in turns[103].actions
                ]
    assert not choice.m and not exits and choice.protected == (turns[-1].turn,)
    assert rev["presentation"]["resident"] == manifest["resident"]
    if first_run:
        row = tx.observation(case, "O19")
        (ref,) = [s for s in row.raw_output_refs if s.stream == "stdout"]
        raw = tx.raw_outputs(case).read_capture(
            ref.digest, ref.captured_bytes, account=lambda _: None
        )
        assert len(raw) == 4437 and sha256(raw).hexdigest() == ref.digest
        check_o19(tx, case, {**original["projection"], "native_history": messages[1:-1]}, raw)
        check_o19(tx, case, result["projection"], raw)
        (origin,) = [k for k, _, pin in manifest["origins"] if pin == "window:O19:0:4437"]
        assert any(
            "window:O19:0:4437" in e.get("raw_spans", ())
            for _, e in tx.actor_events(case, ACTOR, kinds=("material_delivered",))
        )
        if origin not in choice.protected:
            detached = project(
                tx,
                case,
                ACTOR,
                history,
                events=ctx["events"],
                state={
                    "_request": rev.request,
                    "_decisions": decisions,
                    "folded": [origin],
                    "light": False,
                    "pending": {},
                    "compact": [],
                },
            )
            assert origin not in dict(detached["source_revision"]["units"])
            check_o19(tx, case, detached, raw)
    else:
        assert {"E14", "E15"} <= {
            e["version_ref"] for e in original["projection"]["evidence_index"]
        }
        if number == 134:
            assert len(messages) == 321


@pytest.mark.parametrize("run", RUNS)
def test_archived_requests(run):
    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / run
    if not root.is_dir():
        pytest.skip("Private Q37 trace unavailable")
    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as archive:
        (case,) = [r[0] for r in archive.execute("select case_id from cases")]
        events = [
            (seq, json.loads(v))
            for seq, v in archive.execute(
                "select sequence,payload from diagnosis_events order by sequence"
            )
        ]
        requests = [e["payload"] for _, e in events if e["kind"] == "provider_request"]
        artifacts = {}
        for i, request in enumerate(requests, 1):
            data = json.loads((root / "sdk" / f"{i:04}-request.json").read_bytes())
            assert data["body_sha256"] == request["wire_sha256"]
            assert data["body_bytes"] == request["request_bytes"]
            assert identity(request) not in artifacts
            artifacts[identity(request)] = request, data["body"]
        for number in RUNS[run]:
            request = requests[number - 1]
            assert request["actor"] == ACTOR
            responses = [
                e["payload"]
                for _, e in events
                if e["kind"] == "provider_response" and identity(e["payload"]) == identity(request)
            ]
            receipts = [
                e
                for _, e in events
                if e["kind"] == "material_delivered"
                and e["turn"] == request["turn"]
                and e["actor"] == ACTOR
            ]
            if number == 134:
                assert not responses and not receipts
                assert any(
                    e["kind"] == "provider_failure"
                    and e["payload"].get("wire_sha256") == request["wire_sha256"]
                    and e["payload"]["reason_code"] == "CANCELLED"
                    for _, e in events
                )
            else:
                assert len(responses) == len(receipts) == 1
                assert {row[-1] for row in request["presentation"]["resident"]} <= set(
                    receipts[0]["raw_spans"]
                )

            (cut,) = [
                seq for seq, e in events if e["kind"] == "invoked" and e["turn"] == request["turn"]
            ]
            # These tails contain only reads. No later task, evidence or ledger edits.
            assert all(
                e["name"] == "read_observation"
                for seq, e in events
                if seq >= cut and e["kind"] == "action"
            )
            with closing(sqlite3.connect(":memory:")) as db:
                archive.backup(db)
                db.row_factory = sqlite3.Row
                db.execute("delete from diagnosis_events where sequence>=?", (cut,))
                db.execute("""delete from model_turns where turn not in
                    (select json_extract(payload,'$.turn') from diagnosis_events
                    where json_extract(payload,'$.kind')='invoked')""")
                db.execute("""create index by_turn on diagnosis_events
                    (case_id, json_extract(payload,'$.turn'),json_extract(payload,'$.kind'))""")
                # Undo only the final STOPPED transition in this disposable copy.
                invocation = next(e for seq, e in events if seq == cut)
                version = invocation["basis"]["case"]
                assert db.execute("select revision from cases").fetchone()[0] == version + 1
                assert any(seq > cut and e["kind"] == "stopped" for seq, e in events)
                db.execute(
                    """update cases set revision=?,payload=json_set(
                    payload,'$.revision',?,'$.status','RUNNING')""",
                    (version, version),
                )
                assert DomainTransaction(db).change_status(case, ACTOR, "DONE", "RUNNING")
                db.execute("pragma query_only=on")
                tx = DomainTransaction(
                    db, raw_for=lambda c: RawOutputStore(root / "state.sqlite3.raw_outputs", c)
                )
                replay(
                    tx, case, artifacts, request, number, run.startswith("20261222-03"), invocation
                )


def check_prefixes(tx, case, requests):
    # Replay selection, not past C snapshots: never count a later response as an earlier ACK.
    for actor in {r["actor"] for r in requests}:
        inputs = decision_inputs(tx, case, actor)
        turns = freeze_decisions(tx, case, actor, inputs).history.turns
        recorded = [r["turn"] for r in requests if r["actor"] == actor]
        assert recorded == [t.turn for t in turns]
        assert not inputs.forced
        seen = set()
        for i, current in enumerate(turns):
            prefix = tuple(
                replace(t, deliveries=tuple(
                    d for d in t.deliveries if json.loads(d.attempt)[0] in seen
                ))
                for t in turns[:i]
            )
            choice = select(History(current.task, prefix), authorized=seen, revisions={})
            finished = [t.turn for t in prefix if t.finished and t.task == current.task]
            assert choice.h == tuple(finished[-4:])
            assert {t.turn for t in prefix if not t.ready} <= set(choice.protected)
            assert len(choice.m) <= 8
            assert {g.key[0] for g in choice.m} <= seen.difference(choice.h, choice.protected)
            assert all(g.task == current.task for g in choice.m)
            seen.add(current.turn)


def check_wire(messages, decisions):
    choice = decisions.selection
    assert len(choice.h) == 4 and len(choice.m) == 8
    assert [m["role"] for m in messages[:2]] == ["system", "user"]
    memory = json.loads(messages[1]["content"])
    assert memory["notice"] and len(memory["investigation_memory"]) == 8
    assert messages[-1]["role"] == "user"
    view = json.loads(messages[-1]["content"])["projection"]
    assert not {
        "investigation_memory", "investigation_guidance", "current_investigation",
        "prior_investigation", "latest_diagnostic_state",
    }.intersection(view)
    keys = set(choice.h).union(choice.protected)
    originals = [t for t in decisions.history.turns if t.turn in keys and t.finished]
    assert len(originals) == 4
    history = iter(messages[2:-1])
    for turn in originals:
        reply = next(history)
        while reply["role"] == "user":
            assert json.loads(reply["content"])["historical_events"]
            reply = next(history)
        assert reply["role"] == "assistant"
        assert reply.get("content") == turn.message.get("content")
        assert reply.get("tool_calls") == turn.message.get("tool_calls")
        for call in reply.get("tool_calls", []):
            receipt = next(history)
            assert receipt["role"] == "tool" and receipt["tool_call_id"] == call["id"]
            result = json.loads(receipt["content"])
            if "observation_id" in result:
                assert not {"text", "stdout", "body"}.intersection(result)
    assert not list(history)
    seen = set()
    for body in view["observation_bodies"]:
        start, end = body["line_range"]
        lines = {(body["observation_id"], body["stream"], n) for n in range(start, end + 1)}
        assert lines and seen.isdisjoint(lines)
        seen.update(lines)
    assert seen


@pytest.mark.parametrize(
    "run,actor,count",
    [("20261226-102503-Q1", "A3", 73), ("20261226-123715-Q1", "A2", 84)],
)
async def test_q1_windows_and_final_snapshot(monkeypatch, run, actor, count):
    from tests.integration.test_decision_projection import wire

    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / run
    if not root.is_dir():
        pytest.skip("Private Q1 trace unavailable")
    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        tx = DomainTransaction(
            db, raw_for=lambda c: RawOutputStore(root / "state.sqlite3.raw_outputs", c)
        )
        (case,) = [r[0] for r in db.execute("select case_id from cases")]
        events = tx.diagnosis_events(case)
        requests = [e["payload"] for e in events if e["kind"] == "provider_request"]
        assert len(requests) == count and requests[-1]["actor"] == actor
        check_prefixes(tx, case, requests)
        # Only reuse the archived menu. The final committed state is not the last pre-call state.
        old = json.loads((root / "sdk" / f"{count:04}-request.json").read_bytes())
        assert old["body_sha256"] == requests[-1]["wire_sha256"]
        roles = AgentRoleRegistry.from_package()
        hooks = runtime_hooks(
            roles=roles, read_gateway=None, store=True, allow_model_raw_output=True,
            decision_source=decision_inputs,
        )
        authorize, resolve, project = hooks["authorize"], hooks["resolve"], hooks["project"]
        ctx = load_context(tx, case, actor, roles, authorize, resolve, project)

        def verify(restored):
            validate_projection(tx, case, actor, ctx["owner"], restored, resolve, authorize, project)

        body = await wire(
            monkeypatch, model_input(ctx), verify=verify, tools=old["body"]["tools"]
        )
        check_wire(body["messages"], ctx["projection"]["source_revision"].decisions)
        assert tx.diagnosis_events(case) == events


def test_q37_failed_attempt_has_no_delivery():
    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261225-095515-Q37"
    if not root.is_dir():
        pytest.skip("Private failed Q37 trace unavailable")
    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        events = [json.loads(row[0]) for row in db.execute("select payload from diagnosis_events")]
    (request,) = [e["payload"] for e in events if e["kind"] == "provider_request"]
    (failure,) = [e["payload"] for e in events if e["kind"] == "provider_failure"]
    assert failure["wire_sha256"] == request["wire_sha256"]
    assert not any(e["kind"] in {"provider_response", "material_delivered"} for e in events)


def test_q37_0056_exact_runs():
    """Replay the decision prefix with the archived C, tools, prompt and native receipts."""
    from anthill.context.decision_projection import Decisions, investigation

    root = Path(os.environ.get("ANTHILL_TRACE_ROOT", ".anthill/ctbench")) / "20261227-204927-Q37"
    if not root.is_dir():
        pytest.skip("Private Q37 trace unavailable")
    old = json.loads((root / "sdk/0056-request.json").read_bytes())
    body = old["body"]
    messages = body["messages"]
    ctx = json.loads(messages[-1]["content"])
    actor = ctx["instance_handle"]
    uri = (root / "state.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        tx = DomainTransaction(
            db, raw_for=lambda c: RawOutputStore(root / "state.sqlite3.raw_outputs", c)
        )
        case, = [r[0] for r in db.execute("select case_id from cases")]
        requests = [e["payload"] for e in tx.diagnosis_events(case)
                    if e["kind"] == "provider_request"]
        request = requests[55]
        assert request["wire_sha256"] == old["body_sha256"]
        inputs = decision_inputs(tx, case, actor)
        turns = freeze_decisions(tx, case, actor, inputs).history.turns
    seen = {r["turn"] for r in requests[:55] if r["actor"] == actor}
    prefix = tuple(replace(t, deliveries=tuple(
        d for d in t.deliveries if json.loads(d.attempt)[0] in seen
    )) for t in turns if t.turn in seen)
    assert len(prefix) == len(seen) == 31
    history = History(next(t.task for t in turns if t.turn == request["turn"]), prefix)
    authorized = inputs.authorized & seen
    choice = select(history, authorized=authorized, revisions=inputs.revisions,
                    forced=inputs.forced & seen)
    native = {t.turn: t.message for t in prefix if t.turn in choice.h + choice.protected}
    assert list(native) == request["presentation"]["native"] == list(choice.h)
    assert len(native) == 4
    for original, wire in zip(native.values(), messages[2:-1:2], strict=True):
        assert original["content"] == wire["content"] and calls(original) == calls(wire)
    fields, coverage = investigation(Decisions(history, choice, authorized), native)
    assert len(coverage.independent) == 8 and not coverage.omitted
    assert "last_assessment_and_gap" not in fields
    last = ctx["projection"].pop("last_assessment_and_gap")
    ctx["projection"].update(fields, native_history=messages[2:-1])
    roles = AgentRoleRegistry.from_package()
    backend = OpenAIStructuredModel(
        Mock(), roles=roles, api_key=None, base_url="https://api.deepseek.com",
        model=body["model"], deepseek_thinking=body["thinking"]["type"] == "enabled",
    )
    manifest = request["presentation"]
    limit = manifest["input_limit"] + manifest["output_reserve"] + manifest["safety_reserve"]
    cost, rendered, *_ = backend._render(
        roles.get(ctx["capability"]), messages[0]["content"], ctx, body["tools"], limit,
    )
    assert not cost.blocked
    after = rendered["messages"]
    assert after[2:-1] == messages[2:-1]
    memory = json.loads(after[1]["content"])["investigation_memory"]
    assert [row["turn"] for row in memory] == [f"T{i}" for i in (6, 7, 8, 10, 11, 12, 13, 14)]
    assert [row["first_turn"] for row in memory if "first_turn" in row] == ["T9"]
    for wire, expected in [(messages, 13), (after, 4)]:
        assert sum(m["content"].count(last["assessment"]) for m in wire) == expected
