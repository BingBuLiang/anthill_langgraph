"""Wink wording is derived from the final model-visible view only."""

from copy import deepcopy
from json import dumps

import pytest

from anthill.context.projection import model_input
from anthill.reasoning.proposals import UpdateClaim
from anthill.reasoning.result_proposals import SaveDiagnosis
from anthill.tools.registry import tool_wire

MENU = [tool_wire("save_diagnosis", SaveDiagnosis)] + [{"function": {"name": name}} for name in (
    "update_claim", "update_hypothesis", "read_evidence", "report",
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
    hint = model_input(ctx, [tool_wire("update_claim", UpdateClaim)])["pos_wink"]["guidance"]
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


def test_bounded_empty_page_uses_only_visible_literal_hits_in_other_captures():
    ctx = decision("search_observations", {"observation_ids": ["O2"], "query": "10.0.0.1"},
                   {"status": "UNCHANGED", "matches": [], "truncated": False, "next_page": None})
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


def route_case(platform="ios", reverse=False):
    ctx = decision("query_topology", {"layer": "l3", "dst_ip": "192.0.2.9"},
                   {"status": "FAILED"})
    ctx.update(capability="diagnosis.verifier", inbound=["Q4"],
               report_opportunity={"reason_code": "SUSTAINED_NO_PROGRESS"})
    ctx["pos_wink"]["guidance"] = "请换一种调查策略。"
    p = ctx["projection"]
    entries = [("192.0.0.0/16", "10.1.1.1"), ("192.0.2.0/24", "10.1.1.2")]
    if reverse:
        entries.reverse()
    if platform == "ios":
        cmd = "show ip route"
        lines = [f"O {net} [110/2] via {hop}, 00:03:25, Gi0/2" for net, hop in entries]
    else:
        cmd = "display ip routing-table"
        lines = [f"{net} OSPF 10 2 D {hop} GE1/0/6" for net, hop in entries]
    routes = body("O2", "\n".join(["header"] * 19 + lines))
    config = body("O4", "\n".join(["!"] * 2 + [
        "interface Gi0/1", "ip address 10.1.1.1 255.255.255.0", "!", "interface Gi0/2",
        "description backup", "ip address 10.1.1.2 255.255.255.0", "!"]))
    p["evidence_bodies"] = [dict(routes, command=cmd, device="R1"),
                            dict(config, command="show running-config", device="R2")]
    p["observation_summary"] = [
        dict(observation_id=b["observation_id"], command=b["command"], device=b["device"],
             total_lines=b["line_range"][1], status="SUCCEEDED") for b in p["evidence_bodies"]
    ]
    return ctx


def test_verifier_failed_path_points_to_visible_lines_not_a_verdict():
    ctx = route_case()
    p = ctx["projection"]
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


def test_other_tool_uses_nested_schema_and_distinguishes_atomic_failure():
    ctx = decision("new_tool", {"items": [{"kind": "a"}]}, {
        "status": "FAILED", "errors": [{"path": "items[0].ports", "message": "secret"}]})
    schema = {"properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/Entry"}}},
              "$defs": {"Entry": {"properties": {"ports": {"type": "array", "minItems": 2,
                                                           "items": {"type": "integer"}}}}}}
    menu = [{"function": {"name": "new_tool", "parameters": schema}}]
    result = model_input(ctx, menu)["pos_wink"]["guidance"]
    assert all(s in result for s in ("items[0].ports", "array", "2", "integer"))
    assert "secret" not in result and "successful items" not in result
    schema["$defs"]["Entry"]["properties"].clear()
    assert model_input(ctx, menu)["pos_wink"] == ctx["pos_wink"]


def test_mixed_empty_search_and_split_read_hints_preserve_other_results():
    ctx = decision("search_observations", {"observation_ids": ["O3"], "query": "vrf BLUE-72"},
                   {"status": "UNCHANGED", "matches": [], "truncated": False, "next_page": None})
    p = ctx["projection"]
    call = {"id": "k2", "function": {"name": "read_observation",
                                    "arguments": dumps({"observation_id": "O9",
                                                        "line_range": [4, 5]})}}
    p["native_history"][0]["tool_calls"].append(call)
    p["native_history"].append({"role": "tool", "tool_call_id": "k2", "content": dumps({
        "status": "UNCHANGED", "observation_id": "O9", "line_ranges": [[4, 5]]})})
    p["feedback"].append({"turn": "t", "ordinal": 1, "name": "read_observation",
                          "native_tool_call_id": "k2"})
    p["evidence_bodies"] = [body("O9", "vrf BLUE-72", 5), body("O9", "first", 4)]
    assert all(s in tip(ctx) for s in ("O3", "O9 L5", "O9 L4-5"))
    p["evidence_bodies"].pop()
    assert "O9 L4-5" not in tip(ctx)
    p["evidence_bodies"][0]["partial"] = True
    assert "O9" not in tip(ctx)


