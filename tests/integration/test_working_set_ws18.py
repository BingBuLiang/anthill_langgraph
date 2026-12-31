"""WS-18 on ordinary Host inputs, offline SDK attempts and SQLite receipts."""

import json

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, HVA, WAIT, inconclusive

from anthill.context.working_set_facts import read_attempts
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LIMIT = loop.NO_PROGRESS_LIMIT


def timeline(store, actor=None):
    with store.transaction(write=False) as tx:
        actor = actor or tx.execution(CASE)[0]
        log = tx.diagnosis_events(CASE)
        attempts = read_attempts(tx, CASE, actor, require_protection=True)
    turns = [e for e in log if e["kind"] == "invoked" and e["actor"] == actor]
    assert [a.turn for a in attempts if a.completed] == [t["turn"] for t in turns]
    receipts = {e["turn"]: e.get("raw_spans", []) for e in log
                if e["kind"] == "material_delivered" and e["actor"] == actor}
    for a in attempts:
        assert a.completed and all(pin in receipts[a.turn] for pin, _ in a.references)
    return log, turns, attempts


def ranges(attempt):
    return [(s.source.observation_id, s.start, s.end) for s in attempt.actual.spans]


@pytest.mark.parametrize("mode", ["window", "search", "inspect", "cached_cli"])
async def test_final_consumption_does_not_admit_another_restore(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "last.db")
    submitted = []
    captures = CAPTURE | {"OTHER": {"ip addr": "old-one\nold-two\n"}}
    prefix = 1 + int(mode == "inspect")
    last = prefix + LIMIT

    def respond(ctx):
        n = len(submitted)
        assert n <= last + 1
        if n == 1:
            return [read("ip addr", d) for d in captures]
        if n == 2 and mode == "inspect":
            return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1], [2, 2]]})]
        if n < last:
            return [A]
        line = n - last + 1
        if mode == "search":
            action = ("search_observations", {"purpose": "Locate matches.", "observations": ["O2"],
                                              "query": ["one", "two"][line - 1]})
        elif mode == "inspect":
            action = ("inspect_evidence", {"ref": f"E{line}"})
        elif mode == "cached_cli" and n > last:
            action = read("ip addr", "OTHER")
        else:
            action = window(line, line, "O2")
        return [A, action] if n == last else [action]

    _, contexts, reads = await run_captures(
        store, monkeypatch, respond, captures, submitted=submitted,
    )
    log, turns, attempts = timeline(store)
    assert reads == [(d, "ip addr") for d in captures]
    assert len(turns) == last + 1
    assert [t.get("no_progress_rounds", 0) for t in turns[prefix:]] == list(range(LIMIT + 1))
    assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-4:]] == [3, 2, 1, 0]
    assert ranges(attempts[-2]) == [("O1", 0, 8)]
    assert ranges(attempts[-1]) == [("O1", 0, 8), ("O2", 0, 8)]
    assert "old-one" not in str(submitted[-2])
    assert "old-one" in str(submitted[-1]) and "old-two" not in str(submitted[-1])
    [action] = [e for e in log if e["kind"] == "action" and e["turn"] == turns[-1]["turn"]]
    assert action["outcome"] == "REJECTED" and "result" not in action
    assert action["reason_code"] == BLOCK
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_alternating_windows_and_search_share_one_budget(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "alternating.db")
    submitted = []
    commands = {"EXAMPLE": {"ip addr": "aa-marker\nbb-marker\n"}}

    def count(messages, tools):
        if len(submitted) in (2, 4, 6, 8):
            rows = json.loads(messages[-1]["content"])["projection"]["observation_summary"]["EXAMPLE"]
            if rows[0].get("visible_ranges"):
                return 8192
        return 100

    def respond(ctx):
        n = len(submitted)
        assert n <= 2 + LIMIT
        if n == 1:
            return [read("ip addr")]
        if n in (3, 7):
            return [A]
        if n in (5, 9):
            return [("search_observations", {"purpose": "Locate matches.", "observations": ["O1"],
                                             "query": "bb" if n == 5 else "bb-mark"})]
        return [query()]

    _, contexts, physical = await run_captures(
        store, monkeypatch, respond, commands, submitted=submitted,
        provider_options={"provider_input_token_count": count},
    )
    log, turns, attempts = timeline(store)
    assert physical == [("EXAMPLE", "ip addr")]
    assert [t.get("no_progress_rounds", 0) for t in turns[2:]] == list(range(LIMIT))
    assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-3:]] == [3, 2, 1]
    assert ranges(attempts[1]) == [("O1", 0, 20)]
    for i, start in zip((2, 4, 6, 8), (0, 10, 0, 10), strict=True):
        assert not attempts[i].actual
        assert ranges(attempts[i + 1]) == [("O1", start, start + 10)]
        assert ("aa-marker" if start == 0 else "bb-marker") in str(submitted[i + 1])
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


