"""Two nested calls in one Case revision get distinct persisted actor histories."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"


async def test_two_delegations_in_one_case_revision_keep_independent_history(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "identity.db")
    counts = Counter()
    children = {}

    def respond(ctx):
        actor = ctx["instance_handle"]
        capability = ctx["capability"]
        counts[actor] += 1
        if capability == GDA:
            return ([("request", {"receiver": HVA, "content": "Review both objects."}), WAIT]
                    if counts[actor] == 1 else [WAIT])
        if capability == HVA:
            if counts[actor] == 1:
                return [("request", {"receiver": SCOPING, "content": "Inspect the record."}),
                        ("request", {"receiver": SCOPING, "content": "Inspect the record."}), WAIT]
            reports = [
                e for e in ctx["events"] if e.get("message", {}).get("primitive") == "REPORT"
            ]
            feedback = ctx["workbench"]["feedback"]
            # Receipts may be on separate turns. The journal, not guessed arrival order,
            # determines when both actual subtasks have completed.
            with store.transaction(write=False) as tx:
                outstanding = any(caller == actor for caller, _ in tx.relations(CASE).values())
            assert all(r.get("actor") == actor for r in feedback)
            if outstanding or not reports:
                return [WAIT]
            return [("report", {"content": "The two investigations arrived."})]
        if counts[actor] == 1:
            assert not ctx["workbench"]["feedback"]
            with store.transaction(write=False) as tx:
                children[actor] = (ctx["inbound"], tx.get(CASE).revision)
            return [("query_topology", {"mode": "LIST_DEVICES"})]
        [feedback] = ctx["workbench"]["feedback"]
        assert feedback["actor"] == actor
        return [("report", {"content": "No new structural finding."})]

    await diagnose(store, monkeypatch, respond)
    assert len(children) == 2
    assert len({ref for ref, _ in children.values()}) == 2
    assert len({revision for _, revision in children.values()}) == 1
    with store.transaction(write=False) as tx:
        for actor, (request, _) in children.items():
            assert tx.message(CASE, request)["receiver"] == actor
            history = tx.history(CASE, actor)
            assert len(history) == 2
            assert all(reply["tool_calls"][0]["id"] == "call-0" for reply, _ in history)
            assert {item["actor"] for _, records in history for item in records} == {actor}
        assert not tx.relations(CASE)
