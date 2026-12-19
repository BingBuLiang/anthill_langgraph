"""Offline checks for diagnosis guidance on the measured and delivered input."""

from copy import deepcopy

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import CAPTURE, A, B, window
from test_runtime_evaluation import GDA, HVA

from anthill.context.projection import model_input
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
