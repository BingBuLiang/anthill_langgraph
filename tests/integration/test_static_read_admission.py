"""Static replay through the real Host, SQLite archive and scripted SDK."""
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, WAIT, inconclusive
from test_verifier_pos_wink import window

from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.dispatch import REPEATED_READ
from anthill.host.loop import NO_PROGRESS_LIMIT, READ_BLOCK_ROUNDS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_q80_routing_loop(tmp_path, monkeypatch):
    board, fw = "SITE2-BOARDLEAF-01-B", "SITE2-FW-01"
    evpn, route = "display bgp evpn all routing-table", "display ip routing-table"
    captures = {board: {evpn: "EVPN routes\n"}, fw: {route: "IP routes\n"}}
    batch = [read(evpn, board), read(route, fw)]
    peers = [read("display bgp evpn peer", board), read("display bgp peer", fw)]
    # Q80 requests 66–78, including the two failed peer checks at 70 and 75.
    steps = iter([batch, *[peers if i in (70, 75) else batch for i in range(66, 81)]])
    store = SQLiteDomainStore(tmp_path / "q80.db")
    _, wires, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), captures,
        platforms={device: "huawei-vrp-ctbench" for device in captures},
        question=f"Destination 192.0.2.10 is unreachable from {board} through {fw}.",
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert len(tx.observations(CASE)) == 2
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 2
    assert reads == [(board, evpn), (fw, route)]
    actions = [a for a in log if a["kind"] == "action"]
    assert len(actions) == 2 * (1 + NO_PROGRESS_LIMIT)
    for i in range(66, 81):
        pair = actions[(i - 65) * 2:(i - 64) * 2]
        if i in (70, 75):
            assert all(a["feedback"]["status"] == "FAILED" and a["outcome"] == "EXECUTED"
                       for a in pair)
        elif i <= 71:
            assert [a["feedback"]["status"] for a in pair] == ["UNCHANGED"] * 2
            assert [a["feedback"]["observation_id"] for a in pair] == ["O1", "O2"]
            assert all("text" not in a["feedback"] for a in pair)
        else:
            assert all(a["reason_code"] == REPEATED_READ for a in pair)
    assert wires[3]["repetition_feedback"]["actions"][0]["new_material"] is False
    assert "复用 O1" in wires[4]["stall_feedback"]["guidance"]
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_alternating_reads_allow_new_ranges_and_commands(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "review.db")
    captures = {"EXAMPLE": {"ip addr": "".join(f"line {i}\n" for i in range(1, 81)),
                            "ip route": "new route\n"}}
    cli = read("ip addr")
    steps = iter([
        [cli, cli],
        *[[window(i + 1, 20) if i % 2 == 0 else
           ("read_cli", {**cli[1], "purpose": f"Verify detail {i}"})]
          for i in range(READ_BLOCK_ROUNDS)],
        [window(2, 3), cli,
         ("read_observation", {"observation_id": "O1", "line_range": [[2, 3], [45, 60]]}),
         read("ip route")],
        [window(1, 3)], [WAIT],
    ])
    _, _, reads = await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]), captures)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert reads == [("EXAMPLE", "ip addr"), ("EXAMPLE", "ip route")]
    actions = [a for a in log if a["kind"] == "action"]
    assert "text" not in actions[1]["feedback"]
    batch = actions[2 + READ_BLOCK_ROUNDS:]
    assert [a.get("reason_code") for a in batch[:4]] == [REPEATED_READ] * 2 + [None, None]
    visible, overlap = batch[2]["feedback"]["segments"]
    assert visible["text"] == "line 2\nline 3\n"
    assert overlap["text"] == "".join(f"line {i}\n" for i in range(45, 61))
    assert batch[3]["feedback"]["text"] == "new route\n"
    assert batch[4]["feedback"]["status"] == "UNCHANGED"
    assert sum(a["kind"] == "external_started" for a in log) == 2


