"""Correction rounds through the offline SDK and Host scheduler."""
import json

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_host_read_loop import A, B, CAPTURE
from test_host_rejected_loop import BLOCK, PAIR, events
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import GDA, WAIT, inconclusive
from test_runtime_p2a import ABSTAIN, finish

from anthill.context.feedback import rejection_signature
from anthill.ctbench.session import CTBenchReadPolicy
from anthill.host import executor, policy
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

MISS = PAIR[0]
CATALOG = "list_commands", {"device": "EXAMPLE"}
BAD_FINISH = "finish_diagnosis", {}
SEARCH = "search_observations", {"purpose": "Locate matches.", "observations": ["O1"], "query": "command"}


@pytest.mark.parametrize("name", [
    "finish", "cancel", "submit_claims", "propose_result", "propose_hypotheses", "does_not_exist",
])
async def test_unexposed_name_stalls_under_its_requested_name(tmp_path, monkeypatch, name):
    store = SQLiteDomainStore(tmp_path / "unexposed.db")
    _, wires, _ = await run_captures(
        store, monkeypatch, lambda _: [(name, {})], CAPTURE, quotas={BudgetResource.LLM_CALL: 12},
    )
    log = events(store)
    assert len(wires) == 7 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    actions = [e for e in log if e["kind"] == "action"]
    assert len(actions) == 7
    for event in actions:
        assert event["name"] == name and event["outcome"] == "REJECTED"
        assert event["reason_code"] == "INVALID_ACTION"
        assert event["detail"][0]["error_type"] == "TOOL_NOT_EXPOSED"
    for count, wire in enumerate(wires[2:], 2):
        hint = wire["repetition_feedback"]
        assert (hint["tool"], hint["count"]) == (name, count)


async def test_unexposed_names_do_not_share_denials(tmp_path, monkeypatch):
    # Neither name is exposed to GDA. Identical arguments and errors must remain separate.
    store = SQLiteDomainStore(tmp_path / "distinct.db")
    names = iter(["submit_claims"] * 6 + ["record_claims"] * 7)
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: [(next(names), {})], CAPTURE)
    assert len(wires) == 13 and events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    assert "repetition_feedback" not in wires[7]
    assert wires[8]["repetition_feedback"]["count"] == 2


