"""The production recall menu binds interactions and page cursors to their true actor."""

from collections import Counter

import pytest
from test_runtime_evaluation import (
    CASE, GDA, HVA, INSPECT, WAIT, append_observation, diagnose, feedback_from_wire,
)
from test_runtime_p2a import PROPOSE

from anthill.agents.inspection import RecallEvidenceAction
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.epochs import current_epochs
from anthill.host.history import material_delivered
from anthill.host.recall import actor_recall
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_recall_is_actor_only_and_does_not_replay_private_native_input(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "recall.db")
    counts = Counter()
    refs = []

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        step = counts[cap]
        if cap == HVA:
            if step == 1:
                return [("recall", {"target": {"kind": "interaction", "ref": refs[0]}})]
            [denied] = ctx["workbench"]["feedback"]
            assert denied["outcome"] == "REJECTED" and "result" not in denied
            return [("report", {"request_id": ctx["inbound"][0], "content": "No shared prior interaction."}), WAIT]
        assert cap == GDA
        if step == 1:
            return [("query_topology", {"mode": "LIST_DEVICES"})]
        if step == 2:
            [action] = ctx["workbench"]["feedback"]
            refs.append(action["turn"])
            return [("recall", {"target": {"kind": "interaction", "ref": refs[0]}})]
        if step == 3:
            [action] = ctx["workbench"]["feedback"]
            result = action["result"]
            assert result["new_knowledge"] is False
            assert result["interactions"] == [
                {"turn": refs[0], "name": "query_topology", "ordinal": 0, "outcome": "EXECUTED"},
            ]
            return [("recall", {"target": {"kind": "interaction", "ref": refs[0]},
                                "cursor": "a" * 32})]
        if step == 4:
            [denied] = ctx["workbench"]["feedback"]
            assert denied["outcome"] == "REJECTED"
            return [("request", {"receiver": HVA, "content": "Look only at your own work."}), WAIT]
        return [WAIT]

    _, wires = await diagnose(store, monkeypatch, respond)
    assert counts[HVA] == 2
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        attempts = [e for e in events if e.get("name") == "recall" and e["kind"] == "action"]
        assert [r["outcome"] for r in attempts] == ["EXECUTED", "REJECTED", "REJECTED"]
        assert len({w["instance_handle"] for w in wires}) == 2
        assert not tx.observations(CASE)


async def test_recall_keeps_exact_old_hypothesis_without_upgrading_its_text(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "history.db")
    steps = []
    exact = []
    original = "A local record might explain the symptom."
    revised = "A different local condition might explain the symptom."

    def respond(ctx):
        steps.append(ctx)
        stage = len(steps)
        feedback = ctx["workbench"]["feedback"]
        if stage == 1:
            return [("propose_hypotheses", {"hypotheses": [{
                "mechanism": original, "rationale": "The candidate remains unverified.",
                "fault_targets": ["EXAMPLE"],
            }]})]
        if stage == 2:
            [first] = feedback[0]["result"]["hypotheses"]
            exact.append(first)
            return [("revise_hypothesis", {"ref": first, "mechanism": revised})]
        if stage == 3:
            [second] = feedback[0]["result"]["hypotheses"]
            assert second != exact[0] and second.rsplit("@", 1)[0] == exact[0].rsplit("@", 1)[0]
            return [("recall", {"target": {"kind": "cognition", "ref": exact[0]}})]
        if stage == 4:
            [node] = feedback[0]["result"]["cognition_graph"]["nodes"]
            assert node["version_ref"] == exact[0] and node["mechanism"] == original
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert len(steps) >= 4