async def test_guard_restores_evicted_raw_text(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restore.db")
    submitted = []
    cli = read("ip addr")
    marker = "original-route-entry"
    captures = {"EXAMPLE": {"ip addr": marker + "\n", "ip route": "another route\n"}}

    record = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})
    steps = iter([[cli], [record, read("ip route")], *[[window(1, 1, "O2")]] * 5,
                  [cli, window(1, 1)], [WAIT]])
    _, _, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), captures, submitted=submitted,
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert marker not in str(submitted[7]["messages"])
    assert turns[7]["read_guard"]
    assert reads == [("EXAMPLE", "ip addr"), ("EXAMPLE", "ip route")]
    restored = [e["feedback"] for e in log
                if e["kind"] == "action" and e["turn"] == turns[7]["turn"]]
    assert restored[0]["observation_id"] == restored[1]["observation_id"] == "O1"
    assert restored[0]["text"] == restored[1]["segments"][0]["text"] == marker + "\n"
    assert marker in str(submitted[8]["messages"])
    assert turns[8]["no_progress_rounds"] == 6


async def test_restart_in_guarded_batch(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0].get("reason_code") == REPEATED_READ:
            raise RuntimeError("interrupted batch")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupted batch"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    cli = read("ip addr")
    steps = iter([[cli], *[[cli]] * READ_BLOCK_ROUNDS, [window(1, 1), cli], [cli], [WAIT]])
    _, _, reads = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), {"EXAMPLE": {"ip addr": "route\n"}},
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert reads == [("EXAMPLE", "ip addr")]
    denied = [e for e in log if e.get("reason_code") == REPEATED_READ]
    assert [e["ordinal"] for e in denied] == [0, 1, 0]
    assert denied[0]["turn"] == denied[1]["turn"] != denied[2]["turn"]


async def test_verifier_gets_own_copy_of_static_material(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "verifier.db")
    cli = read("ip addr")
    owner = iter([[cli], [hypotheses(1)], [request("H1", "Check the path."), WAIT]])
    verifier_reads = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            return next(owner, [WAIT])
        if not verifier_reads:
            verifier_reads.append(ctx["instance_handle"])
            return [cli]
        return [inconclusive(ctx["inbound"][0], "Further path evidence is needed."), WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "original path\n"}},
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert reads == [("EXAMPLE", "ip addr")]
    first, second = [e for e in log if e["kind"] == "action" and e["name"] == "read_cli"]
    assert first["actor"] != second["actor"] == verifier_reads[0]
    assert first["feedback"]["observation_id"] == second["feedback"]["observation_id"] == "O1"
    assert second["feedback"]["text"] == "original path\n"
    assert not second["runtime_facts"]["physical_reads"]


@pytest.mark.parametrize("change", ["epoch", "archive", "failed"])
async def test_static_reuse_requires_valid_original(tmp_path, monkeypatch, change):
    store = SQLiteDomainStore(tmp_path / "stale.db")
    captures = {"EXAMPLE": {"ip addr": "" if change == "failed" else "original\n"}}
    steps = iter([[read("ip addr")], [read("ip addr")], [WAIT]])

    def respond(ctx):
        if ctx["projection"]["feedback"] and captures["EXAMPLE"]["ip addr"] != "replacement\n":
            captures["EXAMPLE"]["ip addr"] = "replacement\n"
            with store.transaction() as tx:
                if change == "epoch":
                    tx.record(CASE, kind="runtime_epochs", config_epoch="next", state_epoch="next")
                elif change == "archive":
                    raw = tx.observation(CASE, "O1").outputs[0]
                    next(tmp_path.rglob(raw.digest)).unlink()
        return next(steps, [WAIT])

    _, _, reads = await run_captures(store, monkeypatch, respond, captures)
    assert reads == [("EXAMPLE", "ip addr")] * 2
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
    assert actions[1]["feedback"]["observation_id"] == "O2"
    assert actions[1]["feedback"]["text"] == "replacement\n"
