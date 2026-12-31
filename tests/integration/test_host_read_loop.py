"""Offline Host loop protection on the real tool and SDK paths."""

import json
from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive

from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.trace_replay.runtime import build_runtime


def window(first, last, oid="O1"):
    return "read_observation", {"purpose": "Verify output.", "observation": oid, "lines": [first, last]}


A, B = window(1, 1), window(1, 2)
CAPTURE = {"EXAMPLE": {"ip addr": "command\nversion\ninterface\naddress\n"}}
BLOCK = "REPEATED_READ_NO_NEW_MATERIAL"


@pytest.mark.parametrize("alternate", [False, True])
async def test_q1_repeated_reads_stop_even_when_interleaved(tmp_path, monkeypatch, alternate):
    store = SQLiteDomainStore(tmp_path / "loop.db")
    calls = []
    devices = {f"SW_{i}": {"ip addr": f"switch-{i}\n"} for i in range(4)}
    devices["EXAMPLE"] = {
        "ip addr": "<Core_SW_01> display current-configuration\n!Software Version V800\n",
    }
    first, both = window(1, 1, "O5"), window(1, 2, "O5")

    def respond(ctx):
        calls.append(ctx)
        n = len(calls)
        assert n <= 15
        if n == 1:
            return [read("ip addr", device) for device in devices]
        if alternate:
            return [first if n % 2 else both]
        return [first, both] if n % 2 else [both, first]

    await run_captures(store, monkeypatch, respond, devices)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        last = next(e for e in reversed(log) if e["kind"] == "invoked")
        basis = last["basis"]
        guards, _ = loop._read_guard(tx, CASE, last["actor"], "T0", basis)
        assert sorted(g["rounds"] for g in guards) == ([4, 4] if alternate else [5, 5])
        for change in ({"execution": "new"}, {"dependencies": [[99, "E7"]]}):
            assert not loop._read_guard(tx, CASE, last["actor"], "T0", basis | change)[0]
    assert next(e for e in log if e["kind"] == "stopped")["reason_code"] == "EXECUTION_LOOP_STALLED"
    actions = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    # Alternating single reads exhaust eight turns before either selector reaches five.
    assert sum(e["outcome"] == "EXECUTED" for e in actions) == (8 if alternate else 10)
    denied = [e for e in actions if e.get("reason_code") == BLOCK]
    assert len(denied) == (0 if alternate else 6)
    assert all(e["outcome"] == "REJECTED" and e["guidance"] and "result" not in e for e in denied)
    assert not any(e["kind"] == "external_started" and e["turn"] in {d["turn"] for d in denied}
                   for e in log)
    turns = [e for e in log if e["kind"] == "invoked"][1:]
    assert [e.get("no_progress_rounds", 0) for e in turns] == list(range(8))
    if alternate:
        assert calls[-1]["stall_feedback"]["reason_code"] == "REPEATED_NO_PROGRESS"
        assert calls[-1]["stall_feedback"]["remaining_corrections"] == 1
    else:
        assert calls[-1]["projection"]["feedback"][0]["reason_code"] == BLOCK
        assert calls[3]["repetition_feedback"]["kind"] == "REPEATED_TOOL_BATCH"
        assert calls[4]["stall_feedback"]["reason_code"] == "REPEATED_READ"


async def test_changing_purpose_preserves_history_and_read_guard(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "purpose.db")
    purposes = [f"复核命令行是否包含 {word}" for word in ("ip", "addr", "link", "show", "dev", "up")]
    steps = iter([[read("ip addr")], *[
        [(A[0], {**A[1], "purpose": purpose})] for purpose in purposes
    ], [WAIT], [WAIT]])
    await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    with store.transaction(write=False) as tx:
        reads = [e for e in tx.diagnosis_events(CASE)
                 if e["kind"] == "action" and e["name"] == "read_observation"]
        assert [e.get("reason_code") for e in reads] == [None] * 5 + [BLOCK]
        assert len({e["result"]["material_ref"] for e in reads[:-1]}) == 1
        replies = [tx.turn(CASE, e["turn"])[1] for e in reads]
        assert [json.loads(r["tool_calls"][0]["function"]["arguments"])["purpose"]
                for r in replies] == purposes
    trace = build_runtime(store.path, CASE)
    assert [a["args"]["purpose"] for e in trace["events"] for a in e.get("attempts", [])
            if a["name"] == "read_observation"] == purposes