async def test_current_finish_after_rejected_old_name(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "current.db")
    args = {"results": ["R1"]}
    steps = iter([[ABSTAIN]] + [[("finish", args)]] * 6 + [[("finish_diagnosis", args)]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = events(store)
    assert len(wires) == 8 and any(e["kind"] == "finished" for e in log)
    assert [(e["name"], e["outcome"]) for e in log if e["kind"] == "action"][1:] == (
        [("finish", "REJECTED")] * 6 + [("finish_diagnosis", "ACCEPTED")]
    )


@pytest.mark.parametrize("batch", [
    [MISS, CATALOG], [MISS, BAD_FINISH, WAIT], [BAD_FINISH], [MISS, query()],
    [MISS, CATALOG, query()],
])
async def test_identical_batches_stop(tmp_path, monkeypatch, batch):
    store = SQLiteDomainStore(tmp_path / "stop.db")
    steps = iter([batch, batch[::-1], batch, batch, batch, batch, batch[::-1]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    assert len(wires) == 7
    assert events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    if BAD_FINISH in batch:
        assert all(e["reason_code"] == "FINISH_PROPOSAL_REQUIRED"
                   for e in events(store) if e.get("name") == "finish_diagnosis")


@pytest.mark.parametrize("new", [SEARCH, query(), CATALOG])
async def test_first_result_reaches_next_turn_once(tmp_path, monkeypatch, new):
    store = SQLiteDomainStore(tmp_path / "fresh.db")
    steps = iter([[read("ip addr")], *([[MISS]] * 6), [MISS, new], [new, MISS]])
    seen = []

    def respond(ctx):
        seen.append(ctx)
        return next(steps)

    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert len(seen) == 9
    result = seen[-1]["projection"]["feedback"][1]
    assert result["name"] == new[0] and result["outcome"] == "EXECUTED"
    if new == SEARCH:
        hit = result["result"]["matches"][0]
        assert hit == {"line": 1, "read": {"observation": "O1", "lines": [1, 2]}}
        assert seen[-1]["projection"]["observation_summary"]["EXAMPLE"][0]["visible_ranges"] == [[0, 8]]
        assert json.dumps(seen[-1]).count("command\\n") == 1
        receipt = [e for e in events(store) if e["kind"] == "material_delivered"][-1]
        assert receipt["raw_spans"] == ["window:O1:0:8"]
    assert events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_cli_purpose_and_bounded_feedback(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "cli.db")
    commands = ["display clock", "display version", "display password secret-value"]
    seen = []

    def respond(ctx):
        assert len(seen) < 7
        seen.append(ctx)
        return [("read_cli", dict(read(cmd)[1], purpose=f"private-purpose {len(seen)}"))
                for cmd in commands]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert len(seen) == 7 and events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    hints = seen[3]["repetition_feedback"]["actions"]
    assert [h["arguments"] for h in hints[:2]] == [
        {"device": "EXAMPLE", "command": c} for c in commands[:2]
    ]
    assert all(h["count_unit"] == "calls" and h["last_tool_call_id"] for h in hints)
    assert "private-purpose" not in json.dumps(hints) and "secret-value" not in json.dumps(hints)


@pytest.mark.parametrize("action", [CATALOG, ("list_commands", {})])
async def test_repaired_wire_length_reenters_validation(tmp_path, monkeypatch, action):
    store = SQLiteDomainStore(tmp_path / "length.db")
    seen = []

    def reply(ctx, payload):
        if len(seen) <= 6:
            fn = payload["choices"][0]["message"]["tool_calls"][0]["function"]
            fn["arguments"] = " " * 65536 + fn["arguments"]

    def respond(ctx):
        seen.append(ctx)
        return [action] if len(seen) <= 7 else [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURE, wire_reply=reply)
    issue = seen[1]["projection"]["feedback"][0]["detail"][0]
    assert issue["error_type"] == "TOOL_ARGUMENTS_TOO_LARGE"
    result = seen[7]["projection"]["feedback"][0]
    if action == CATALOG:
        assert result["outcome"] == "EXECUTED" and result["result"]["commands"]
    else:
        assert result["reason_code"] == "INVALID_ACTION"
        assert result["detail"][0]["field_path"] == "device"


async def test_policy_change_without_epoch(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "policy.db")
    seen = []
    admit = CTBenchReadPolicy.admit

    def current(self, **kwargs):
        return admit(CTBenchReadPolicy({}, 2) if len(seen) <= 6 else self, **kwargs)

    def respond(ctx):
        seen.append(ctx)
        return [read("ip addr")] if len(seen) <= 7 else [WAIT]

    monkeypatch.setattr(CTBenchReadPolicy, "admit", current)
    _, _, reads = await run_captures(store, monkeypatch, respond, CAPTURE)
    assert reads == [("EXAMPLE", "ip addr")]
    assert seen[7]["projection"]["feedback"][0]["outcome"] == "EXECUTED"


@pytest.mark.parametrize("mode", ["correct", "exhaust", "denied", "budget"])
async def test_wait_and_report_correction(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "report.db")
    turns = []
    limit = 14 if mode == "exhaust" else 7
    if mode == "denied":
        authorize = policy.authorize

        def deny_successor(tx, case, actor, op, target, **kwargs):
            if actor == "A3" and op == "receive":
                return False
            return authorize(tx, case, actor, op, target, **kwargs)

        monkeypatch.setattr(policy, "authorize", deny_successor)

    def respond(ctx):
        if ctx["capability"] == GDA:
            if not turns:
                turns.append(0)
                return [hypotheses(1)]
            if len(turns) == 1:
                turns.append(0)
                return [request("H1", "Verify"), WAIT]
            return [WAIT]
        turns.append(1)
        assert sum(turns) <= limit
        if mode == "correct" and sum(turns) == 7:
            return [inconclusive("Q1", "No capture"), WAIT]
        return [MISS, ("report", {"request_id": "Q1"}), WAIT]

    options = {"quotas": {BudgetResource.LLM_CALL: 9}} if mode == "budget" else {}
    await run_captures(store, monkeypatch, respond, CAPTURE, **options)
    assert sum(turns) == limit
    closed = [e for e in events(store) if e["kind"] == "closed"]
    assert [e["outcome"] for e in closed] == ["REPORTED" if mode == "correct" else "FAILED"]
    if mode != "exhaust":
        assert not any(e["kind"] == "request_reassigned" for e in events(store))
        assert not any(e["kind"] == "agent_created" and e["actor"] == "A3" for e in events(store))
    else:
        [move] = [e for e in events(store) if e["kind"] == "request_reassigned"]
        assert move["active_recovery"] and move["request_id"] == "Q1"
        assert [e["actor"] for e in events(store) if e["kind"] == "agent_failed"
                and e["reason_code"] == "EXECUTION_LOOP_STALLED"] == [move["previous_actor"], move["actor"]]


async def test_finish_can_recover_after_saving_result(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "finish.db")
    seen = []

    def respond(ctx):
        seen.append(ctx)
        if len(seen) <= 6:
            return [BAD_FINISH]
        if len(seen) == 7:
            return [ABSTAIN]
        assert len(seen) == 8
        return [finish(ctx["projection"]["feedback"])]

    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert [e["outcome"] for e in events(store) if e.get("name") == "finish_diagnosis"] == [
        "REJECTED"] * 6 + ["ACCEPTED"]


async def test_same_query_changed_result_is_delivered(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "changed.db")
    seen = []
    original = executor.query_structure

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        return {**result, "nodes": [{"id": "A" if len(seen) < 7 else "B"}]}

    def respond(ctx):
        seen.append(ctx)
        assert len(seen) <= 8
        return [MISS, query()]

    monkeypatch.setattr(executor, "query_structure", changed)
    await run_captures(store, monkeypatch, respond, CAPTURE)
    assert len(seen) == 8
    assert seen[-1]["projection"]["feedback"][1]["result"]["nodes"] == [{"id": "B"}]
    assert events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"


async def test_observation_permission_restored_before_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    seen = []
    original = policy.authorize_observation

    def permitted(task, row):
        return len(seen) not in range(2, 8) and original(task, row)

    def respond(ctx):
        seen.append(ctx)
        if len(seen) == 1:
            return [read("ip addr")]
        if len(seen) <= 8:
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1"}), MISS]
        return [WAIT]

    monkeypatch.setattr(policy, "authorize_observation", permitted)
    await run_captures(store, monkeypatch, respond, CAPTURE)
    for ctx in seen[2:8]:
        receipts = ctx["projection"]["feedback"]
        assert len(receipts) == 2
        assert receipts[0]["reason_code"] == receipts[1]["reason_code"]
        assert all("command" not in str(r.get("result")) for r in receipts)
    valid, unavailable = seen[8]["projection"]["feedback"]
    assert valid["result"]["text"].startswith("command")
    assert unavailable["reason_code"] == BLOCK


@pytest.mark.parametrize(("action", "raw", "code"), [
    (("list_commands", {}), None, "INVALID_ACTION"),
    (("read_observation", {"purpose": "Verify output.", "observation": "bad"}), None, "INVALID_ACTION"),
    (CATALOG, " " * 65536 + json.dumps(CATALOG[1]), "INVALID_ACTION"),
    (CATALOG, "{", "json_invalid"),
    (CATALOG, '{"device":"A","device":"A"}', "duplicate_json_key"),
    (("finish_diagnosis", {"references": ["R1"]}), None, "INVALID_ACTION"),
], ids=["missing", "bad-id", "length", "json", "duplicate", "finish-wait"])
async def test_stable_validation_failure_stops(tmp_path, monkeypatch, action, raw, code):
    store = SQLiteDomainStore(tmp_path / "validation.db")
    batch = [action, WAIT] if action[0] == "finish_diagnosis" else [action]
    steps = iter([batch] * 7)

    def wire(ctx, payload):
        if raw:
            payload["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = raw

    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE,
                                     wire_reply=wire)
    log = events(store)
    assert len(wires) == 7 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    assert [e["reason_code"] for e in log if e.get("name") == action[0]] == [code] * 7


def test_rejection_signature_survives_json_roundtrip():
    event = dict(outcome="REJECTED", reason_code="INVALID_ACTION",
                 detail=({"field": "device", "expected": ("A", "B")},),
                 result={"errors": [{"field": "device"}]})
    restored = json.loads(json.dumps(event, sort_keys=True))
    assert rejection_signature(event) == rejection_signature(restored)
    for change in ({"detail": [{"field": "command"}]}, {"result": {}}, {"reason_code": "OTHER"}):
        assert rejection_signature(event) != rejection_signature(restored | change)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("command", ["display clock", "ip addr", None])
async def test_same_identity_multiple_results(tmp_path, monkeypatch, command, reverse):
    store = SQLiteDomainStore(tmp_path / "siblings.db")
    denied = command == "display clock"
    invalid = ("read_cli", {"device": "EXAMPLE", "command": command})
    batch = [invalid, read(command)] if command else [CATALOG, CATALOG]
    if not denied:
        batch.append(MISS)
    if reverse:
        batch.reverse()
    steps = iter([batch] * 7)

    def wire(ctx, payload):
        if not command:
            calls = payload["choices"][0]["message"]["tool_calls"]
            calls[-1 if reverse else 0]["function"]["arguments"] = " " * 65536 + json.dumps(CATALOG[1])

    _, wires, reads = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE,
                                         wire_reply=wire)
    log = events(store)
    assert len(wires) == 7 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    actions = [e for e in log if e["kind"] == "action"]
    assert sum(e.get("reason_code") == "INVALID_ACTION" for e in actions) == 7
    assert sum(e.get("reason_code") == BLOCK for e in actions) == 2
    if denied:
        hints = wires[-1]["repetition_feedback"]["actions"]
        assert {h["reason_code"]: h["count"] for h in hints} == {
            "INVALID_ACTION": 6, "COMMAND_FAMILY_DENIED": 5,
        }
    else:
        assert sum(e["outcome"] == "EXECUTED" for e in actions) == 7
        assert reads == ([("EXAMPLE", "ip addr")] if command else [])


@pytest.mark.parametrize("new", [SEARCH, query()])
@pytest.mark.parametrize("first", [A, B])
async def test_first_locator_requires_remaining_read_budget(tmp_path, monkeypatch, new, first):
    store = SQLiteDomainStore(tmp_path / "joint.db")
    seen = []

    def respond(ctx):
        seen.append(ctx)
        n = len(seen)
        assert n <= 10
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            return [first]
        return [MISS, A] + ([new] if n >= 9 else [])

    await run_captures(store, monkeypatch, respond, CAPTURE)
    log = events(store)
    assert log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    assert [ctx["stall_feedback"]["remaining_corrections"] for ctx in seen[-3:]] == [3, 2, 1]
    if first == A:
        # With both limits spent, the old tenth request had zero read corrections.
        assert len(seen) == 9
        miss, repeat, result = [e for e in log if e["kind"] == "action"][-3:]
    else:
        # Starting A one turn later leaves a real correction to consume the locator.
        assert len(seen) == 10
        miss, repeat, result = seen[-1]["projection"]["feedback"]
    assert (miss["reason_code"], repeat["reason_code"]) == (BLOCK, "REPEATED_READ_NO_NEW_MATERIAL")
    assert result["name"] == new[0] and result["outcome"] == "EXECUTED"
    matches = "match_locations" if first == A else "matches"
    assert result["result"][matches if new == SEARCH else "nodes"] is not None


@pytest.mark.parametrize("remaining", [0, 1])
async def test_each_cli_rejection_exhausts_independently(tmp_path, monkeypatch, remaining):
    store = SQLiteDomainStore(tmp_path / "independent.db")
    command = read("display clock")
    pair = [("read_cli", {"device": "EXAMPLE", "command": "display clock"}), command]
    steps = iter([pair, pair[::-1]] * 3 + [[pair[remaining]]])
    _, wires, _ = await run_captures(store, monkeypatch, lambda _: next(steps), CAPTURE)
    log = events(store)
    assert len(wires) == 7 and log[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
    last = next(e for e in reversed(log) if e["kind"] == "action")
    assert last["reason_code"] == ("INVALID_ACTION", BLOCK)[remaining]


async def test_corrected_cli_resets_only_its_failure_streak(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "corrected.db")
    missing = ("read_cli", {"device": "EXAMPLE", "command": "ip addr"})
    steps = iter([[missing]] * 6 + [[read("ip addr")]] + [[missing]] * 7)
    seen = []

    def respond(ctx):
        seen.append(ctx)
        return next(steps)

    _, _, reads = await run_captures(store, monkeypatch, respond, CAPTURE)
    assert reads == [("EXAMPLE", "ip addr")]
    assert seen[7]["projection"]["feedback"][0]["outcome"] == "EXECUTED"
    assert len(seen) == 14 and events(store)[-1]["reason_code"] == "EXECUTION_LOOP_STALLED"
