"""Offline checks for diagnosis guidance on the measured and delivered input."""

from copy import deepcopy

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, B, window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive

from anthill.context.feedback import diagnostic_read_feedback
from anthill.context.projection import model_input
from anthill.host import loop, runtime
from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def context():
    return {
        "capability": GDA, "owner": "A2", "instance_handle": "A2",
        "events": [], "backlog": 0, "outbound": [],
        "stall_feedback": {
            "reason_code": "REPEATED_READ", "repeated_rounds": 3, "guidance": "original",
        },
        "projection": {
            "diagnostic_hypotheses": [], "feedback": [],
            "evidence_index": [
                {"version_ref": f"E{i}", "observation_id": "O1",
                 "device": "EXAMPLE", "command": "ip addr", "referenceable": True}
                for i in range(1, 11)
            ],
            "source_revision": {"presentation": {"evidence_states": ["RESIDENT"] * 10}},
        },
    }


def guidance(ctx):
    original = deepcopy(ctx)
    control = model_input({k: v for k, v in ctx.items() if k != "stall_feedback"})
    visible = model_input(ctx)
    assert visible == model_input(ctx)
    assert original == ctx
    text = visible["stall_feedback"]["guidance"]
    notice = {**original["stall_feedback"], "guidance": text}
    assert visible == {**control, "stall_feedback": notice}
    return text


def test_resident_count_is_only_a_fact():
    ctx = context()
    text = guidance(ctx)
    assert "10 条" in text and "可检验" in text
    view = ctx["projection"]
    view["evidence_index"][1]["version_ref"] = "E1"
    assert guidance(ctx) == text.replace("10 条", "9 条")
    states = view["source_revision"]["presentation"]["evidence_states"]
    states[:] = ["INDEX_ONLY", "PREVIOUSLY_DELIVERED"] * 5
    assert guidance(ctx) == text.replace("10 条", "0 条")
    ctx["stall_feedback"]["remaining_corrections"] = 3
    assert "可能被拒绝" in guidance(ctx)


@pytest.mark.parametrize("change", [
    {"capability": HVA}, {"capability": SCOPING}, {"owner": "A1"}, {"backlog": 1},
    {"events": [{"system": {"kind": "coverage_review"}}]}, {"handoff": {"attempt": 1}},
    {"report_opportunity": {"guidance": "report"}},
    {"stall_feedback": {"reason_code": "OTHER", "guidance": "original"}},
])
def test_other_contexts_unchanged(change):
    assert guidance(context() | change) == "original"


def test_only_visible_candidates_and_applicable_reports():
    ctx = context()
    candidate = {"version_ref": "H1@1", "reports": [{"applicable": False}]}
    ctx["projection"]["diagnostic_hypotheses"] = [candidate]
    assert "独立验证" in guidance(ctx)
    candidate["reports"][0]["applicable"] = True
    assert "适用报告" in guidance(ctx)
    ctx["outbound"] = ["Q1"]
    text = guidance(ctx)
    assert "在途请求" in text and "验证" not in text
    del ctx["projection"]["diagnostic_hypotheses"]
    assert guidance(ctx) == "original"


async def test_q1_range_offsets_and_advisory(tmp_path, monkeypatch):
    # The second range starts a round earlier. The first denial affects only that range.
    steps = iter([[read("ip addr")], [B, window(2, 4)], *([[A, B]] * 7)])
    _, wires, _ = await run_captures(
        SQLiteDomainStore(tmp_path / "q1.db"), monkeypatch, lambda _: next(steps), CAPTURE,
    )
    assert len(wires) == 9
    assert all("stall_feedback" not in row for row in wires[:4])
    for row in wires[4:6]:
        assert "可检验" in row["stall_feedback"]["guidance"]
        assert "remaining_corrections" not in row["stall_feedback"]
    notice = wires[6]["stall_feedback"]
    assert notice["remaining_corrections"] == 3
    assert "可能被拒绝" in notice["guidance"]
    assert [r.get("reason_code") for r in wires[7]["projection"]["feedback"]] == [None, BLOCK]
    assert wires[7]["stall_feedback"]["remaining_corrections"] == 2
    assert "上轮至少一项" in wires[7]["stall_feedback"]["guidance"]
    assert wires[8]["stall_feedback"]["remaining_corrections"] == 1
    assert "当前任务" in wires[8]["stall_feedback"]["guidance"]