async def test_mixed_batch_and_real_progress_reopen_review(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    steps = iter([[read("ip addr")], *([[A]] * 5), [A, window(3, 3)], [A], [WAIT], [WAIT]])

    captures = {"EXAMPLE": {"ip addr": "command\n" + "v" * 8183 + "\nnew interface\n"}}
    await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"
                   and e["name"] == "read_observation"]
    assert [e.get("reason_code") for e in actions] == [None] * 5 + [BLOCK, None, None]


async def test_restart_after_first_rejection_preserves_prefix_and_limit(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0].get("reason_code") == BLOCK:
            raise RuntimeError("interrupted batch")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupted batch"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    steps = iter([[read("ip addr")], *([[A, B]] * 8)])
    await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 6
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


@pytest.mark.parametrize("reviews", [4, 5])
@pytest.mark.parametrize("review", [A, ("read_observation", {"purpose": "Verify output.", "observation": "O1"})])
async def test_evicted_range_can_be_restored_despite_guard(tmp_path, monkeypatch, review, reviews):
    store = SQLiteDomainStore(tmp_path / "restore.db")
    wires = []
    restore = reviews + 2  # CLI and one O2 review before evicting O1.

    def count(messages, tools):
        return 8192 if len(wires) == restore and "command-marker" in json.dumps(messages) else 100

    def respond(ctx):
        i = len(wires) - 1
        if i == 0:
            return [read("ip addr"), read("ip addr", "OTHER")]
        if reviews == 5 and i == 4:
            # Keep O2 resident until its no-op review, independently of O1 pressure.
            return [review, window(1, 1, "O2")]
        if i == restore - 1:
            rows = ctx["projection"]["observation_summary"]["OTHER"]
            assert next(r for r in rows if r["observation_id"] == "O2")["visible_ranges"] == [[0, 6]]
            return [window(1, 1, "O2")]
        if i == restore:
            assert "command-marker" not in json.dumps(wires[-1])
        if i == restore + 1:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["text"] == "command-marker\n"
        assert i <= loop.NO_PROGRESS_LIMIT
        return [review]

    captures = {"EXAMPLE": {"ip addr": "command-marker\n"}, "OTHER": {"ip addr": "other\n"}}
    _, contexts, _ = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert len(wires) == 1 + loop.NO_PROGRESS_LIMIT
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert bool(turns[restore].get("read_guard")) == (reviews == 5)
    assert turns[restore]["no_progress_rounds"] == reviews + 1
    assert [t.get("no_progress_rounds", 0) for t in turns[1:]] == list(range(8))
    assert [c["stall_feedback"]["remaining_corrections"] for c in contexts[-3:]] == [3, 2, 1]
    blocked = [e["turn"] for e in log if e.get("reason_code") == BLOCK]
    assert blocked == [t["turn"] for t in turns[restore + 1:]]
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