def test_focus_and_counterevidence_apply_only_to_the_current_version():
    ctx = decision("read_observation", {"observation_id": "O1", "line_range": [1, 1]},
                   {"status": "UNCHANGED", "observation_id": "O1", "line_ranges": [[1, 1]]})
    ctx.update(capability="diagnosis.verifier", instance_handle="A8", inbound=["Q5"])
    ctx["pos_wink"].update(pattern="Drift", guidance="Recheck the necessary condition.")
    p = ctx["projection"]
    p["evidence_bodies"] = [body("O1", "visible")]
    p["_cognition_ids"] = {"hyp:abc": "H1", "claim:def": "C7", "claim:other": "C8"}
    p["cognition"] = {
        "focus": "H1@2",
        "nodes": [{"version_ref": pin, "producer": {"instance_handle": "A8"}}
                  for pin in ("hyp:abc@2", "claim:def@3", "claim:other@2")],
        "relations": [
            {"source": {"ref": source, "version": version},
             "target": {"ref": "hyp:abc", "version": target}, "relation": "REFUTES",
             "producer": {}, "ref": source, "communication_id": f"rel:{target}"}
            for source, version, target in (("claim:def", 3, 2), ("claim:other", 2, 1))
        ],
    }
    text = tip(ctx)
    assert "H1@2" in text and "C7@3" in text and "C8" not in text
    assert "necessary condition" in text and "O1 L1" in text and "claim:" not in text
    ctx["pos_wink"].update(pattern="stalled_investigation", guidance="Original stalled advice.")
    assert "Original stalled advice." in tip(ctx) and "C7@3" in tip(ctx)


def test_cycle_points_to_recent_tool_order_without_inventing_a_repeated_sequence():
    ctx = decision("read_observation", {"observation_id": "O5", "line_range": [2, 4]},
                   {"status": "UNCHANGED", "observation_id": "O5", "line_ranges": [[2, 4]]})
    ctx["pos_wink"].update(pattern="Cycle", guidance="Review the cycle.")
    prev = decision("search_observations", {"query": "test"}, {"status": "SUCCEEDED"})
    ctx["projection"]["native_history"][:0] = prev["projection"]["native_history"]
    text = tip(ctx)
    assert "search_observations" in text and "read_observation" in text and "cycle" in text


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("platform", ["ios", "vrp"])
def test_longest_prefix_is_independent_of_route_order_and_platform(platform, reverse):
    ctx = route_case(platform, reverse)
    assert all(s in tip(ctx) for s in ("192.0.2.0/24", "10.1.1.2", "O4 L8"))
    assert "10.1.1.1" not in tip(ctx)


@pytest.mark.parametrize("problem", [
    "hidden", "truncated", "vrf", "short", "duplicate", "ecmp", "missing_metadata",
    "invalid_query", "wrong_device", "other_domain", "open_block",
])
def test_no_single_route_candidate_on_missing_or_ambiguous_input(problem):
    ctx = route_case()
    p = ctx["projection"]
    routes, config = p["evidence_bodies"]
    if problem == "hidden":
        p["observation_summary"][0]["total_lines"] += 1
    if problem == "truncated":
        p["observation_summary"][0]["truncated"] = True
    if problem == "vrf":
        config["text"] = config["text"].replace("description backup", "ip vrf forwarding blue")
    if problem == "short":
        config["text"] = config["text"].replace("description backup\n", "")
    if problem == "duplicate":
        p["evidence_bodies"].append(dict(config, observation_id="O7", device="R3"))
        p["observation_summary"].append(dict(p["observation_summary"][1], observation_id="O7",
                                             device="R3"))
    if problem == "ecmp":
        routes["text"] = routes["text"].replace("192.0.0.0/16", "192.0.2.0/24")
    if problem == "missing_metadata":
        del p["observation_summary"]
    if problem == "invalid_query":
        p["native_history"][1]["content"] = dumps({"status": "FAILED",
                                                   "errors": [{"path": "src_ip"}]})
    if problem in {"wrong_device", "other_domain"}:
        extra = {"device": "R9"} if problem == "wrong_device" else {"vrf": "blue"}
        p["native_history"][0]["tool_calls"][0]["function"]["arguments"] = dumps(
            {"layer": "l3", "dst_ip": "192.0.2.9", **extra})
    if problem == "open_block":
        config["text"] = config["text"].removesuffix("!") + "description unfinished"
    assert "10.1.1.2" not in tip(ctx)