def test_only_a_recent_confirmed_rejection_triggers_replanning():
    ctx = context()
    receipt = {"name": "read_observation", "reason_code": BLOCK}
    ctx["projection"]["feedback"] = [receipt]
    assert guidance(ctx) == "original"
    notice = ctx["stall_feedback"]
    for invalid in (0, -1, True, None):
        notice["remaining_corrections"] = invalid
        assert guidance(ctx) == "original"
    notice["remaining_corrections"] = 2
    assert "收到版本引用后" in guidance(ctx)
    ctx["outbound"] = ["Q1"]
    assert "在途请求" in guidance(ctx) and "独立验证" not in guidance(ctx)
    receipt["outcome"] = "EXECUTED"
    assert guidance(ctx) == "original"
    receipt.update(name="read_cli", outcome="REJECTED")
    assert guidance(ctx) == "original"
    receipt["name"] = "read_observation"
    ctx["projection"].update(feedback=[], history_index=[{"actions": [receipt]}])
    assert "可能被拒绝" in guidance(ctx)


@pytest.mark.parametrize("delegate", [False, True])
async def test_replan_after_restart_allows_investigation_or_delegation(
    tmp_path, monkeypatch, delegate,
):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0].get("reason_code") == BLOCK:
            raise RuntimeError("restart after rejection")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="restart after rejection"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    turns = []
    verified = []

    def respond(ctx):
        if ctx["capability"] == HVA:
            verified.append(ctx["events"][0]["message"]["hypothesis"])
            return [inconclusive(ctx["inbound"][0], "Need another observation."), WAIT]
        turns.append(ctx)
        n = len(turns)
        if n == 1:
            return [read("ip addr")]
        if n < 8:
            return [A, B]
        if n == 8:
            assert "上轮至少一项" in ctx["stall_feedback"]["guidance"]
            return [hypotheses(1)] if delegate else [window(3, 3)]
        feedback = ctx["projection"]["feedback"]
        if n == 9:
            assert feedback[0]["outcome"] == "EXECUTED"
            if delegate:
                assert "stall_feedback" not in ctx
                [version] = feedback[0]["result"]["hypotheses"]
                return [request(version, "Check the path."), WAIT]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert len(turns) >= 9
    if delegate:
        [delivered] = turns[8]["projection"]["feedback"][0]["result"]["hypotheses"]
        assert delivered.endswith("@1") and verified == [delivered]
    else:
        assert not verified
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(e.get("reason_code") == BLOCK for e in log) == 2
    assert not any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)


@pytest.mark.parametrize("same", [False, True])
async def test_visible_reads_warn_once_on_third_turn(tmp_path, monkeypatch, same):
    captures = {name: {"ip addr": "command\nversion\n"} for name in ("EXAMPLE", "SW_1", "SW_2")}
    reads = [[A if same else window(1, 40, oid)] for oid in ("O1", "O2", "O3", "O1", "O2")]
    steps = iter([[read("ip addr", name) for name in captures], *reads, [WAIT], [WAIT]])
    _, wires, _ = await run_captures(
        SQLiteDomainStore(tmp_path / "visible.db"), monkeypatch, lambda _: next(steps), captures,
    )
    assert [i for i, ctx in enumerate(wires) if "investigation_feedback" in ctx] == [4]
    assert "fully visible" in wires[4]["investigation_feedback"]["guidance"]
    if same:
        assert wires[4]["repetition_feedback"]["count"] == 3
        assert wires[4]["stall_feedback"]["repeated_rounds"] == 3


def read_interval(count=3):
    basis = {"execution": "v1", "case": 1, "topology": "t", "dependencies": []}
    history, journal = [], []
    for i in range(count):
        oid, turn = f"O{i}", f"T{i}"
        result = {
            "status": "OK", "text": "same", "_archive_digest": "same-digest",
            "observation_id": oid, "stream": "stdout", "_redelivered": True,
            "start_byte": 0, "end_byte": 4, "byte_range": [0, 4],
        }
        action = {"turn": turn, "name": "read_observation", "outcome": "EXECUTED", "result": result}
        history.append(({"tool_calls": [{}]}, [action]))
        resident = [[oid, "stdout", 0, 3, "E1"], [oid, "stdout", 2, 4, "E2"]]
        journal.extend([
            {"kind": "invoked", "actor": "A2", "turn": turn,
             "basis": {**basis, "presentation": {"resident": resident}}},
            {"kind": "material_delivered", "actor": "A2", "turn": turn, "raw_spans": ["E1", "E2"]},
        ])
    return history, journal, basis


