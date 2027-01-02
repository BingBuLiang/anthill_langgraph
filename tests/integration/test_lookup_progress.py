"""Current ToolFeedback on the production Host and offline SDK path."""

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import hypotheses
from test_runtime_evaluation import CASE, WAIT
from test_verifier_pos_wink import window

from anthill.host.loop import NO_PROGRESS_LIMIT, READ_BLOCK_ROUNDS
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CAPTURES = {"EXAMPLE": {"ip addr": "client\nroute\n", "ip route": "next hop\n"}}


def search(query):
    return "search_observations", {
        "observation_ids": ["O1"], "query": query, "purpose": "Check reachability.",
    }


async def run_steps(tmp_path, monkeypatch, steps, mode="assist"):
    store = SQLiteDomainStore(tmp_path / "progress.db")
    actions = iter(steps)
    _, wires, _ = await run_captures(
        store, monkeypatch, lambda _: next(actions, [WAIT]), CAPTURES, pos_wink=mode,
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    turns = [e for e in log if e["kind"] == "invoked"]
    return log, turns, wires


async def test_host_wink_repairs_missing_locations_on_the_wire(tmp_path, monkeypatch):
    save = ("save_diagnosis", {"kind": "CONCLUDE", "hypothesis": "H1@1",
                               "summary": "Failure on EXAMPLE. <locations>EXAMPLE</locations>"})
    steps = [[hypotheses(1)], *([[save]] * 7), [WAIT]]
    log, _, wires = await run_steps(tmp_path, monkeypatch, steps)
    failures = [e["feedback"] for e in log if e.get("name") == "save_diagnosis"]
    assert len(failures) == 7 and all(f["errors"][0]["path"] == "locations" for f in failures)
    hints = [ctx for ctx in wires if ctx.get("pos_wink")]
    assert hints
    for ctx in hints:
        hint = ctx["pos_wink"]["guidance"]
        assert "locations" in hint and "summary" in hint and "array" in hint
        assert "update_hypothesis" not in str(ctx.get("stall_feedback"))


@pytest.mark.parametrize("mode", ["assist", "shadow", "off"])
async def test_empty_search_wink_points_to_another_visible_capture(tmp_path, monkeypatch, mode):
    steps = [[read("ip addr")], [read("ip route")], [search("next")], [search("next")], [WAIT]]
    _, turns, wires = await run_steps(tmp_path, monkeypatch, steps, mode)
    if mode != "assist":
        assert all("pos_wink" not in wire for wire in wires)
        return
    assert turns[4]["pos_wink"]["attempted"]
    hint = wires[4]["pos_wink"]["guidance"]
    assert "next" in hint and "O1" in hint and "O2 L1" in hint
    assert "next hop" not in hint


@pytest.mark.parametrize("mode", ["assist", "shadow", "off"])
async def test_mixed_search_stops_after_repeated_empty_page(tmp_path, monkeypatch, mode):
    batch = [search("missing"), search("client")]
    log, turns, wires = await run_steps(
        tmp_path, monkeypatch, [[read("ip addr")], *([batch] * 20)], mode,
    )
    searches = [e for e in log if e.get("name") == "search_observations"]
    assert [e["feedback"]["status"] for e in searches] == (
        ["SUCCEEDED"] * 2 + ["UNCHANGED"] * (2 * NO_PROGRESS_LIMIT)
    )
    assert [e.get("no_progress_rounds", 0) for e in turns[2:]] == list(range(NO_PROGRESS_LIMIT))
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    if mode == "assist":
        assert all(e["pos_wink"]["last_sample"] == "CONFIRMED_IDLE" for e in turns[3:])
        for count, wire in enumerate(wires[3:], 1):
            wink = wire["pos_wink"]
            assert wink["no_progress_rounds"] == count
            assert wink["pattern"] == "short_repeat"
            assert wink["facts"] == ["All searches in the last round returned unchanged results."]
            assert turns[count + 2]["pos_wink"].get("host_triggered", False) == (
                count >= READ_BLOCK_ROUNDS
            )
    else:
        assert all("pos_wink" not in wire for wire in wires)
        if mode == "shadow":
            assert turns[-1]["pos_wink"]["host_triggered"]
            assert turns[-1]["pos_wink"]["suppressed"] == "SHADOW_ONLY"


async def test_host_continues_after_pos_recovers_until_progress(tmp_path, monkeypatch):
    from anthill.context.pos_wink import Score
    from anthill.host import pos_wink

    # Isolate recovery from the real Host counter and the real search receipts.
    detect = pos_wink._detect

    def recover(*args):
        if args[-1]["round"] >= 8:
            return None, None
        return detect(*args)

    monkeypatch.setattr(pos_wink, "_detect", recover)
    monkeypatch.setattr(pos_wink, "score", lambda *a, **kw: Score(valid=8, h=1))
    steps = [[read("ip addr")], *([[search("absent")]] * 9), [read("ip route")], [WAIT]]
    _, turns, wires = await run_steps(tmp_path, monkeypatch, steps)
    assert wires[7]["pos_wink"]["pattern"] == "short_repeat"
    assert turns[7]["pos_wink"]["host_triggered"]
    for i in range(8, 11):
        mark = turns[i]["pos_wink"]
        assert mark["host_triggered"] and "active" not in mark
        wink = wires[i]["pos_wink"]
        assert "pattern" not in wink and wink["no_progress_rounds"] == i - 2
        assert "different investigation strategy" in wink["guidance"]
    assert "pos_wink" not in wires[11]
    assert turns[11].get("no_progress_rounds", 0) == 0


@pytest.mark.parametrize("cycle", ["ab", "abc", "aab"])
async def test_nonadjacent_lookup_results(tmp_path, monkeypatch, cycle):
    queries = [*dict.fromkeys(cycle), *(cycle * 10)]
    log, turns, _ = await run_steps(
        tmp_path, monkeypatch, [[read("ip addr")], *[[search("missing-" + q)] for q in queries]],
    )
    start = 1 + len(set(cycle))
    assert [t.get("no_progress_rounds", 0) for t in turns[start:]] == list(range(NO_PROGRESS_LIMIT))
    assert all(t["pos_wink"]["last_sample"] == "CONFIRMED_IDLE" for t in turns[start + 1:])
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_read_guard_on_current_receipts(tmp_path, monkeypatch):
    log, turns, wires = await run_steps(
        tmp_path, monkeypatch, [[read("ip addr")], *([[window(1, 1)]] * 20)],
    )
    assert len(turns) == 1 + NO_PROGRESS_LIMIT
    start = 1 + READ_BLOCK_ROUNDS
    assert not turns[start - 1].get("read_guard")
    assert turns[start]["read_guard"][0]["rounds"] == READ_BLOCK_ROUNDS
    remaining = NO_PROGRESS_LIMIT - READ_BLOCK_ROUNDS
    assert wires[start]["stall_feedback"]["remaining_corrections"] == remaining
    assert all("pos_wink" not in w for w in wires[start:])
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_new_lookup_and_material_reset_the_counter(tmp_path, monkeypatch):
    same = search("not here")
    steps = [[read("ip addr")], [same], [same], [same], [same, search("another")],
             [same], [read("ip route")], [WAIT]]
    _, turns, _ = await run_steps(tmp_path, monkeypatch, steps)
    assert [t.get("no_progress_rounds", 0) for t in turns[2:8]] == [0, 1, 2, 0, 1, 0]


async def test_lookup_cycle_across_tools(tmp_path, monkeypatch):
    batch = [
        ("search_evidence", {"purpose": "Check recorded evidence."}),
        ("query_topology", {"purpose": "Check the local topology."}),
        ("list_commands", {"device": "EXAMPLE"}),
        ("load_skill", {"skill_id": "diagnostic.l3_reachability"}),
    ]
    log, turns, _ = await run_steps(tmp_path, monkeypatch, [[x] for x in batch * 6])
    results = [e for e in log if e["kind"] == "action"]
    assert [e["outcome"] for e in results] == ["EXECUTED"] * (4 + NO_PROGRESS_LIMIT)
    assert [e["feedback"]["status"] for e in results if e["name"] == "load_skill"] == [
        "LOADED"
    ] * 4
    assert results[0]["feedback"]["matches"] == [] and results[2]["result"]["commands"]
    assert [t.get("no_progress_rounds", 0) for t in turns[4:]] == list(range(NO_PROGRESS_LIMIT))
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_same_cli_and_registered_evidence_do_not_reset_progress(tmp_path, monkeypatch):
    record = "record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]}
    evidence = "read_evidence", {"evidence_id": "E1"}
    steps = [[read("ip addr")], [record], [evidence], [read("ip addr")], [record], [WAIT]]
    log, turns, _ = await run_steps(tmp_path, monkeypatch, steps)
    statuses = [e["feedback"]["status"] for e in log if e["kind"] == "action" and "feedback" in e]
    assert statuses[:5] == ["SUCCEEDED", "RECORDED", "UNCHANGED", "UNCHANGED", "UNCHANGED"]
    assert [t.get("no_progress_rounds", 0) for t in turns[2:6]] == [0, 1, 2, 3]


async def test_unknown_preserves_count_until_budget_exhaustion(tmp_path, monkeypatch):
    from anthill.evidence.search import SearchObservationsTool
    from anthill.host.budget import BudgetResource
    from anthill.tools.feedback import ToolFeedback

    execute = SearchObservationsTool.execute

    def uncertain(self, arguments, context):
        if arguments["query"] == "unproven":
            return ToolFeedback(status="UNKNOWN")
        return execute(self, arguments, context)

    monkeypatch.setattr(SearchObservationsTool, "execute", uncertain)
    store = SQLiteDomainStore(tmp_path / "unknown.db")
    steps = iter([[read("ip addr")], [search("missing")], [search("missing")]])
    await run_captures(
        store, monkeypatch, lambda _: next(steps, [search("unproven")]), CAPTURES,
        quotas={BudgetResource.NETWORK_READ: None, BudgetResource.LLM_CALL: 9}, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    turns = [e for e in log if e["kind"] == "invoked"]
    assert len(turns) == 9
    assert [e["no_progress_rounds"] for e in turns[3:]] == [1] * 6
    assert all(e["pos_wink"]["last_sample"].startswith("UNKNOWN") for e in turns[4:])
    assert log[-1]["reason_code"] == "BUDGET_EXHAUSTED"


async def test_reuse_requires_current_source_and_equivalent_page(tmp_path, monkeypatch):
    from anthill.evidence.raw_outputs import RawOutputStore

    store = SQLiteDomainStore(tmp_path / "version.db")
    stamp = RawOutputStore.archive_stamp
    version = 0

    def revision(archive, digest, size):
        return (*stamp(archive, digest, size), version)

    monkeypatch.setattr(RawOutputStore, "archive_stamp", revision)
    name, args = search("absent")
    steps = iter([[read("ip addr")], [(name, args)],
                  [(name, dict(args, purpose="Check again.", page=1, regex=False))],
                  [(name, args)], [(name, args)], [(name, dict(args, page=2))], [WAIT]])

    def respond(ctx):
        nonlocal version
        if ctx.get("pos_wink"):
            version = 1
        return next(steps, [WAIT])

    await run_captures(store, monkeypatch, respond, CAPTURES, pos_wink="assist")
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    actions = [e for e in log if e.get("name") == name and e["kind"] == "action"]
    assert [a["feedback"]["status"] for a in actions] == [
        "SUCCEEDED", "UNCHANGED", "SUCCEEDED", "UNCHANGED", "SUCCEEDED",
    ]
    sources = [a["runtime_facts"]["search_sources"] for a in actions]
    assert sources[0] == sources[1] != sources[2] == sources[3]
    turns = [e for e in log if e["kind"] == "invoked"]
    assert [t.get("no_progress_rounds", 0) for t in turns[2:7]] == [0, 1, 0, 1, 0]
    assert turns[4]["pos_wink"]["last_sample"] == "UNKNOWN_DIAGNOSTIC_PROGRESS"