@pytest.mark.parametrize("workbench", [False, True])
@pytest.mark.parametrize("primitive", ["inform", "request"])
async def test_scoping_reads_only_delivered_versions_after_handoff(
    tmp_path, monkeypatch, workbench, primitive,
):
    scoping = "diagnosis.scoping"
    store = SQLiteDomainStore(tmp_path / "awareness.sqlite3")
    turns, refs, menus, wires = Counter(), {}, [], []
    statement = "The local state is open."
    mechanism = "An open state allows the operation."

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        feedback = feedback_from_wire(ctx, wires[-1])
        if role == scoping:
            assert {"recall", "inform"} <= menus[-1]
            assert not {"propose_hypotheses", "revise_hypothesis", "submit_claims",
                        "evaluate_independently", "propose_result"} & menus[-1]
            if n == 1:
                append_observation(store)
                return [INSPECT]
            if n == 2:
                refs["fact"] = feedback[0]["result"]["material_ref"]
                return [("handoff", {"receiver": GDA, "content": "Check the local state."})]
            assert ctx["owner"] == GDA
            if n == 3:
                [event] = ctx["events"]
                assert event["message"]["primitive"] == primitive.upper()
                assert event["message"]["references"] == [refs["current"], refs["claim"]]
                with store.transaction(write=False) as tx:
                    assert refs["current"] not in material_delivered(tx, CASE, scoping)
                    selected = RecallEvidenceAction.model_validate({
                        "target": {"kind": "cognition", "ref": refs["current"]},
                    })
                    with pytest.raises(PermissionDenied, match="RECALL_UNAVAILABLE"):
                        actor_recall(tx, CASE, scoping, selected, epochs=current_epochs(tx, CASE))
                return [("recall", {"target": {"kind": "cognition", "ref": ref}})
                        for ref in (refs["current"], refs["claim"], refs["old"])]
            assert n == 4
            first, second, denied = feedback
            [hyp] = first["result"]["cognition_graph"]["nodes"]
            [claim] = second["result"]["cognition_graph"]["nodes"]
            assert hyp["version_ref"] == refs["current"] and hyp["mechanism"] == mechanism
            assert claim["version_ref"] == refs["claim"] and claim["statement"] == statement
            assert denied["outcome"] == "REJECTED" and "result" not in denied
            notice = ("inform", {"receiver": GDA, "content": "The observed state was closed.",
                                 "references": [refs["fact"], refs["current"], refs["claim"]]})
            return [PROPOSE, ("evaluate_independently", {}), notice, WAIT]

        assert role == GDA
        if n <= 3:
            with store.transaction(write=False) as tx:
                assert tx.instances(CASE)[scoping]["status"] == "SUSPENDED"
            assert turns[scoping] == 2
        if n == 1:
            return [PROPOSE, ("submit_claims", {"claims": [
                {"ref": "local:state", "statement": statement},
            ]})]
        if n == 2:
            [refs["old"]] = feedback[0]["result"]["hypotheses"]
            [refs["claim"]] = feedback[1]["result"]["claims"]
            return [("revise_hypothesis", {"ref": refs["old"], "mechanism": mechanism})]
        if n == 3:
            [refs["current"]] = feedback[0]["result"]["hypotheses"]
            assert refs["current"] != refs["old"]
            return [(primitive, {"receiver": scoping, "content": "Compare these premises.",
                                 "references": [refs["current"], refs["claim"]]}), WAIT]
        if n == 4:
            [event] = ctx["events"]
            assert event["message"]["primitive"] == "INFORM"
            assert event["message"]["references"] == [refs["fact"], refs["current"], refs["claim"]]
            assert len(ctx["outbound"]) == int(primitive == "request")
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=scoping, menus=menus, submitted=wires,
                   workbench_enabled=workbench)
    assert turns[scoping] == 4 and turns[GDA] >= 4
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        delivered = material_delivered(tx, CASE, scoping)
        assert {refs["current"], refs["claim"]} <= delivered and refs["old"] not in delivered
        _, final = tx.history(CASE, scoping)[-1]
        assert [item["outcome"] for item in final] == ["REJECTED", "REJECTED", "ACCEPTED", "ACCEPTED"]
