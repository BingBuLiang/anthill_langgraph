"""No forced tool menus; scarce and provably unsent invocations conserve authorization."""

import json
from collections import Counter

import pytest
from test_p30_nested_resource_budget import ReadEnvironment
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_runtime_p2a import ABSTAIN, PROPOSE, finish

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

REQUEST = ("request", {"receiver": HVA, "content": "Check available records."})


async def test_gda_preserves_tools_after_repeated_invalid_batches(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "invalid.db")
    menus = []

    def respond(ctx):
        items = ctx["workbench"]["feedback"]
        assert {"read_network_state", "record_hypotheses", "save_diagnosis", "request"} <= menus[-1]
        if 1 < len(menus) <= 7:
            assert [item["ordinal"] for item in items] == [0, 1]
            assert all(item["outcome"] == "REJECTED" for item in items)
        if len(menus) < 7:
            return [("record_hypotheses", {}), ("request", {})]
        if len(menus) == 7:
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(
        store, monkeypatch, respond, menus=menus, environment=ReadEnvironment()
    )
    assert len(menus) == 8 and result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert len(tx.instances(CASE)) == 1 and not tx.relations(CASE)
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


async def test_repeated_hypothesis_revisions_leave_investigation_open(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "revisions.db")
    menus = []

    def respond(ctx):
        n = len(menus)
        items = ctx["workbench"]["feedback"]
        assert {"read_network_state", "record_hypotheses", "revise_hypothesis"} <= menus[-1]
        if n == 1:
            return [PROPOSE]
        if n <= 5:
            [ref] = items[0]["result"]["hypotheses"]
            assert ref.endswith("@1")
            if n < 5:
                return [("revise_hypothesis", {"ref": ref, "rationale": f"Retest number {n}."})]
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(
        store, monkeypatch, respond, menus=menus, environment=ReadEnvironment()
    )
    assert len(menus) == 6 and result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert (
            len([e for e in tx.diagnosis_events(CASE) if e["kind"] == "cognition_committed"]) == 4
        )


@pytest.mark.parametrize("child_calls", [0, 2])
async def test_shared_case_budget_does_not_reserve_parent_terminal_call(tmp_path, monkeypatch, child_calls):
    store = SQLiteDomainStore(tmp_path / "balance.db")
    counts = Counter()

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        if role == HVA:
            return [("inspect_evidence", {"ref": "ev:unknown"})]
        assert counts[GDA] == 1
        return [ABSTAIN, REQUEST, WAIT]

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        quotas={BudgetResource.LLM_CALL: 1 + child_calls},
    )
    assert result.status == CaseStatus.STOPPED
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    assert len(wires) == 1 + child_calls
    assert counts[GDA] == 1 and counts[HVA] == child_calls
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == 1 + child_calls
        assert not ledger.reservations and not tx.relations(CASE)
        assert not any(e.get("name") == "report" for e in tx.diagnosis_events(CASE))


async def test_sdk_hva_input_rejection_is_not_charged(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "preflight.db")
    rejected = []

    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") == HVA:
            rejected.append(ctx["instance_handle"])
            return 8192
        return 100

    def respond(ctx):
        assert ctx["capability"] == GDA
        items = ctx["workbench"]["feedback"]
        if not items:
            return [REQUEST, WAIT]
        if ctx["events"]:
            assert ctx["events"][0]["system"]["reason_code"] == "LLM_INPUT_LIMIT"
            return [ABSTAIN]
        return [finish(items)]

    result, wires = await diagnose(
        store,
        monkeypatch,
        respond,
        provider_options={"provider_input_token_count": count},
    )
    assert len(rejected) == 1 and result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.LLM_CALL] == len(wires) == 3
        assert ledger.used[BudgetResource.LLM_TOKEN] == len(wires) * 25
        assert not ledger.reservations
        [unsent] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "not_dispatched"]
        assert unsent["turn"] in ledger.released
        assert not tx.confirmed(CASE, rejected[0])
