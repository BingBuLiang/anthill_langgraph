"""Wink wording is derived from the final model-visible view only."""

from copy import deepcopy
from json import dumps

import pytest
from anthill.context.projection import model_input

MENU = [{"function": {"name": name}} for name in (
    "save_diagnosis", "update_claim", "update_hypothesis", "read_evidence", "report",
    "read_observation", "search_observations", "query_topology",
)]


def decision(name, args, receipt):
    call = {"id": "k", "function": {"name": name, "arguments": dumps(args)}}
    return {
        "events": [], "capability": "diagnosis.general",
        "stall_feedback": {"reason_code": "REPEATED_NO_PROGRESS", "remaining_corrections": 1,
                           "guidance": "No progress."},
        "pos_wink": {"no_progress_rounds": 6, "guidance": "Change strategy."},
        "projection": {
            "native_history": [
                {"role": "assistant", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "k", "content": dumps(receipt)},
            ],
            "feedback": [{"turn": "t", "ordinal": 0, "name": name, "native_tool_call_id": "k"}],
        },
    }


def body(oid, text, first=1):
    return {"observation_id": oid, "stream": "stdout", "text": text,
            "line_range": [first, first + len(text.splitlines()) - 1]}


def evidence(view, ref, oid, lines, state):
    view["source_revision"] = {"presentation": {"evidence_states": [state]}}
    view["evidence_index"] = [{"evidence_id": ref, "observation_id": oid, "stream": "stdout",
                               "line_range": lines, "referenceable": state == "RESIDENT"}]


def save():
    return decision("save_diagnosis", {"kind": "CONCLUDE", "summary": "<locations>...</locations>"},
                    {"status": "FAILED", "errors": [{"path": "locations", "message": "private"}]})


def tip(ctx):
    return model_input(ctx, MENU)["pos_wink"]["guidance"]


def test_missing_locations_repairs_argument_shape_without_conflicting_suggestions():
    ctx = save()
    original = deepcopy(ctx)
    shown = model_input(ctx, MENU)
    text = shown["pos_wink"]["guidance"]
    assert all(word in text for word in ("locations", "summary", "array", "device", "sources"))
    assert "private" not in text and "<locations>" not in text
    assert shown["stall_feedback"]["remaining_corrections"] == 1
    assert "update_hypothesis" not in str(shown["stall_feedback"])
    assert ctx == original and tip(ctx) == text
    assert model_input(ctx, MENU[1:])["pos_wink"] == original["pos_wink"]


def test_path_comes_from_failed_item_and_current_tool_schema_only():
    ctx = decision("update_claim", {"claims": [{"sources": []}]}, {
        "status": "PARTIAL_SUCCESS",
        "errors": [{"path": "claims[0].sources", "message": "untrusted-text"}],
    })
    fn = {"name": "update_claim", "parameters": {"properties": {"claims": {"type": "array"}}}}
    hint = model_input(ctx, [{"function": fn}])["pos_wink"]["guidance"]
    assert "update_claim" in hint and "claims[0].sources" in hint
    assert "untrusted-text" not in hint
    assert tip(ctx) == ctx["pos_wink"]["guidance"]


def test_an_error_does_not_create_a_wink_or_replace_finalization():
    ctx = save()
    ctx["time_budget"] = {"phase": "FINALIZING"}
    ctx.update(instance_handle="A1", owner="A1")
    menu = [*MENU, {"function": {"name": "finish_diagnosis"}}]
    hint = model_input(ctx, menu)["pos_wink"]["guidance"]
    assert "finish_diagnosis" in hint and "locations" not in hint
    ctx.pop("pos_wink")
    assert "pos_wink" not in model_input(ctx, menu)


@pytest.mark.parametrize("change", ["old_id", "wrong_slot", "omitted", "no_feedback", "new_turn"])
def test_no_repair_from_unpaired_or_omitted_calls(change):
    ctx = save()
    p = ctx["projection"]
    if change == "old_id":
        p["feedback"][0]["native_tool_call_id"] = "old"
    elif change == "wrong_slot":
        p["feedback"][0]["ordinal"] = 1
    elif change == "omitted":
        p["native_history"][0]["tool_calls"][0]["function"]["arguments"] = "{}"
    elif change == "no_feedback":
        p["feedback"] = []
    else:
        latest = decision("save_diagnosis", {"kind": "PARTIAL"}, {"status": "SAVED"})
        p["native_history"].extend(latest["projection"]["native_history"])
    assert tip(ctx) == ctx["pos_wink"]["guidance"]