@pytest.mark.parametrize("when", ["before", "after", "consumption"])
async def test_hypothesis_advances_despite_restore(tmp_path, monkeypatch, when):
    store = SQLiteDomainStore(tmp_path / "progress.db")
    last = 2 + LIMIT
    steps = [[read("ip addr")], *([[query()]] * LIMIT)]
    if when == "consumption":
        steps.extend([[A], [hypotheses(1)]])
    else:
        steps.append([A, hypotheses(1)] if when == "after" else [hypotheses(1), A])
    script = iter([*steps, [query()], [WAIT], [WAIT]])
    _, contexts, physical = await run_captures(store, monkeypatch, lambda _: next(script), CAPTURE)
    log, turns, attempts = timeline(store)
    assert len(physical) == 1
    assert not ranges(attempts[last - 1]) and ranges(attempts[last]) == [("O1", 0, 8)]
    assert contexts[last - 1]["stall_feedback"]["remaining_corrections"] == 1
    if when == "consumption":
        assert contexts[last]["stall_feedback"]["remaining_corrections"] == 0
    assert not turns[len(steps)].get("no_progress_rounds")
    assert "stall_feedback" not in contexts[len(steps)]
    [record] = [e for e in log if e.get("name") == "record_hypotheses"]
    assert isinstance(record["result"], dict) and record["result"]["status"] == "RECORDED"
    assert not any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


@pytest.mark.parametrize("after_delivery", [False, True])
async def test_retry_and_reopen_last_consumption(tmp_path, monkeypatch, after_delivery):
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        rounds = tx.invocation(case, turn).get("no_progress_rounds")
        if (rounds, ordinal) == ((LIMIT, 0) if after_delivery else (LIMIT - 1, 1)):
            raise RuntimeError("reopen at correction boundary")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="reopen at correction boundary"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    async def exercise(reopen):
        store = SQLiteDomainStore(tmp_path / f"{reopen}.db")
        steps = [[read("ip addr")], *([[A]] * (LIMIT - 1)), [A, window(1, 2)]]
        if reopen:
            monkeypatch.setattr(runtime, "run_case", restart)
            monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))
            steps.append(httpx.Response(503))
        script = iter([*steps, [window(3, 3)]])
        with monkeypatch.context() as sdk:
            _, contexts, reads = await run_captures(store, sdk, lambda _: next(script), CAPTURE)
        log, turns, attempts = timeline(store)
        assert len(reads) == 1 and len(turns) == LIMIT + 2
        assert len(contexts) == len(turns) + int(reopen)
        assert sum(e["kind"] == "action" for e in log) == len(turns) + 1
        assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
        if reopen:
            assert contexts[-2]["stall_feedback"] == contexts[-1]["stall_feedback"]
        assert contexts[-1]["stall_feedback"]["remaining_corrections"] == 0
        assert ranges(attempts[-1]) == [("O1", 0, 16)]
        assert sum(e["kind"] == "material_delivered" and e["turn"] == turns[-1]["turn"]
                   for e in log) == 1
        return [(t.get("no_progress_rounds", 0), t.get("blocked_rounds"), ranges(a))
                for t, a in zip(turns, attempts, strict=True)]

    assert await exercise(False) == await exercise(True)


