"""The production recall menu binds interactions and page cursors to their true actor."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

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