def test_missing_span_is_index_only_and_disappears_on_recovery():
    ctx = decision("update_claim", {"claims": [{"sources": ["E8"]}]}, {
        "status": "PARTIAL_SUCCESS",
        "errors": [{"path": "claims[0].sources[0]", "reference": "E8", "observation_id": "O2",
                    "line_ranges": [[4, 7]]}],
    })
    p = ctx["projection"]
    evidence(p, "E8", "O2", [4, 7], "INDEX_ONLY")
    assert all(word in tip(ctx) for word in ("E8", "O2", "4-7", "read_evidence"))
    evidence(p, "E8", "O2", [4, 7], "RESIDENT")
    assert "read_evidence" not in tip(ctx)


@pytest.mark.parametrize("status", ["SUCCEEDED", "UNCHANGED"])
def test_bounded_empty_page_uses_only_visible_literal_hits_in_other_captures(status):
    ctx = decision("search_observations", {"observation_ids": ["O2"], "query": "10.0.0.1"},
                   {"status": status, "matches": [], "truncated": False, "next_page": None})
    ctx["projection"]["evidence_bodies"] = [
        body("O2", "10.0.0.1"), body("O3", "10.0.0.10\nvia 10.0.0.1 untrusted-text", 50),
    ]
    text = tip(ctx)
    assert "O2" in text and "O3 L51" in text and "O3 L50" not in text
    assert "untrusted-text" not in text
    ctx["projection"]["evidence_bodies"] = []
    assert "O3" not in tip(ctx)


@pytest.mark.parametrize("change", [{"regex": True}, {"page": 2}, {"truncated": True},
                                    {"next_page": 2}, {"matches": [{"line": 3}]}])
def test_do_not_infer_empty_scope_from_partial_or_pattern_search(change):
    args = {"observation_ids": ["O2"], "query": "10.0.0.1"}
    receipt = {"status": "UNCHANGED", "matches": [], "truncated": False, "next_page": None}
    (args if "regex" in change or "page" in change else receipt).update(change)
    ctx = decision("search_observations", args, receipt)
    ctx["projection"]["evidence_bodies"] = [body("O3", "10.0.0.1")]
    assert tip(ctx) == ctx["pos_wink"]["guidance"]


def test_verifier_failed_path_points_to_visible_lines_not_a_verdict():
    ctx = decision("query_topology", {"layer": "l3", "dst_ip": "192.0.2.9"},
                   {"status": "FAILED"})
    ctx.update(capability="diagnosis.verifier", inbound=["Q4"],
               report_opportunity={"reason_code": "SUSTAINED_NO_PROGRESS"})
    ctx["pos_wink"]["guidance"] = "请换一种调查策略。"
    p = ctx["projection"]
    p["evidence_bodies"] = [
        body("O2", "192.0.3.0/24 via 10.1.1.1\n192.0.2.0/24 via 10.1.1.2", 20),
        body("O4", "ip address 10.1.1.20\n ip address 10.1.1.2 255.255.255.0", 7),
    ]
    evidence(p, "E3", "O2", [18, 30], "RESIDENT")
    text = tip(ctx)
    assert all(x in text for x in ("O2 L21", "E3", "O4 L8", "10.1.1.2", "核对"))
    assert "SUPPORTED" not in text
    latest = decision("query_topology", {"layer": "l3", "dst_ip": "192.0.2.9"},
                      {"status": "SUCCEEDED"})
    p["native_history"].extend(latest["projection"]["native_history"])
    assert "O4" not in tip(ctx)
    del p["native_history"][-2:]
    p["evidence_bodies"].pop()
    assert "O4" not in tip(ctx)


def test_unchanged_read_proposes_only_referenceable_coverage():
    ctx = decision("read_observation", {"observation_id": "O5", "line_range": [2, 4]},
                   {"status": "UNCHANGED", "observation_id": "O5", "line_ranges": [[2, 4]]})
    p = ctx["projection"]
    p["evidence_bodies"] = [body("O5", "a\nb\nc", 2)]
    evidence(p, "E4", "O5", [2, 4], "RESIDENT")
    assert "O5 L2-4" in tip(ctx) and "E4" in tip(ctx)
    evidence(p, "E4", "O5", [2, 3], "RESIDENT")
    assert "E4" not in tip(ctx)
    p.pop("evidence_bodies")
    assert "O5" not in tip(ctx)