@pytest.mark.parametrize("scenario", ["restore", "restore_first", "cached_cli", "invalid_range"])
async def test_last_blocked_read_with_evicted_sibling(tmp_path, monkeypatch, scenario):
    store = SQLiteDomainStore(tmp_path / "sibling.db")
    wires = []
    other = read("ip addr", "OTHER") if scenario == "cached_cli" else window(1, 1, "O2")
    first = scenario == "restore_first"
    text = "other-marker\n"

    def count(messages, tools):
        return 8192 if len(wires) == 8 and text.strip() in json.dumps(messages) else 100

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr"), read("ip addr", "OTHER")]
        if n == 9:
            assert text.strip() not in json.dumps(wires[-1])
            assert "command-marker" in json.dumps(wires[-1])
            if scenario == "invalid_range":
                return [A, ("read_observation", {"purpose": "Verify output.", "observation": "O2", "byte_range": [0, 100]})]
            return [other, A] if first else [A, other]
        if n == 10:
            assert ctx["projection"]["feedback"][0 if first else 1]["result"]["text"] == text
            return [A, window(1, 1, "O2")]
        return [A] if n < 9 else [WAIT]

    captures = {"EXAMPLE": {"ip addr": "command-marker\n"}, "OTHER": {"ip addr": text}}
    _, contexts, physical = await run_captures(
        store, monkeypatch, respond, captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert physical == [("EXAMPLE", "ip addr"), ("OTHER", "ip addr")]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert [t["blocked_rounds"] for t in turns[6:9]] == [0, 1, 2]
    assert [t["no_progress_rounds"] for t in turns[6:9]] == [5, 6, 7]
    notices = [ctx["stall_feedback"] for ctx in contexts[6:9]]
    assert [n["reason_code"] for n in notices] == ["REPEATED_READ"] * 3
    assert [n["repeated_rounds"] for n in notices] == [5, 5, 5]
    assert [n["remaining_corrections"] for n in notices] == [3, 2, 1]
    denials = (2 if first else 3) + int(scenario != "invalid_range")
    assert sum(e.get("reason_code") == BLOCK for e in log) == denials
    batch = [e for e in log if e["kind"] == "action" and e["turn"] == turns[8]["turn"]]
    review, sibling = batch[::-1] if first else batch
    if first:
        assert review["outcome"] == "EXECUTED"
    else:
        assert review["reason_code"] == BLOCK
    if scenario == "invalid_range":
        assert sibling["result"]["status"] == "ARCHIVE_RANGE_INVALID"
        assert len(wires) == 9 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    else:
        assert sibling["result"]["_redelivered"] and sibling["result"]["text"] == text
        assert len(wires) == 10 and text.strip() in json.dumps(wires[9])
        assert contexts[9]["stall_feedback"]["remaining_corrections"] == 0
        assert turns[9]["read_guard"] and turns[9]["no_progress_rounds"] == 8
        assert [e["outcome"] for e in log if e["kind"] == "action"
                and e["turn"] == turns[9]["turn"]] == ["REJECTED", "EXECUTED"]
        assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_owner_waits_for_verifier_then_reviews_same_material(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "wait.db")
    turns = Counter()
    reports = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        assert n < 18
        if role == HVA:
            if n == 1:
                return [A]
            if n == 2:
                assert ctx["projection"]["feedback"][0]["outcome"] == "EXECUTED"
            if n == 10:
                # Keep the verifier active while the owner waits for its report.
                assert ctx["stall_feedback"]["remaining_corrections"] == 1
                return [query(address="192.0.2.1")]
            if n < 11:
                return [query()]
            return [inconclusive(ctx["inbound"][0], "Needs another observation."), WAIT]
        if n == 1:
            return [read("ip addr"), hypotheses(1)]
        if n == 2:
            return [request("H1", "Check the path.")]
        if any(e.get("message", {}).get("primitive") == "REPORT" for e in ctx["events"]):
            reports.append(n)
            assert "stall_feedback" not in ctx
            return [A]
        if reports:
            if n == reports[0] + 1:
                assert ctx["projection"]["feedback"][0]["outcome"] == "EXECUTED"
            return [WAIT]
        return [A]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert reports == [11]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 3
    assert not any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_verifier_loop_is_local_and_failure_is_not_a_report(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "actors.db")
    turns = Counter()
    workers = {}

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        assert n <= loop.NO_PROGRESS_LIMIT + 1
        if ctx["capability"] == GDA:
            if n == 1:
                return [read("ip addr"), hypotheses(2)]
            if n == 2:
                return [request("H1", "Check one."), request("H2", "Check two."), WAIT]
            return [WAIT]
        rid = ctx["inbound"][0]
        if workers.setdefault(rid, actor) != actor:
            assert rid == "Q1" and n == 1
            return [inconclusive(rid, "Insufficient data."), WAIT]
        if rid == "Q2" and n == 6:
            return [inconclusive(rid, "Insufficient data."), WAIT]
        return [A]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert workers["Q1"] != workers["Q2"]
    # One evicted window was restored in the correction interval without resetting it.
    assert turns[workers["Q1"]] == 1 + loop.NO_PROGRESS_LIMIT
    assert [e["actor"] for e in log if e.get("reason_code") == BLOCK] == (
        [workers["Q1"]] * (loop.READ_RECOVERY_ROUNDS - 1)
    )
    assert [e["actor"] for e in log if e["kind"] == "agent_failed"] == [workers["Q1"]]
    [move] = [e for e in log if e["kind"] == "request_reassigned"]
    assert move["previous_actor"] == workers["Q1"]
    assert [e["actor"] for e in log if e.get("name") == "report"] == [workers["Q2"], move["actor"]]


@pytest.mark.parametrize("end", [8, 8192])
async def test_byte_ranges_count_rounds_across_interleaving(tmp_path, monkeypatch, end):
    store = SQLiteDomainStore(tmp_path / "bytes.db")
    exact = ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [0, end]})
    alias = ("read_observation", {"purpose": "Verify output.", "byte_range": [0, end], "observation": "O1", "lines": None})
    steps = iter([[read("ip addr")], [exact, alias], [exact, alias], [query()], [exact],
                  [alias], [exact], [alias], [WAIT], [WAIT]])
    captures = CAPTURE if end == 8 else {"EXAMPLE": {"ip addr": "x" * end + "tail"}}
    await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        invocations = [e for e in log if e["kind"] == "invoked"]
        assert "read_guard" not in invocations[6]
        assert invocations[7]["read_guard"][0]["rounds"] == 5
    reads = [e for e in log if e.get("name") == "read_observation" and e["kind"] == "action"]
    assert [e.get("reason_code") for e in reads] == [None] * 7 + [BLOCK]


