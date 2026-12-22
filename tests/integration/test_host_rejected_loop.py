"""Run rejected batches through the offline SDK, scheduler and actual dispatch."""

import json
from collections import Counter
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_host_read_loop import CAPTURE, window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, WAIT, inconclusive

from anthill.contracts.errors import ContractViolation
from anthill.host import executor, loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import add_replay_purpose

DENIED = "ARCHIVE_SOURCE_UNAVAILABLE"
BLOCK = "REPEATED_ACTION_DENIED"
PAIR = [("read_observation", {"purpose": "Verify output.", "observation": oid}) for oid in ("O37", "O38")]


def events(store):
    with store.transaction(write=False) as tx:
        return tx.diagnosis_events(CASE)


async def test_q37_rejected_batch_stops_after_one_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "q37.db")
    sdk = Path(".anthill/ctbench/20261221-012323-Q37/sdk")
    seen, attempts = [], []
    original = executor.read_observation

    def count(tx, case, actor, proposal, **options):
        attempts.append(proposal.observation)
        return original(tx, case, actor, proposal, **options)

    monkeypatch.setattr(executor, "read_observation", count)

    def replay(ctx, payload):
        n = len(seen)
        assert n < 7
        seen.append(ctx)
        if sdk.is_dir():
            response = json.loads((sdk / f"{62+n:04}-response.json").read_text())
            payload["choices"] = response["body"]["choices"]
            add_replay_purpose(payload["choices"][0]["message"].get("tool_calls") or [])

    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: PAIR, CAPTURE, wire_reply=replay,
    )
    assert len(wires) == 7 and not reads
    assert attempts == ["O37", "O38"] * 5
    assert "repetition_feedback" not in wires[1]
    for index, count in [(3, 3), (5, 5), (6, 5)]:
        actions = wires[index]["repetition_feedback"]["actions"]
        assert [a["arguments"] for a in actions] == [{"observation": "O37"}, {"observation": "O38"}]
        assert all(a["count"] == count and a["reason_code"] == DENIED
                   and "Stop repeating" in a["guidance"] for a in actions)
    log = events(store)
    actions = [e for e in log if e["kind"] == "action"]
    assert [e["reason_code"] for e in actions] == [DENIED] * 10 + [BLOCK] * 4
    assert not any(e["kind"] == "external_started" for e in log)
    assert any(e["kind"] == "stopped" and e["reason_code"] == "EXECUTION_LOOP_STALLED"
               and e["outcome"] == "FAILED" for e in log)


async def test_duplicates_key_order_mixed_batch_and_new_material(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    first = window(1, 1)
    reverse = first[0], dict(reversed(first[1].items()))
    steps = iter([
        *([[first, first]] * 5),
        [reverse, window(2, 2), read("ip addr"), first],
        [window(3, 3)], [WAIT], [WAIT],
    ])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert "Stop repeating" not in wires[2]["repetition_feedback"]["guidance"]
    assert "Stop repeating" in wires[3]["repetition_feedback"]["guidance"]
    actions = [e for e in events(store) if e["kind"] == "action"]
    assert [e.get("reason_code") for e in actions[:15]] == [DENIED] * 10 + [
        BLOCK, DENIED, None, None, None,
    ]
    assert actions[13]["result"]["text"] == "command\n"
    assert actions[14]["result"]["text"] == "interface\n"


async def test_new_observation_on_correction_and_unrelated_progress(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "new.db")
    first, other = window(1, 1), PAIR[0]
    steps = iter([*([[first, other]] * 6), [read("ip addr"), other, first], [WAIT], [WAIT]])
    await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    actions = [e for e in events(store) if e["kind"] == "action"]
    assert [e.get("reason_code") for e in actions[10:15]] == [BLOCK, BLOCK, None, BLOCK, None]
    assert actions[14]["result"]["text"] == "command\n"
    assert not any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in events(store))


