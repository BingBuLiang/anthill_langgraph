"""Corrections through serialized SDK requests, durable turns and real role menus."""

import json

import pytest
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive

from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("role", [SCOPING, HVA])
@pytest.mark.parametrize("wait_first", [False, True])
async def test_correct_report_before_suspending(tmp_path, monkeypatch, role, wait_first):
    store = SQLiteDomainStore(tmp_path / "report.db")
    wires = []
    replies = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if len(wires) == 1 and role == HVA:
                return [hypotheses(1)]
            if len(wires) == (2 if role == HVA else 1):
                ask = request("H1", "Verify") if role == HVA else (
                    "request", {"receiver": SCOPING, "instruction": "Check link"}
                )
                return [ask, WAIT]
            return [WAIT]
        assert ctx["capability"] == role and ctx["inbound"] == ["Q1"]
        replies.append(wires[-1])
        if len(replies) == 1:
            bad = ("report", {"request_id": "Q1"})
            return [("inform", {"receiver": GDA, "note": "Checking"})] + (
                [WAIT, bad] if wait_first else [bad, WAIT]
            )
        menu = {t["function"]["name"]: t["function"] for t in wires[-1]["tools"]}
        assert "report" in menu and "handoff" not in menu
        assert ("request" in menu) == (role == HVA)
        if role == HVA:
            assert "Only diagnosis.scoping" in str(menu["request"])
        assert len(replies) == 2
        results = [json.loads(m["content"]) for m in wires[-1]["messages"] if m["role"] == "tool"]
        error = next(r for r in results if r["name"] == "report")
        assert error["outcome"] == "REJECTED"
        assert error["reason_code"] == (
            "COVERAGE_REQUIRED" if role == HVA else "REPORT_CONTENT_REQUIRED"
        )
        if role == HVA:
            assert error["detail"][0]["missing_fields"] == ["coverage", "verdict", "reason"]
        else:
            assert "verdict" not in str(error)
        good = inconclusive("Q1", "No capture") if role == HVA else (
            "report", {"request_id": "Q1", "reason": "No link data"}
        )
        return [good, WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(replies) == 2
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert [(e["request_id"], e["outcome"]) for e in log if e["kind"] == "closed"] == [
            ("Q1", "REPORTED")
        ]
        assert [e["outcome"] for e in log if e.get("name") == "inform"] == ["ACCEPTED"]


@pytest.mark.parametrize("exhausted", [True, False])
async def test_report_correction_respects_budget_and_same_batch_closure(
    tmp_path, monkeypatch, exhausted
):
    from anthill.host.budget import BudgetResource

    store = SQLiteDomainStore(tmp_path / "limit.db")
    calls = []

    def respond(ctx):
        calls.append(ctx["capability"])
        if len(calls) == 1:
            return [("request", {"receiver": SCOPING, "instruction": "Check"}), WAIT]
        if ctx["capability"] == SCOPING:
            bad = ("report", {"request_id": "Q1"})
            good = ("report", {"request_id": "Q1", "reason": "Unknown"})
            return [bad, WAIT] if exhausted else [bad, good, good, WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, quotas={BudgetResource.LLM_CALL: 2 if exhausted else 8})
    assert calls.count(SCOPING) == 1
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert [e["outcome"] for e in events if e["kind"] == "closed"] == [
            "CANCELLED" if exhausted else "REPORTED"
        ]
        if exhausted:
            assert any(e.get("reason_code") == "BUDGET_EXHAUSTED" for e in events)


async def test_public_validation_paths_and_mode_requirements(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "fields.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            return [
                *(("save_diagnosis", {"kind": k}) for k in ("CONCLUDE", "PARTIAL", "ABSTAIN")),
                *(("revise_hypothesis", {"ref": "hyp:x@1", **edit}) for edit in (
                    {"mechanism": ""}, {"mechanism": None}, {"fault_targets": ["A", True]},
                )),
                ("query_topology", {"purpose": "Check links.", "limit": True}),
                ("inspect_evidence", {"ref": "O1"}),
                ("save_diagnosis", {"kind": "BAD"}),
                ("unknown_tool", {}),
                ("handoff", {"receiver": SCOPING, "references": []}),
            ]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert "handoff" not in {t["function"]["name"] for t in wires[0]["tools"]}
    rows = [json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"]
    assert all(r["outcome"] == "REJECTED" for r in rows)
    assert [{d["field_path"] for d in r["detail"]} for r in rows[:3]] == [
        {"summary", "locations", "hypothesis", "explains"}, {"summary", "unresolved", "sources"}, {"reason"}
    ]
    for row, path, hint in zip(rows[3:9], (
        "mechanism", "mechanism", "fault_targets[1]", "limit", "ref", "kind"
    ), ("non-empty", "Omit", "string", "1 to 200", "E1", "ABSTAIN"), strict=True):
        [issue] = row["detail"]
        assert issue["field_path"] == path and hint in issue["message"]
    assert "TOOL_NOT_EXPOSED" in str(rows[-2])
    assert rows[-1]["reason_code"] == "POLICY_DENIED"
    assert not any(s in str(rows) for s in ("none_required", "<field>", "Traceback"))


async def test_local_claim_name_requires_explicit_selection(tmp_path, monkeypatch):
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation

    store = SQLiteDomainStore(tmp_path / "alias.db")
    wires = []
    target = []
    claims = [{"name": "port", "statement": "Closed", "sources": ["E1"]}]

    def respond(ctx):
        n = len(wires)
        if ctx["capability"] == GDA:
            if n == 1:
                append_observation(store)
                return [hypotheses(1)]
            return [request("H1", "Verify"), WAIT] if n == 2 else [WAIT]
        if n == 3:
            target.append(ctx["events"][0]["message"]["hypothesis"])
            return [RECORD_SAMPLE]
        [event] = ctx["projection"]["feedback"]
        if n == 5:
            assert event["result"]["committed"] is False
            assert "local:port" in str(event["result"])
            assert "relations[0].source" in str(event)
        if n in (4, 5):
            return [("record_claims", {"claims": claims, "relations": [{
                "source": "port" if n == 4 else "local:port", "target": target[0],
                "relation": "SUPPORTS", "reason": "Closed state",
            }]})]
        assert event["result"]["status"] == "RECORDED"
        return [inconclusive("Q1", "Incomplete"), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(wires) >= 6


async def test_disabled_raw_menu_and_invalid_arguments_for_every_tool(tmp_path, monkeypatch):
    from test_p30_nested_resource_budget import ReadEnvironment

    from anthill.agents.registry import AgentRoleRegistry
    from anthill.host.executor import runtime_hooks
    from anthill.host.exceptions import ModelCallFailed
    from anthill.host.tools import action_tools, native_action
    from pydantic import ValidationError

    tools = runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, epochs=None,
    )["tools"]
    names = set(tools) | {t["function"]["name"] for t in action_tools()}
    assert len(names) == 25 and "update_ledger" in names
    for name in names:
        call = {"function": {"name": name, "arguments": '{"private_key":1}'}}
        with pytest.raises((ModelCallFailed, ValidationError)):
            _, args = native_action(call, tools)
            tools[name][1](None, None, None, args)

    wires = []
    await diagnose(
        SQLiteDomainStore(tmp_path / "raw.db"), monkeypatch, lambda ctx: [WAIT],
        root=SCOPING, submitted=wires, environment=ReadEnvironment(), allow_model_raw_output=False,
    )
    assert "read_cli" in str(wires[0]["tools"])
    for name in ("record_evidence", "inspect_evidence", "read_observation", "search_observations"):
        assert name not in str(wires[0]["tools"])


async def test_two_verifiers_keep_corrections_and_deliveries_private(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "private.db")
    wires, attempts = [], {}

    def respond(ctx):
        if ctx["capability"] == GDA:
            if len(wires) == 1:
                return [hypotheses(2)]
            if len(wires) == 2:
                return [request("H1", "Review alpha"), request("H2", "Review beta"), WAIT]
            return [WAIT]
        [rid] = ctx["inbound"]
        actor = ctx["instance_handle"]
        attempts.setdefault(rid, []).append(actor)
        other = "Review beta" if rid == "Q1" else "Review alpha"
        assert other not in str(wires[-1]["messages"])
        if len(attempts[rid]) == 1:
            return [("report", {"request_id": rid, "coverage": "BAD"}), WAIT]
        error, wait = ctx["projection"]["feedback"]
        assert wait["name"] == "wait" and wait["outcome"] == "ACCEPTED"
        assert "FULL_MECHANISM" in str(error)
        assert error["detail"][-1]["missing_fields"] == ["verdict", "reason"]
        return [inconclusive(rid, "Incomplete"), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert set(attempts) == {"Q1", "Q2"}
    assert all(len(pair) == 2 and pair[0] == pair[1] for pair in attempts.values())
    assert attempts["Q1"][0] != attempts["Q2"][0]
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        for rid, actors in attempts.items():
            assert tx.message(CASE, rid)["receiver"] == actors[0]
        assert sorted((e["request_id"], e["outcome"]) for e in tx.diagnosis_events(CASE)
                      if e["kind"] == "closed") == [("Q1", "REPORTED"), ("Q2", "REPORTED")]


@pytest.mark.parametrize("role", [SCOPING, HVA])
@pytest.mark.parametrize("wait_first", [False, True])
@pytest.mark.parametrize("bad_id", ["Q1 ", "Q99"])
async def test_unavailable_report_id_after_committed_prefix(
    tmp_path, monkeypatch, role, wait_first, bad_id,
):
    from anthill.host import loop, runtime

    store = SQLiteDomainStore(tmp_path / "retry.db")
    wires, replies = [], []
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal == 2 and replies and len(tx.actions(case, turn)) == 2:
            raise RuntimeError("committed prefix")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="committed prefix"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **{**kwargs, "recover": True})

    def respond(ctx):
        if ctx["capability"] == GDA:
            if role == HVA and len(wires) == 1:
                return [hypotheses(1)]
            if len(wires) == (2 if role == HVA else 1):
                return [request("H1", "Check") if role == HVA else
                        ("request", {"receiver": role, "instruction": "Check"}), WAIT]
            return [WAIT]
        replies.append(ctx["instance_handle"])
        assert ctx["inbound"] == ["Q1"]
        if len(replies) == 1:
            bad = ("report", {"request_id": bad_id, "reason": "Unknown"})
            return [("inform", {"receiver": GDA, "note": "Progress"})] + (
                [WAIT, bad] if wait_first else [bad, WAIT]
            )
        [error] = [json.loads(m["content"]) for m in wires[-1]["messages"]
                   if m["role"] == "tool" and json.loads(m["content"])["name"] == "report"]
        assert error["outcome"] == "REJECTED"
        assert error["detail"][0]["open_requests"] == ["Q1"]
        assert "No request was closed" in str(error)
        with store.transaction(write=False) as tx:
            assert tx.instances(CASE)[replies[-1]]["status"] == "RUNNING"
            assert list(tx.relations(CASE)) == ["Q1"]
        return [inconclusive("Q1", "Uncertain") if role == HVA else
                ("report", {"request_id": "Q1", "reason": "Uncertain"}), WAIT]

    monkeypatch.setattr(runtime, "run_case", restart)
    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(replies) == 2 and replies[0] == replies[1]
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert [e["outcome"] for e in log if e["kind"] == "closed"] == ["REPORTED"]
        assert [e["outcome"] for e in log if e.get("name") == "inform"] == ["ACCEPTED"]
        assert [e["outcome"] for e in log if e.get("name") == "report"] == ["REJECTED", "ACCEPTED"]


async def test_unknown_and_foreign_ids_only_offer_replyable_requests(tmp_path, monkeypatch):
    wires, attempts = [], []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if len(wires) == 1:
                return [hypotheses(1)]
            if len(wires) == 2:
                return [request("H1", "Check"), *(("request", {"receiver": SCOPING, "instruction": s})
                                                 for s in ("Link", "Port")), WAIT]
            return [WAIT]
        attempts.append(ctx["capability"])
        if ctx["capability"] == HVA:
            if attempts.count(HVA) == 1:
                return [("report", {"request_id": "Q2"}), ("report", {"request_id": "Q99"}), WAIT]
            a, b, _ = ctx["projection"]["feedback"]
            assert a["detail"] == b["detail"] and a["reason_code"] == b["reason_code"]
            assert a["detail"][0]["open_requests"] == ["Q1"]
            return [inconclusive("Q1", "No findings"), WAIT]
        if attempts.count(SCOPING) == 1:
            return [("report", {"request_id": "Q99"}), WAIT]
        error, _ = ctx["projection"]["feedback"]
        assert error["detail"][0]["open_requests"] == ["Q2", "Q3"]
        return [("report", {"request_id": rid, "reason": "No link"}) for rid in ("Q3", "Q2")] + [WAIT]

    store = SQLiteDomainStore(tmp_path / "private.db")
    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert attempts.count(SCOPING) == attempts.count(HVA) == 2
    with store.transaction(write=False) as tx:
        assert [e["outcome"] for e in tx.diagnosis_events(CASE) if e["kind"] == "closed"] == ["REPORTED"] * 3


@pytest.mark.parametrize("limited", [False, True])
async def test_report_retry_respects_terminal_request_and_budget(tmp_path, monkeypatch, limited):
    from anthill.host.budget import BudgetResource

    calls = []

    def respond(ctx):
        calls.append(ctx["capability"])
        if len(calls) == 1:
            return [("request", {"receiver": SCOPING, "instruction": s}) for s in ("A", "B")] + [WAIT]
        if ctx["capability"] == SCOPING:
            assert ctx["inbound"] == ["Q1", "Q2"]
            good = ("report", {"request_id": "Q1", "reason": "Unknown"})
            return [("report", {"request_id": "Q1 "}), WAIT] if limited else [good, good, WAIT]
        return [WAIT]

    store = SQLiteDomainStore(tmp_path / "closed.db")
    await diagnose(store, monkeypatch, respond, quotas={BudgetResource.LLM_CALL: 2 if limited else 8})
    assert calls.count(SCOPING) == 1
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert sum(e.get("outcome") == "REPORTED" for e in log) == int(not limited)
        if limited:
            assert any(e.get("reason_code") == "BUDGET_EXHAUSTED" for e in log)