@pytest.mark.parametrize("size", [8191, 8192, 8193, 9258, 32767, 32768])
async def test_complete_default_window_is_guarded(tmp_path, monkeypatch, size):
    store = SQLiteDomainStore(tmp_path / "complete.db")
    auto = ("read_observation", {"purpose": "Verify output.", "observation": "O1"})
    steps = iter([[read("ip addr")], *([[auto]] * 9)])
    captures = {"EXAMPLE": {"ip addr": "v" * size}}
    await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    reads = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    assert reads[0]["result"]["byte_range"] == [0, size]
    assert [e.get("reason_code") for e in reads] == [None] * (5 + (size > 8192)) + [BLOCK] * 3
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_long_first_window_and_explicit_paging_are_not_blocked(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    auto = ("read_observation", {"purpose": "Verify output.", "observation": "O1"})
    page = ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [32768, 32769]})
    steps = iter([[read("ip addr")], [A], [A], *([[auto]] * 7), [page], [A], [WAIT], [WAIT]])
    captures = {"EXAMPLE": {"ip addr": "command\n" + "v" * 32759 + "\nx"}}
    await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert not any(e.get("read_guard") or e.get("reason_code") == BLOCK for e in log)
    assert any(e.get("result", {}).get("continuation") for e in log)
    assert any(e.get("result", {}).get("text") == "x" for e in log)


@pytest.mark.parametrize("review", [A, ("read_observation", {"purpose": "Verify output.", "observation": "O1"})])
async def test_new_evidence_allows_same_batch_review_without_erasing_advisory_history(
    tmp_path, monkeypatch, review,
):
    store = SQLiteDomainStore(tmp_path / "review.db")
    record = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 2]]})
    steps = iter([[read("ip addr")], *([[review]] * 5), [record, review], [review], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert wires[7]["repetition_feedback"]["count"] == 6
    assert "stall_feedback" not in wires[7]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert any(e.get("result", {}).get("status") == "RECORDED" for e in log)
    assert not any(e.get("reason_code") == BLOCK for e in log)


async def test_partial_visibility_never_blocks_full_review(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "partial.db")
    wires = []

    def count(messages, tools):
        if len(wires) == 6 and "tail-marker" in json.dumps(messages):
            return 8192
        return 100

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 7:
            view = json.dumps(wires[-1])
            assert "head-marker" in view and "tail-marker" not in view
        if n <= 7:
            return [B]
        if n == 8:
            assert "tail-marker" in ctx["projection"]["feedback"][0]["result"]["text"]
            assert ctx["stall_feedback"]["remaining_corrections"] == 10 - n
            return [B]
        if n == 9:
            assert ctx["projection"]["feedback"][0]["reason_code"] == BLOCK
            assert ctx["stall_feedback"]["remaining_corrections"] == 10 - n
        return [B]

    raw = "head-marker" + "x" * 4000 + "\ntail-marker\n"
    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}},
                       submitted=wires, provider_options={"provider_input_token_count": count})
    assert len(wires) == 9
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert any(e.get("read_guard") for e in log)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 2
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_no_progress_mixed_batch_cannot_extend_recovery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed-loop.db")
    steps = iter([[read("ip addr")], *([[A]] * 5), *([[A, query()]] * 3)])
    await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 3
    assert sum(e.get("name") == "query_topology" and e.get("outcome") == "EXECUTED"
               for e in log) == 3
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


async def test_short_default_batch_returns_text_then_stalls(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "short.db")
    captures = {f"SW_{i}": {"ip addr": f"switch-{i}\n"} for i in range(1, 21)}
    batch = [("read_observation", {"purpose": "Verify output.", "observation": oid}) for oid in ("O8", "O20")]
    wires = []

    def respond(ctx):
        n = len(wires)
        assert n <= 12
        if n <= 4:
            return [read("ip addr", device) for device in list(captures)[5 * (n - 1):5 * n]]
        if 6 <= n <= 10:
            results = [entry["result"] for entry in ctx["projection"]["feedback"]]
            assert [r["text"] for r in results] == ["switch-8\n", "switch-20\n"]
        if n == 7:
            assert "stall_feedback" not in ctx
        if n == 8:
            assert ctx["stall_feedback"]["repeated_rounds"] == 3
        return batch

    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert len(reads) == 20
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    actions = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    assert [e.get("reason_code") for e in actions] == [None] * 10 + [BLOCK] * 6
    assert all(e["result"]["_redelivered"] for e in actions[:10])
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)