async def test_cli_reordered_batch_and_unproductive_extra_call(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "cli.db")
    cli = read("display clock")
    steps = iter([*([[cli, PAIR[0]]] * 5), [PAIR[0], cli, query()], [query(), cli, PAIR[0]]])
    _, wires, reads = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert not reads and len(wires) == 7
    log = events(store)
    cli = [e for e in log if e.get("name") == "read_cli" and e["kind"] == "action"]
    assert [e["reason_code"] for e in cli] == ["COMMAND_FAMILY_DENIED"] * 5 + [BLOCK] * 2
    assert sum(e["kind"] == "action" and e["name"] == "query_topology" for e in log) == 2
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_hva_failure_is_local_and_peer_can_publish_evidence(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "actors.db")
    turns, workers = Counter(), {}

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        assert n < 13
        if ctx["capability"] == GDA:
            if n == 1:
                return [read("ip addr"), hypotheses(2)]
            if n == 2:
                return [request("H1", "Check one."), request("H2", "Check two."), WAIT]
            return [WAIT]
        rid = ctx["inbound"][0]
        workers[rid] = actor
        if rid == "Q2":
            if n == 5:
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 2]]})]
            if n == 7:
                return [inconclusive(rid, "Insufficient data."), WAIT]
        return [PAIR[0]]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    log = events(store)
    [move] = [e for e in log if e["kind"] == "request_reassigned"]
    actors = [move["previous_actor"], workers["Q1"]]
    assert [e["actor"] for e in log if e.get("reason_code") == BLOCK] == actors[:1] * 2 + actors[1:] * 2
    assert [e["actor"] for e in log if e["kind"] == "agent_failed"] == actors
    assert [e["actor"] for e in log if e.get("name") == "report"] == [workers["Q2"]]
    assert any(e.get("result", {}).get("status") == "RECORDED" for e in log)


async def test_retryable_rejection_recovers(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    original = executor.query_structure
    attempts = []

    def pending(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= 6:
            raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
        return original(*args, **kwargs)

    monkeypatch.setattr(executor, "query_structure", pending)
    steps = iter([*([[query()]] * 7), [WAIT], [WAIT]])
    await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert len(attempts) == 7
    actions = [e for e in events(store) if e["kind"] == "action"]
    assert all(e["reason_code"] == "MODEL_CASE_CONTEXT_CHANGED" for e in actions[:6])
    assert actions[6]["outcome"] == "EXECUTED"


async def test_restart_with_blocked_prefix_keeps_one_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "recover.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0].get("reason_code") == BLOCK:
            raise RuntimeError("interrupted after block")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupted after block"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    steps = iter([PAIR] * 7)
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert len(wires) == 7
    log = events(store)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 4
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_search_target_omits_query_and_new_evidence_is_readable(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "evidence.db")
    search = ("search_observations", {"purpose": "Locate matches.", "observations": ["O37"], "query": "private needle"})
    inspect = ("inspect_evidence", {"ref": "E1"})
    record = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})
    steps = iter([[read("ip addr")], *([[search, inspect]] * 6),
                  [record, inspect, search], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    hint = wires[7]["repetition_feedback"]
    assert "private needle" not in json.dumps(hint)
    assert [item["arguments"] for item in hint["actions"]] == [
        {"observations": ["O37"]}, {"ref": "E1"},
    ]
    actions = [e for e in events(store) if e["kind"] == "action"]
    assert [e.get("reason_code") for e in actions[11:16]] == [BLOCK, BLOCK, None, None, BLOCK]
    assert actions[14]["result"]["text"] == "command\n"


async def test_case_boundary_and_gap_restart_the_streak(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    for case in (CASE, "case:other"):
        steps = iter([*([PAIR] * 4), [query()], *([PAIR] * 7)])
        with monkeypatch.context() as patch:
            _, wires, _ = await run_captures(
                store, patch, lambda _, it=steps: next(it), CAPTURE, case_id=case,
            )
        assert len(wires) == 12
        with store.transaction(write=False) as tx:
            log = tx.diagnosis_events(case)
        codes = [e["reason_code"] for e in log if e.get("name") == "read_observation"
                 and e["kind"] == "action"]
        assert codes == [DENIED] * 18 + [BLOCK] * 4


async def test_correction_can_mix_o12_and_hypothesis_with_blocked_pair(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "correction.db")
    devices = {**CAPTURE, **{f"SW_{n}": {"ip addr": f"switch {n}\n"} for n in range(11)}}
    steps = iter([
        [read("ip addr", d) for d in devices], *([PAIR] * 6),
        [PAIR[1], window(1, 1, "O12"), hypotheses(1), PAIR[0]], [query()], [WAIT], [WAIT],
    ])
    await run_captures(store, monkeypatch, lambda _: next(steps), devices)
    actions = [e for e in events(store) if e["kind"] == "action"]
    batch = actions[24:28]
    assert [e["ordinal"] for e in batch] == [0, 1, 2, 3]
    assert [e.get("reason_code") for e in batch] == [BLOCK, None, None, BLOCK]
    assert batch[1]["result"]["observation_id"] == "O12"
    assert batch[2]["result"]["hypotheses"]
    assert actions[28]["name"] == "query_topology"
