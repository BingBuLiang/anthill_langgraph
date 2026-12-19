"""Offline checks for diagnosis guidance on the measured and delivered input."""

from copy import deepcopy

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import BLOCK, CAPTURE, A, B, window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive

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
            "evidence_index": [{"version_ref": f"E{i}"} for i in range(1, 11)],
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