async def test_recipient_first_read_is_local_while_owner_waits(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "recipient.db")
    owner = iter([[read("ip addr"), hypotheses(1)], [request("H1", "Check independently."), WAIT],
                  [WAIT], [WAIT]])
    verifier = iter([[query()], [query()], [A]])

    def respond(ctx):
        if ctx["capability"] != HVA:
            return next(owner)
        return next(verifier, [inconclusive(ctx["inbound"][0], "Need more evidence."), WAIT])

    _, _, reads = await run_captures(store, monkeypatch, respond, CAPTURE)
    log, turns, original = timeline(store)
    assert len(reads) == 1 and ranges(original[1]) == [("O1", 0, 34)]
    other = next(e["actor"] for e in log if e["kind"] == "invoked"
                 and e["actor"] != turns[0]["actor"])
    _, local, inputs = timeline(store, other)
    assert not any(a.actual for a in inputs[:3])
    assert ranges(inputs[3]) == [("O1", 0, 8)]
    assert [t.get("no_progress_rounds", 0) for t in local] == [0, 0, 1, 0]
    assert any(e.get("name") == "report" and e.get("outcome") == "ACCEPTED" for e in log)
    assert not any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_identical_bytes_different_captures(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "versions.db")
    steps = iter([[read("ip addr")], [query()], [query()], [read("ip addr", "OTHER")],
                  [query()], [WAIT], [WAIT]])
    captures = CAPTURE | {"OTHER": CAPTURE["EXAMPLE"]}
    _, _, reads = await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    _, turns, attempts = timeline(store)
    assert reads == [(d, "ip addr") for d in captures]
    assert [t.get("no_progress_rounds", 0) for t in turns[3:5]] == [1, 0]
    assert ranges(attempts[4]) == [("O1", 0, 34), ("O2", 0, 34)]
    first, second = attempts[4].actual.spans
    assert first.source.blob_digest == second.source.blob_digest
    with store.transaction(write=False) as tx:
        a, b = tx.observations(CASE)
        assert a.collected_at != b.collected_at and a.observation_id != b.observation_id


@pytest.mark.parametrize("mode", ["new", "segmented", "deferred"])
async def test_remainder_after_capacity_cut(tmp_path, monkeypatch, mode):
    deferred = mode != "new"
    end_limit = 0 if mode == "deferred" else 20
    store = SQLiteDomainStore(tmp_path / "cut.db")
    submitted = []
    raw = "head-line\ntail-marker\n"

    def count(messages, tools):
        if len(submitted) in ({10} if deferred else {1, 2, 3}):
            rows = json.loads(messages[-1]["content"])["projection"]["observation_summary"]["EXAMPLE"]
            if any(end > end_limit for _, end in rows[0].get("visible_ranges", [])):
                return 8192
        return 100

    if deferred:
        steps = iter([[read("ip addr")], *([[query()]] * LIMIT),
                      [window(1, 2)], [query()], [query()]])
    else:
        steps = iter([[read("ip addr")], [query()], [query()], [window(2, 2)],
                      [query()], [WAIT], [WAIT]])
    _, contexts, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {"ip addr": raw}},
        submitted=submitted, provider_options={"provider_input_token_count": count},
    )
    log, turns, attempts = timeline(store)
    assert len(reads) == 1
    if deferred:
        assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
        assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-3:]] == [1, 0, 0]
        assert [t["no_progress_rounds"] for t in turns[-2:]] == [LIMIT, LIMIT]
        assert not attempts[-3].actual
        cut = len(turns) - 2
    else:
        assert [t.get("no_progress_rounds", 0) for t in turns[3:5]] == [1, 0]
        cut = 3
    if end_limit:
        assert ranges(attempts[cut if deferred else 1]) == [("O1", 0, end_limit)]
    else:
        assert not attempts[cut].actual
    assert "tail-marker" not in str(submitted[cut])
    assert "tail-marker" in str(submitted[cut + 1])
    assert ranges(attempts[cut + 1]) == [("O1", 0, len(raw))]
    if not deferred:
        # Removing the resident prefix alone never reduces the blocked token count.
        # The rejected trial cannot evict it from this or subsequent requests.
        assert ranges(attempts[2]) == ranges(attempts[3]) == [("O1", 0, end_limit)]
        assert (attempts[4].actual - attempts[1].actual).spans[0].start == 20


async def test_late_first_delivery_advances_once(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "late.db")
    submitted = []

    def count(messages, tools):
        return 8192 if len(submitted) in (1, 2) and "tail-marker" in str(messages) else 100

    steps = iter([[read("ip addr")], [query()], [query()], [query()], [query()], [WAIT], [WAIT]])
    await run_captures(
        store, monkeypatch, lambda _: next(steps),
        {"EXAMPLE": {"ip addr": "head-line\ntail-marker\n"}},
        submitted=submitted, provider_options={"provider_input_token_count": count},
    )
    _, turns, attempts = timeline(store)
    assert ranges(attempts[1]) == [("O1", 0, 20)]
    assert ranges(attempts[2]) == [("O1", 0, 19), ("O1", 20, 22)]
    assert [t.get("no_progress_rounds", 0) for t in turns[3:6]] == [0, 1, 2]
