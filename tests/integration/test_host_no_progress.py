"""Offline repeated no-op turns through the production scheduler and SDK transport."""

import json
from collections import Counter

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, B, window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, HVA, RECORD_SAMPLE, WAIT
from test_runtime_p2a import ABSTAIN

from anthill.context.projection import model_input
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def journal(store):
    with store.transaction(write=False) as tx:
        return tx.diagnosis_events(CASE)


def stalled(log):
    return [e for e in log if e.get("reason_code") == "EXECUTION_LOOP_STALLED"]


async def test_q37_visible_subwindows_exhaust_one_interval(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "windows.db")
    # Q37 O21 selectors, after the initial CLI page and a full observation read.
    spans = [
        (1, 120), (120, 375), (300, 375), (330, 375), (340, 375), (345, 375),
        (350, 375), (355, 375), (360, 375), (1, 60), (240, 300), (280, 300),
        (300, 340), *([(300, 375)] * 7),
    ]
    text = "".join(f"{i:04} configuration line\n" for i in range(1, 376))
    steps = iter([[read("ip addr")], [("read_observation", {"purpose": "Verify output.", "observation": "O1"})],
                  *([window(*span)] for span in spans)])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps),
                                     {"EXAMPLE": {"ip addr": text}})
    log = journal(store)
    reads = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    assert reads[0]["result"]["text"] == text
    assert [e["outcome"] for e in reads[1:]] == ["EXECUTED"] * 8
    assert all(e["result"]["_redelivered"] for e in reads[1:])
    turns = [e for e in log if e["kind"] == "invoked"][2:]
    assert [e.get("no_progress_rounds", 0) for e in turns] == list(range(8))
    assert all("stall_feedback" not in ctx for ctx in wires[:5])
    notices = [ctx["stall_feedback"] for ctx in wires[5:]]
    assert [n["reason_code"] for n in notices] == ["REPEATED_NO_PROGRESS"] * 5
    assert [n["repeated_rounds"] for n in notices] == [3, 4, 5, 6, 7]
    assert [n.get("remaining_corrections") for n in notices] == [None, None, 3, 2, 1]
    assert len(stalled(log)) == 1


MISSING = ("read_observation", {"purpose": "Verify output.", "observation": "O99"})


