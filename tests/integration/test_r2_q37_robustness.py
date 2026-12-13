"""A received reference is not the recipient's own raw delivery receipt."""

from collections import Counter

import pytest

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS

from test_ca_a_return_only_projection import OBS, RAW, CapturesEnvironment, store_capture
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose


@pytest.mark.parametrize("can_restore", [True, False], ids=["two-private-deliveries", "real-raw-budget"])
async def test_recipient_cannot_inherit_sender_raw_coverage_or_bypass_budget(
    can_restore, tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    turns = Counter()
    refs = {}
    restore = ("restore_evidence", {"observation_ids": [OBS]})

    def report(context, include):
        return "report", {"request_id": context["inbound"][0], "content": "An account of the authorized investigation.",
                          "references": [refs["span"]] if include else []}

    def respond(context):
        role = context["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = context["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                store_capture(store)
                return [restore]
            if n == 2:
                [feedback] = feedback
                refs["span"] = feedback["result"]["material_ref"]
                return [("request", {"receiver": HVA, "references": [refs["span"]],
                                     "content": "Inspect this capture if allowed."}), WAIT]
            if n == 3:
                [event] = context["events"]
                assert event["message"]["primitive"] == "REPORT"
                assert event["message"]["references"] == ([refs["span"]] if can_restore else [])
            return [WAIT]
        assert role == HVA
        if n == 1:
            refs["recipient"] = context["instance_handle"]
            [event] = context["events"]
            assert event["message"]["references"] == [refs["span"]]
            assert RAW.decode().strip() not in str(context["workbench"])
            return [report(context, True), restore]
        if n == 2:
            first, restored = [event for event in feedback if event["name"] != "wait"]
            assert first["reason_code"] == "REFERENCE_DENIED"
            if can_restore:
                assert restored["outcome"] == "EXECUTED"
                assert restored["result"]["material_ref"] == refs["span"]
                return [report(context, True), WAIT]
            assert restored["reason_code"] == "BUDGET_EXHAUSTED"
            return [report(context, False), WAIT]
        raise AssertionError(context)

    raw_cap = len(RAW) * (2 if can_restore else 1)
    result, _ = await diagnose(
        store, monkeypatch, respond, environment=CapturesEnvironment(), allow_model_raw_output=True,
        host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                               allowed_operations=frozenset({READ_LLDP_NEIGHBORS})),
        quotas={BudgetResource.MODEL_RAW_BYTES: raw_cap, BudgetResource.LLM_CALL: 10},
    )
    assert result.status is CaseStatus.STOPPED
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == raw_cap
        received = [row for row in tx.diagnosis_events(CASE) if row["kind"] == "material_delivered"
                    and row["actor"] == refs["recipient"] and refs["span"] in row["refs"]]
        assert bool(received) is can_restore