@pytest.mark.parametrize("change", [
    "partial", "evicted", "different_source", "message", "diagnosis", "task", "mixed",
    "failed", "budget", "empty", "unknown", "truncated", "same_turn", "unconfirmed",
    "wrong_turn", "wrong_stream", "partial_batch",
])
def test_visible_read_interval_requires_complete_prior_coverage(change):
    history, journal, basis = read_interval()
    assert diagnostic_read_feedback(history, journal, "A2", "T0", basis)
    reply, actions = history[-1]
    result = actions[0]["result"]
    resident = journal[-2]["basis"]["presentation"]["resident"]
    if change == "partial":
        resident[1][3] = 3
    elif change == "evicted":
        resident.clear()
    elif change == "different_source":
        result["observation_id"] = "other"
    elif change == "message":
        journal.insert(3, {"kind": "delivery", "actor": "A2", "confirmed": [12]})
    elif change == "diagnosis":
        journal.insert(3, {"kind": "cognition_committed", "task_id": "T0", "changed": True})
    elif change == "task":
        basis["execution"] = "v2"
    elif change == "mixed":
        actions.append({"turn": "T2", "name": "record_hypotheses", "outcome": "EXECUTED"})
        reply["tool_calls"].append({})
    elif change == "failed":
        result["status"] = "READ_FAILED"
    elif change == "budget":
        actions[0].update(outcome="REJECTED", reason_code="BUDGET_EXCEEDED")
    elif change == "empty":
        result["text"] = ""
    elif change == "unknown":
        journal.pop()
    elif change == "truncated":
        result["window_truncated"] = True
    elif change == "same_turn":
        # No input receipt covers this window, even if an earlier call returned it.
        resident.clear()
        actions.append(deepcopy(actions[0]))
        actions[0]["result"]["_redelivered"] = False
        reply["tool_calls"].append({})
    elif change == "unconfirmed":
        journal[-1]["raw_spans"] = ["E1"]
    elif change == "wrong_turn":
        journal[-1]["turn"] = "T1"
    elif change == "wrong_stream":
        result["stream"] = "stderr"
    elif change == "partial_batch":
        actions.append(deepcopy(actions[0]))
        actions[-1]["result"].update(end_byte=5, byte_range=[0, 5], text="same!")
        reply["tool_calls"].append({})
    assert diagnostic_read_feedback(history, journal, "A2", "T0", basis) is None


@pytest.mark.parametrize("fresh", [2, 3])
def test_visible_read_interval_restarts_after_new_bytes(fresh):
    history, journal, basis = read_interval(8)
    history[fresh][1][0]["result"]["_redelivered"] = False
    notices = [n for n in range(1, 9) if diagnostic_read_feedback(
        history[:n], journal[:2 * n], "A2", "T0", basis,
    )]
    assert notices == ([6] if fresh == 2 else [3, 7])


def test_only_confirmed_material_counts_for_cached_cli_and_current_evidence():
    history, journal, basis = read_interval()
    cli, evidence = (actions[0] for _, actions in history[:2])
    cli["name"] = "read_cli"
    cli["result"].update(status="SUCCEEDED", cli_status="OUTPUT_PRESENT",
                         physical_reads=0, raw_delivery="ATTACHED")
    evidence["name"] = "inspect_evidence"
    evidence["result"].update(status="CURRENT")
    del evidence["result"]["_redelivered"]
    assert diagnostic_read_feedback(history, journal, "A2", "T0", basis)
    cli["result"]["physical_reads"] = 1
    assert diagnostic_read_feedback(history, journal, "A2", "T0", basis) is None
    cli["result"]["physical_reads"] = 0
    evidence["result"]["status"] = "HISTORICAL_ONLY"
    assert diagnostic_read_feedback(history, journal, "A2", "T0", basis) is None
