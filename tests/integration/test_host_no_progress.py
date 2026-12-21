"""Offline repeated no-op turns through the production scheduler and SDK transport."""

import json
from collections import Counter

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, HVA, RECORD_SAMPLE, WAIT
from test_runtime_p2a import ABSTAIN

from anthill.context.projection import model_input
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def journal(store):
    with store.transaction(write=False) as tx:
        return tx.diagnosis_events(CASE)


def stalled(log):
    return [e for e in log if e.get("reason_code") == "EXECUTION_LOOP_STALLED"]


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
        assert sum(e.get("reason_code") == BLOCK for e in log) >= 3
        assert max(e.get("blocked_rounds", 0) for e in log) == 1
        assert [ctx["stall_feedback"]["repeated_rounds"] for ctx in wires[-5:]] == [3, 4, 5, 6, 7]
    if scenario == "save":
        assert {e["result"] for e in log if e.get("name") == "save_diagnosis"} == {"R1"}
        assert "R1" in guidance and "\n- finish_diagnosis " in guidance


@pytest.mark.parametrize("new", [
    query(address="192.0.2.1"), RECORD_SAMPLE, ("read_observation", {"observation": "O99"}),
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
    steps = iter([cli, *([[query()]] * 8), cli, [WAIT], [WAIT]])
    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps), {"EXAMPLE": {"ip addr": "evicted-marker\n"}},
        submitted=submitted, provider_options={"provider_input_token_count": count},
    )
    assert wires[9]["stall_feedback"]["remaining_corrections"] == 1
    assert "evicted-marker" not in json.dumps(submitted[9])
    assert "evicted-marker" in json.dumps(submitted[10]) and "stall_feedback" not in wires[10]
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
        turns[role] += 1
        n = turns[role]
        assert n <= 14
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
        if n <= 11:
            if n == 11:
                assert "\n- wait " in ctx["stall_feedback"]["guidance"]
            return [query()]
        if n == 12:
            assert ctx["events"] and "stall_feedback" not in ctx
        return [WAIT]

    _, wires, _ = await run_captures(store, monkeypatch, respond, CAPTURE)
    log = journal(store)
    failures = [e for e in stalled(log) if e["kind"] == "agent_failed"]
    assert len(failures) == 1 and failures[0]["actor"] != wires[0]["instance_handle"]
    assert not any(e["kind"] == "stopped" for e in stalled(log))
    assert not any(e.get("name") == "report" for e in log)