@pytest.mark.parametrize("last", [[A], [A, B], [A, MISSING], [A, RECORD_SAMPLE]])
async def test_read_limits_coincide_without_progress(tmp_path, monkeypatch, last):
    store = SQLiteDomainStore(tmp_path / "fixed.db")
    prefix = [[read("ip addr")]]
    if RECORD_SAMPLE in last:
        prefix.append([RECORD_SAMPLE])
    # Keep the final sibling inside the focused range through background cleanup.
    review = window(1, 3) if B in last else A
    steps = iter([*prefix, *([[review]] * 7), [review, *last[1:]], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    assert len(wires) == len(prefix) + 8
    turns = [e for e in log if e["kind"] == "invoked"][len(prefix):]
    assert [e.get("no_progress_rounds", 0) for e in turns] == list(range(8))
    notices = [ctx["stall_feedback"] for ctx in wires[-5:]]
    assert [n["reason_code"] for n in notices] == ["REPEATED_READ"] * 5
    assert [n["repeated_rounds"] for n in notices] == [3, 4, 5, 5, 5]
    assert [n.get("remaining_corrections") for n in notices] == [None, None, 3, 2, 1]
    reads = [e for e in log if e.get("name") == "read_observation" and e["kind"] == "action"]
    assert [e.get("reason_code") for e in reads[:8]] == [None] * 5 + [BLOCK] * 3
    if MISSING in last:
        assert reads[8]["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"
    elif RECORD_SAMPLE in last:
        assert [e["result"]["status"] for e in log if e.get("name") == "record_evidence"] == [
            "RECORDED", "UNCHANGED",
        ]
    else:
        assert [e["outcome"] for e in reads[8:]] == ["EXECUTED"] * (len(last) - 1)
    assert len(stalled(log)) == 1


async def test_background_exit_allows_restore_without_reset(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restore-after-cleanup.db")
    steps = iter([[read("ip addr")], *([[A]] * 7), [A, B], [B]])
    _, wires, reads = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert reads == [("EXAMPLE", "ip addr")]
    ranges = [ctx["projection"]["observation_summary"]["EXAMPLE"][0]["visible_ranges"] for ctx in wires[1:]]
    assert ranges == [[[0, 34]]] * 5 + [[[0, 8]]] * 3 + [[[0, 16]]]
    assert wires[8]["stall_feedback"]["remaining_corrections"] == 1
    turns = [e for e in journal(store) if e["kind"] == "invoked"]
    assert [e.get("no_progress_rounds", 0) for e in turns[1:10]] == list(range(9))
    assert wires[9]["stall_feedback"]["remaining_corrections"] == 0
    assert len(stalled(journal(store))) == 1


@pytest.mark.parametrize("corrections", [
    [[A], [A], [A, B]], [[A], [A], [B]], [[A], [B], [A]],
])
async def test_first_receipt_does_not_renew_read_corrections(tmp_path, monkeypatch, corrections):
    store = SQLiteDomainStore(tmp_path / "special.db")
    review = window(1, 3)
    visible = [[review if action == A else action for action in batch] for batch in corrections]
    steps = iter([[read("ip addr")], *([[review]] * 4), [review, MISSING], *visible, [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    assert len(wires) == 9 and len(stalled(log)) == 1
    turns = [e for e in log if e["kind"] == "invoked"][-3:]
    assert [e.get("no_progress_rounds", 0) for e in turns] == [0, 1, 2]
    assert [e["blocked_rounds"] for e in turns] == [0, 1, 2]
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[-3:]] == [3, 2, 1]


@pytest.mark.parametrize("write", [RECORD_SAMPLE, hypotheses(1)])
async def test_last_read_correction_accepts_diagnostic_progress(tmp_path, monkeypatch, write):
    store = SQLiteDomainStore(tmp_path / "write.db")
    steps = iter([[read("ip addr")], *([[A]] * 7), [A, write], [A], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    assert len(wires) == 12 and not stalled(log)
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[6:9]] == [3, 2, 1]
    assert "stall_feedback" not in wires[9]
    denied, result, review = [e for e in log if e["kind"] == "action" and e["name"] != "wait"][-3:]
    assert denied["reason_code"] == BLOCK
    assert result["name"] == write[0] and result["outcome"] == "EXECUTED"
    assert review["name"] == A[0] and review["outcome"] == "EXECUTED"


async def test_visible_reads_alternate_with_existing_evidence(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "alternate.db")
    # Consume the first UNCHANGED receipt before starting the alternating no-op interval.
    steps = iter([[read("ip addr")], [RECORD_SAMPLE], [RECORD_SAMPLE],
                  *([item] for i in range(1, 5) for item in (window(i, 4), RECORD_SAMPLE))])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    turns = [e for e in log if e["kind"] == "invoked"][3:]
    assert [e.get("no_progress_rounds", 0) for e in turns] == list(range(8))
    notices = [ctx["stall_feedback"] for ctx in wires[-5:]]
    assert [n["reason_code"] for n in notices] == ["REPEATED_NO_PROGRESS"] * 5
    assert [n["repeated_rounds"] for n in notices] == [3, 4, 5, 6, 7]
    assert [n.get("remaining_corrections") for n in notices] == [None, None, 3, 2, 1]
    assert len(stalled(log)) == 1


async def test_changing_windows_does_not_restart_read_recovery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "interleaved.db")
    review = window(1, 4)
    steps = iter([[read("ip addr")], [review], [B], *([[review]] * 5), [window(2, 3)]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    reads = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    assert [e.get("reason_code") for e in reads] == [None] * 6 + [BLOCK, None]
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[-3:]] == [3, 2, 1]
    assert wires[-1]["stall_feedback"]["reason_code"] == "REPEATED_READ"
    assert wires[-1]["stall_feedback"]["repeated_rounds"] == 5
    assert len(stalled(log)) == 1


@pytest.mark.parametrize("receipt", [RECORD_SAMPLE, MISSING])
async def test_first_receipt_cannot_restart_guarded_corrections(tmp_path, monkeypatch, receipt):
    store = SQLiteDomainStore(tmp_path / "switch.db")
    steps = iter([[read("ip addr")], [RECORD_SAMPLE], *([[A]] * 6), [receipt],
                  [A], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = journal(store)
    assert len(wires) == 10 and len(stalled(log)) == 1
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[-3:]] == [3, 2, 1]
    assert wires[-1]["stall_feedback"]["reason_code"] == "REPEATED_NO_PROGRESS"
    assert wires[-1]["stall_feedback"]["repeated_rounds"] == 7


async def test_new_bytes_in_overlapping_sibling_reset_last_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "overlap.db")
    captures = CAPTURE | {"PE3": {"ip addr": "x" * 8192 + "tail"}}
    cli = [read("ip addr", device) for device in captures]
    overlap = ("read_observation", {"purpose": "Verify output.", "observation": "O2", "byte_range": [8190, 8196]})
    steps = iter([cli, *([[A]] * 7), [A, overlap], [A], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    assert len(wires) == 12
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[6:9]] == [3, 2, 1]
    log = journal(store)
    reads = [e for e in log if e["kind"] == "action" and e["name"] == "read_observation"]
    blocked, fresh, review = reads[-3:]
    assert blocked["reason_code"] == BLOCK and fresh["result"]["text"] == "xxtail"
    assert not fresh["result"]["_redelivered"]
    assert "stall_feedback" not in wires[9]
    assert review["outcome"] == "EXECUTED"
    assert not stalled(log)


@pytest.mark.parametrize("scenario", ["new", "mixed", "first", "visible", "miss", "locator"])
async def test_search_on_last_read_correction(tmp_path, monkeypatch, scenario):
    store = SQLiteDomainStore(tmp_path / "search.db")
    head = "route existing\n"
    prefix = head.ljust(8191, "x") + "\n"
    tail = "route tail-marker\n"
    term = {"mixed": "route", "visible": "existing", "miss": "absent"}.get(scenario, "tail")
    search = ("search_observations", {"purpose": "Locate matches.", "observations": ["O1"], "query": term})
    review = ("read_observation", {"purpose": "Verify output.", "observation": "O1", "byte_range": [0, len(head)]})
    last = [search, review] if scenario == "first" else [review, search]
    record = ("record_evidence", {"observation_id": "O1", "line_ranges": [[3, 3]]})
    steps = iter([[read("ip addr")], *([[review]] * 7), last, [record], [WAIT], [WAIT]])
    submitted = []
    limit = len(prefix) if scenario == "locator" else len(prefix + tail)
    _, wires, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {"ip addr": prefix + tail}},
        quotas={BudgetResource.NETWORK_READ: 1, BudgetResource.MODEL_RAW_BYTES: limit},
        submitted=submitted,
    )
    log = journal(store)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[6:9]] == [3, 2, 1]
    assert "tail-marker" not in str(submitted[8])
    batch = [e for e in log if e["kind"] == "action" and e["turn"] == turns[8]["turn"]]
    reviewed, hit = batch[::-1] if scenario == "first" else batch
    if scenario == "first":
        assert reviewed["outcome"] == "EXECUTED"
    else:
        assert reviewed["reason_code"] == BLOCK
    result = hit["result"]
    assert result["status"] == "OK"
    if scenario in {"visible", "miss", "locator"}:
        assert len(wires) == 9 and len(stalled(log)) == 1
        assert len(result["match_locations"]) == (0 if scenario == "miss" else 1)
        assert len(result["_search_windows"]) == (1 if scenario == "visible" else 0)
        return

    assert len(wires) == 12 and not stalled(log)
    assert [w["text"] for w in result["_search_windows"]] == (
        [head, tail] if scenario == "mixed" else [tail]
    )
    assert "tail-marker" in str(submitted[9]) and "stall_feedback" not in wires[9]
    assert "read_guard" not in turns[9] and "no_progress_rounds" not in turns[9]
    receipt = next(e for e in log if e["kind"] == "material_delivered"
                   and e["turn"] == turns[9]["turn"])
    assert result["_search_windows"][-1]["material_ref"] in receipt["raw_spans"]
    [saved] = [e for e in log if e.get("name") == "record_evidence"]
    assert saved["result"]["status"] == "RECORDED"


async def test_search_restores_evicted_line_then_visible_cache_hit_counts_as_review(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "restore-search.db")
    submitted = []

    def count(messages, tools):
        return 8192 if len(submitted) == 8 and "tail-marker" in str(messages) else 100

    captures = CAPTURE | {"OTHER": {"ip addr": "route tail-marker\n"}}
    search = ("search_observations", {"purpose": "Locate matches.", "observations": ["O2"], "query": "tail"})
    cli = [read("ip addr", device) for device in captures]
    steps = iter([cli, *([[A]] * 7), [A, search],
                  [(search[0], {**search[1], "purpose": "Recheck the tail."})]])
    _, wires, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps), captures, submitted=submitted,
        provider_options={"provider_input_token_count": count},
    )
    log = journal(store)
    assert [("tail-marker" in str(w)) for w in submitted[5:10]] == [True, False, False, False, True]
    assert wires[8]["stall_feedback"]["remaining_corrections"] == 1
    assert wires[9]["stall_feedback"]["remaining_corrections"] == 0 and len(stalled(log)) == 1
    searches = [e for e in log if e["kind"] == "action" and e["name"] == "search_observations"]
    assert [e["result"]["status"] for e in searches] == ["OK", "REUSED_QUERY"]
    turns = [e for e in log if e["kind"] == "invoked"]
    assert len(turns) == 10 and turns[9]["no_progress_rounds"] == 8
    assert turns[9]["read_guard"] and turns[9]["blocked_rounds"] == 3


def test_suggestions_follow_effective_menu_and_visible_versions():
    ctx = {
        "events": [], "outbound": [],
        "stall_feedback": {"reason_code": "REPEATED_NO_PROGRESS", "guidance": "Repeated."},
        "projection": {"diagnostic_hypotheses": [{"version_ref": "H1@1", "reports": []}]},
    }
    menu = [{"function": {"name": "request"}}]
    assert "\n- request " in model_input(ctx, menu)["stall_feedback"]["guidance"]
    assert model_input(ctx, [])["stall_feedback"]["guidance"] == "Repeated."
    ctx["projection"]["diagnostic_hypotheses"][0]["reports"].append({"applicable": True})
    assert model_input(ctx, menu)["stall_feedback"]["guidance"] == "Repeated."


@pytest.mark.parametrize("limit", [1, 2])
async def test_q37_existing_evidence_pair_counts_once_per_turn(tmp_path, monkeypatch, limit):
    store = SQLiteDomainStore(tmp_path / "q37.db")
    captures = CAPTURE | {"FW_02": CAPTURE["EXAMPLE"]}
    pair = [RECORD_SAMPLE, ("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
    steps = iter([[read("ip addr", device) for device in captures], *([pair] * 10), [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), captures,
                                     max_concurrent_model_calls=limit)
    log = journal(store)
    assert len(stalled(log)) == 1
    records = [e["result"] for e in log if e.get("name") == "record_evidence"]
    assert [r["status"] for r in records] == ["RECORDED"] * 2 + ["UNCHANGED"] * 18
    # The first UNCHANGED result is new. Only subsequent equivalent turns count.
    assert all("stall_feedback" not in ctx for ctx in wires[:6])
    notices = [ctx["stall_feedback"] for ctx in wires[6:]]
    assert [n["repeated_rounds"] for n in notices] == [3, 4, 5, 6, 7]
    assert [n.get("remaining_corrections") for n in notices] == [None, None, 3, 2, 1]
    assert all(n["reason_code"] == "REPEATED_NO_PROGRESS" for n in notices)
    guidance = notices[-1]["guidance"]
    assert "E1、E2" in guidance and "仅剩一次" in guidance
    assert "\n- record_hypotheses " in guidance and "\n- search_observations " in guidance
    assert "request" not in guidance and "record_evidence" not in guidance


@pytest.mark.parametrize("scenario", ["cli", "topology", "save", "alternate", "blocked"])
async def test_equivalent_success_stalls_even_across_tools(tmp_path, monkeypatch, scenario):
    store = SQLiteDomainStore(tmp_path / "stalled.db")
    captures = CAPTURE | {"PE3": CAPTURE["EXAMPLE"]}
    cli = [read("ip addr", device) for device in captures]
    cycle = {
        "cli": [cli], "topology": [[query()]], "save": [[ABSTAIN]],
        "alternate": [[query()], [ABSTAIN]], "blocked": [[A], [RECORD_SAMPLE]],
    }[scenario]
    # Enter the alternating phase with both the read guard and an existing evidence receipt.
    prefix = [cli, [RECORD_SAMPLE], [RECORD_SAMPLE], *([[A]] * 5)] if scenario == "blocked" else []
    steps = iter(prefix + (cycle * 14)[:14] + [[WAIT], [WAIT]])
    _, wires, reads = await run_captures(store, monkeypatch, lambda _: next(steps), captures)
    log = journal(store)
    assert len(stalled(log)) == 1
    assert wires[-1]["stall_feedback"]["remaining_corrections"] == 1
    guidance = wires[-1]["stall_feedback"]["guidance"]
    if scenario == "cli":
        assert len(reads) == 2
        assert "\n- record_evidence " in guidance and "read_cli" not in guidance
    if scenario == "topology":
        assert "\n- read_cli " in guidance
    if scenario == "blocked":
        # Five visible reviews leave three turns: blocked read, unchanged save, blocked read.
        assert sum(e.get("reason_code") == BLOCK for e in log) == 2
        # Only isolated denials, but the intervening no-op also spent a correction.
        reasons = [e.get("reason_code") for e in log if e["kind"] == "action"]
        assert reasons[-3:] == [BLOCK, None, BLOCK]
        turns = [e for e in log if e["kind"] == "invoked"][3:]
        assert [e["blocked_rounds"] for e in turns[-3:]] == [0, 1, 2]
        assert [e.get("no_progress_rounds", 0) for e in turns] == list(range(8))
        assert [ctx["stall_feedback"]["repeated_rounds"] for ctx in wires[-5:]] == [3, 4, 5, 5, 7]
        assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in wires[-3:]] == [3, 2, 1]
    if scenario == "save":
        assert {e["result"] for e in log if e.get("name") == "save_diagnosis"} == {"R1"}
        assert "R1" in guidance and "\n- finish_diagnosis " in guidance


@pytest.mark.parametrize("new", [
    query(address="192.0.2.1"), RECORD_SAMPLE, MISSING,
])
async def test_new_sibling_on_last_correction_resets_interval(tmp_path, monkeypatch, new):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    steps = iter([[read("ip addr")], *([[query()]] * 8), [query(), new], [query()], [WAIT], [WAIT]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert wires[9]["stall_feedback"]["remaining_corrections"] == 1
    assert "stall_feedback" not in wires[10]
    assert not stalled(journal(store))


async def test_cached_cli_restores_evicted_text_on_last_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restore.db")
    submitted = []

    def count(messages, tools):
        if len(submitted) == 9 and "evicted-marker" in json.dumps(messages):
            return 8192
        return 100

    cli = [read("ip addr")]
    steps = iter([cli, *([[query()]] * 8), cli, [hypotheses(1)], [WAIT], [WAIT]])
    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {"ip addr": "evicted-marker\n"}},
        submitted=submitted, provider_options={"provider_input_token_count": count},
    )
    assert wires[9]["stall_feedback"]["remaining_corrections"] == 1
    assert "evicted-marker" not in json.dumps(submitted[9])
    assert "evicted-marker" in json.dumps(submitted[10])
    assert wires[10]["stall_feedback"]["remaining_corrections"] == 0
    assert "stall_feedback" not in wires[11]
    [saved] = [e for e in journal(store) if e.get("name") == "record_hypotheses"]
    assert isinstance(saved["result"], dict) and saved["result"]["status"] == "RECORDED"
    assert len(reads) == 1 and not stalled(journal(store))


async def test_restart_and_provider_retry_do_not_count_as_turns(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "resume.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.invocation(case, turn).get("no_progress_rounds") == 7:
            raise RuntimeError("interrupt final batch")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupt final batch"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))
    pair = [query(), query(address="192.0.2.1")]
    steps = iter([*([pair] * 8), httpx.Response(503), pair])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert wires[-2]["stall_feedback"] == wires[-1]["stall_feedback"]
    log = journal(store)
    assert len(stalled(log)) == 1
    assert sum(e["kind"] == "action" for e in log) == 18


async def test_owner_waits_then_receives_local_verifier_failure(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "owner.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        actor = ctx["instance_handle"]
        turns[actor] += 1
        n = turns[actor]
        assert n <= loop.NO_PROGRESS_LIMIT + 5
        if role == HVA:
            if n == 4:
                return [query(address="192.0.2.1")]
            if n > 8:
                guidance = ctx["stall_feedback"]["guidance"]
                assert "\n- report " in guidance and "finish_diagnosis" not in guidance
            return [query()]
        if n == 1:
            return [hypotheses(1)]
        if n == 2:
            return [request("H1", "Check the path.")]
        if n <= 3 + loop.NO_PROGRESS_LIMIT:
            if n == 3 + loop.NO_PROGRESS_LIMIT:
                assert "\n- wait " in ctx["stall_feedback"]["guidance"]
            return [query()]
        if n == 4 + loop.NO_PROGRESS_LIMIT:
            assert ctx["events"][0]["system"]["reason_code"] == "VERIFICATION_UNAVAILABLE"
            assert "stall_feedback" not in ctx
        return [WAIT]

    _, wires, _ = await run_captures(store, monkeypatch, respond, CAPTURE, quotas={BudgetResource.LLM_CALL: 75})
    log = journal(store)
    failures = [e for e in stalled(log) if e["kind"] == "agent_failed"]
    [move] = [e for e in log if e["kind"] == "request_reassigned"]
    assert [e["actor"] for e in failures] == [move["previous_actor"], move["actor"]]
    assert all(e["actor"] != wires[0]["instance_handle"] for e in failures)
    assert not any(e["kind"] == "stopped" for e in stalled(log))
    assert not any(e.get("name") == "report" for e in log)
