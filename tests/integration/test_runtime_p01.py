"""A single production Case/SDK path for scope, evidence and versioned handoff regressions."""

from collections import Counter
from dataclasses import replace
from time import time

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
)
from test_runtime_p1b import advance_scope
from test_runtime_p2a import ABSTAIN, PROPOSE, finish

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.host.report_authority import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.epistemic_state import EpistemicState

SCOPING = "diagnosis.scoping"
HANDOFF = ("handoff", {"receiver": GDA, "content": "Continue the investigation."})


@pytest.mark.parametrize("seconds", [1, 17])
async def test_handoff_uses_current_instance_deadline_without_a_forced_extra_turn(
    tmp_path,
    monkeypatch,
    seconds,
):
    store = SQLiteDomainStore(tmp_path / "bounded.db")
    base = AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry(
        replace(base.get(role), max_seconds=seconds) if role == SCOPING else base.get(role)
        for role in base.ids()
    )

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            with store.transaction(write=False) as tx:
                row = tx.instances(CASE)[ctx["instance_handle"]]
                assert 0 < row["deadline"] - time() <= seconds
            return [HANDOFF, WAIT]
        items = ctx["workbench"]["feedback"]
        return [finish(items)] if items else [ABSTAIN]

    result, wires = await diagnose(store, monkeypatch, respond, root=SCOPING, roles=roles)
    assert [w["capability"] for w in wires] == [SCOPING, GDA, GDA]
    assert result.status == CaseStatus.ABSTAINED


@pytest.mark.parametrize("finish_reason", ["stop", "length", "content_filter", "function_call"])
async def test_incomplete_tool_response_is_never_executed(tmp_path, monkeypatch, finish_reason):
    store = SQLiteDomainStore(tmp_path / "incomplete.db")

    def wire_reply(ctx, payload):
        [choice] = payload["choices"]
        choice["finish_reason"] = finish_reason
        if finish_reason == "stop":
            choice["message"] = {"role": "assistant", "content": "I have handed over."}

    result, wires = await diagnose(
        store,
        monkeypatch,
        lambda ctx: [HANDOFF],
        root=SCOPING,
        wire_reply=wire_reply,
    )
    assert result.status == CaseStatus.STOPPED
    expected_calls = 2 if finish_reason == "stop" else 1
    assert len(wires) == expected_calls
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0 and len(tx.instances(CASE)) == 1
        assert not [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.LLM_CALL] == expected_calls


async def test_scoping_confirms_tool_echo_before_duplicate_tool_id_rejection(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "duplicates.db")

    def respond(ctx):
        if not ctx["workbench"]["feedback"]:
            append_observation(store)
            return [INSPECT]
        assert ctx["workbench"]["feedback"][0]["result"]["material_ref"].startswith(FACT + "@")
        return [HANDOFF, WAIT]

    def duplicate(ctx, payload):
        calls = payload["choices"][0]["message"]["tool_calls"]
        if len(calls) == 2:
            calls[1]["id"] = calls[0]["id"]

    result, wires = await diagnose(store, monkeypatch, respond, root=SCOPING, wire_reply=duplicate)
    assert result.status == CaseStatus.STOPPED and len(wires) == 2
    with store.transaction(write=False) as tx:
        assert not tx.handoff_count(CASE)
        [item] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert item["name"] == "inspect_evidence"
        assert item["result"]["material_ref"] in material_delivered(tx, CASE, item["actor"])


@pytest.mark.parametrize("verdict", ["SUPPORTED", "REFUTED"])
async def test_t6_native_gda_revises_from_material_counterfactual(tmp_path, monkeypatch, verdict):
    store = SQLiteDomainStore(tmp_path / "revision.db")
    counts = Counter()
    target = None

    def respond(ctx):
        nonlocal target
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        items = ctx["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [PROPOSE, INSPECT]
            if n == 2:
                [target] = items[0]["result"]["hypotheses"]
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Check the operating premise.",
                            "references": [target],
                        },
                    ),
                    WAIT,
                ]
            if n == 3:
                [item] = ctx["workbench"]["evaluations"]
                assert item["verdict"] == verdict and item["coverage"] == "PARTIAL"
                assert item["ref"] in ctx["events"][0]["message"]["references"]
                return [
                    (
                        "revise_hypothesis",
                        {
                            "ref": target,
                            "rationale": f"Independent local status: {item['verdict']}.",
                            "status": item["verdict"],
                            "basis_refs": [FACT],
                        },
                    )
                ]
            if n == 4:
                assert items[0]["outcome"] == "EXECUTED", items
                return [ABSTAIN]
            return [finish(items)]
        if n == 1:
            return [INSPECT]
        if n == 2:
            return [
                (
                    "evaluate_independently",
                    {
                        "target_ref": target,
                        "coverage": "PARTIAL",
                        "verdict": verdict,
                        "content": "The evaluation concerns only the observed operating premise.",
                        "references": [FACT],
                    },
                )
            ]
        assert items[0]["outcome"] == "EXECUTED", items
        return [
            (
                "report",
                {
                    "content": "Only the premise was checked.",
                    "request_id": ctx["inbound"][0],
                    "references": [items[0]["result"]["evaluation_ref"]],
                },
            ),
            WAIT,
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.ABSTAINED and counts == {GDA: 5, HVA: 3}
    with store.transaction(write=False) as tx:
        state = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE))
        subject = state.hypothesis(target.partition("@")[0])
        assert subject.snapshot_version == 2 and subject.evidence_assessment == verdict
        assert verdict in subject.rationale


async def test_scope_revision_uses_dispatched_scope_and_rejects_concurrent_change(
    tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "scope.db")

    def respond(ctx):
        items = ctx["workbench"]["feedback"]
        if not items:
            advance_scope(store)
            return [
                (
                    "revise_scope",
                    {
                        "proposed_targets": [{"device": "EXAMPLE", "vrf": "new-scope"}],
                        "rationale": "Review an additional routing instance.",
                    },
                )
            ]
        if items[0]["name"] == "revise_scope":
            assert items[0]["reason_code"] == "DIAGNOSIS_READ_SCOPE_CHANGED", items
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        scope = tx.scope(CASE)
        assert scope.revision == 1 and all(target.vrf != "new-scope" for target in scope.targets)


async def test_dispatched_mechanism_revision_must_still_be_current(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "stale.db")
    target = None

    def respond(ctx):
        nonlocal target
        items = ctx["workbench"]["feedback"]
        if not items:
            return [PROPOSE]
        if items[0]["name"] == "propose_hypotheses":
            [target] = items[0]["result"]["hypotheses"]
            return [
                ("revise_hypothesis", {"ref": target, "mechanism": "A different condition."}),
                ("revise_hypothesis", {"ref": target, "rationale": "Attempt old-version edit."}),
            ]
        if items[0]["name"] == "revise_hypothesis":
            assert items[0]["outcome"] == "EXECUTED"
            assert items[1]["reason_code"] == "HYPOTHESIS_STALE", items
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert len(tx.instances(CASE)) == 1 and not tx.relations(CASE)
        state = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE))
        revised = state.hypothesis(target.partition("@")[0])
        assert revised.snapshot_version == 2 and revised.mechanism == "A different condition."
        assert not any(e["kind"] == "independent_evaluation" for e in tx.diagnosis_events(CASE))
