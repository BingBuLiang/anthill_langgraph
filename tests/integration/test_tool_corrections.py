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
                *(("update_hypothesis", {"hypotheses": [edit]}) for edit in (
                    {"mechanism": ""}, {"mechanism": None}, {"mechanism": "fault", "fault_targets": ["A", True]},
                )),
                ("revise_hypothesis", {"ref": "hyp:x@1", "mechanism": "fault"}),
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
    assert all(r["outcome"] == "REJECTED" for r in rows[:3])
    assert [{d["field_path"] for d in r["detail"]} for r in rows[:3]] == [
        {"summary", "locations", "hypothesis", "explains"}, {"summary", "unresolved", "sources"}, {"reason"}
    ]
    for row, path, hint in zip(rows[3:6], (
        "hypotheses[0].mechanism", "hypotheses[0].mechanism", "hypotheses[0].fault_targets[1]"
    ), ("at least 1", "Omit", "string"), strict=True):
        assert row["status"] == "FAILED"
        issue = next(e for e in row["errors"] if e["path"] == path)
        assert hint in issue["message"]
    assert rows[6]["outcome"] == "REJECTED" and "TOOL_NOT_EXPOSED" in str(rows[6])
    assert rows[7]["status"] == "FAILED"
    assert rows[7]["errors"][0]["path"] == "limit" and "1～200" in rows[7]["errors"][0]["message"]
    for row, path, hint in zip(rows[8:10], ("ref", "kind"), ("E1", "ABSTAIN"), strict=True):
        assert row["outcome"] == "REJECTED"
        [issue] = row["detail"]
        assert issue["field_path"] == path and hint in issue["message"]
    assert "TOOL_NOT_EXPOSED" in str(rows[-2])
    assert rows[-1]["reason_code"] == "POLICY_DENIED"
    assert not any(s in str(rows) for s in ("none_required", "<field>", "Traceback"))


async def test_deprecated_claim_aliases_rejected_and_batch_atomic(tmp_path, monkeypatch):
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation

    store = SQLiteDomainStore(tmp_path / "alias.db")
    wires = []
    turns = []
    relation = {"source": "E1", "target": "H1@1", "relation": "SUPPORTS", "reason": "Closed state"}

    def respond(ctx):
        if ctx["capability"] == GDA:
            if len(wires) == 1:
                append_observation(store)
                return [hypotheses(1)]
            return [request("H1", "Verify"), WAIT] if len(wires) == 2 else [WAIT]
        turns.append(ctx["instance_handle"])
        if len(turns) == 1:
            return [RECORD_SAMPLE]
        if len(turns) == 2:
            return [("update_claim", {"claims": [{"name": "port", "statement": "Closed", "sources": ["E1"]}]}),
                    ("update_claim", {"relations": [{**relation, "source": "local:port"}]}),
                    ("record_claims", {"claims": []})]
        if len(turns) == 3:
            return [("update_claim", {"claims": [{"statement": "Closed", "sources": ["E1"]}],
                                      "relations": [relation, {**relation, "source": "E999"}]})]
        if len(turns) == 4:
            return [("update_claim", {"claims": [{"statement": "Closed", "sources": ["E1"]}],
                                      "relations": [relation]})]
        return [inconclusive("Q1", "Incomplete"), WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(set(turns)) == 1 and len(turns) == 5
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_claim"]
        assert [a["feedback"]["status"] for a in actions] == ["FAILED", "FAILED", "FAILED", "RECORDED"]
        assert actions[0]["feedback"]["errors"][0]["path"] == "claims[0].name"
        assert actions[1]["feedback"]["errors"][0]["path"] == "relations[0].source"
        assert actions[2]["feedback"]["errors"][0]["path"] == "relations[1].source"
        assert actions[3]["feedback"]["claims"] == ["C1@1"]
        assert actions[3]["feedback"]["relations_added"] == 2
        old = next(e for e in events if e.get("name") == "record_claims")
        assert old["outcome"] == "REJECTED" and "TOOL_NOT_EXPOSED" in str(old)
        commits = [e for e in events if e["kind"] == "cognition_committed"
                   and e["payload"]["producer"]["role"] == HVA]
        assert len(commits) == 1
        assert len(commits[0]["payload"]["claims"]) == 1
        assert any(r["relation"] == "SUPPORTS" for r in commits[0]["payload"]["relations"])


async def test_disabled_raw_menu_and_invalid_arguments_for_every_tool(tmp_path, monkeypatch):
    from test_p30_nested_resource_budget import ReadEnvironment

    from anthill.agents.registry import AgentRoleRegistry
    from anthill.host import loop
    from anthill.host.executor import runtime_hooks
    from anthill.host.tools import ACTIONS, action_tools
    from anthill.tools.registry import is_feedback_entry
    from pydantic import ValidationError

    tools = runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, epochs=None,
    )["tools"]
    names = set(tools) | {t["function"]["name"] for t in action_tools()}
    assert names == {
        "cancel_request", "correct_topology", "finish_diagnosis", "handoff", "inform",
        "inspect_evidence", "list_commands", "load_skill", "query_topology", "read_cli",
        "read_observation", "recall_context", "record_evidence", "record_topology", "report",
        "request", "retract_relation", "save_diagnosis", "search_evidence", "search_observations",
        "update_claim", "update_hypothesis", "update_ledger", "wait",
    }
    assert not {"record_claims", "revise_hypothesis"} & names
    store = SQLiteDomainStore(tmp_path / "invalid.db")
    dispatch = loop.dispatch
    checked = set()

    def check_invalid(tx, case_id, turn, ordinal, **kwargs):
        actor, reply, _ = tx.turn(case_id, turn)
        call = reply["tool_calls"][ordinal]
        name = call["function"]["name"]
        if name not in names or json.loads(call["function"]["arguments"]) != {"private_key": 1}:
            return dispatch(tx, case_id, turn, ordinal, **kwargs)
        if name in ACTIONS:
            event = dispatch(tx, case_id, turn, ordinal, **kwargs)
            assert event["outcome"] == "REJECTED" and event["reason_code"] == "INVALID_ACTION", (name, event)
        else:
            try:
                value = tools[name][1](tx, case_id, actor, {"private_key": 1})
            except ValidationError:
                assert not is_feedback_entry(tools[name]) or name == "update_ledger"
            else:
                if isinstance(value, tuple):
                    value = value[0]
                assert is_feedback_entry(tools[name]) and value["status"] == "FAILED", (name, value)
        checked.add(name)
        return dispatch(tx, case_id, turn, ordinal, **kwargs)

    sent = False

    def respond(ctx):
        nonlocal sent
        if not sent:
            sent = True
            return [(name, {"private_key": 1}) for name in sorted(names)]
        return [WAIT]

    with monkeypatch.context() as scripted:
        scripted.setattr(loop, "dispatch", check_invalid)
        await diagnose(store, scripted, respond)
    assert checked == names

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
