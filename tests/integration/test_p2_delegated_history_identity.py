"""Separate requests in one Case share exactly one persistent role history."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"


async def test_two_delegations_in_one_case_revision_use_one_history(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "identity.db")
    counts = Counter()
    children = {}

    def respond(ctx):
        actor = ctx["instance_handle"]
        assert actor == ctx["capability"]
        counts[actor] += 1
        n = counts[actor]
        if actor == GDA:
            return ([("request", {"receiver": HVA, "content": "Review both objects."}), WAIT]
                    if n == 1 else [WAIT])
        if actor == HVA:
            if n == 1:
                return [
                    ("request", {"receiver": SCOPING, "content": "Inspect the record."}),
                    ("request", {"receiver": SCOPING, "content": "Inspect the second record."}),
                    WAIT,
                ]
            reports = [e for e in ctx["events"]
                       if e.get("message", {}).get("primitive") == "REPORT"]
            if ctx["outbound"] or not reports:
                return [WAIT]
            [parent] = ctx["inbound"]
            return [("report", {"request_id": parent, "content": "Both investigations arrived."}),
                    WAIT]
        if n == 1:
            assert not ctx["workbench"]["feedback"]
            assert len(ctx["inbound"]) == 2
            with store.transaction(write=False) as tx:
                children.update({ref: tx.get(CASE).revision for ref in ctx["inbound"]})
            return [("query_topology", {})]
        [feedback] = ctx["workbench"]["feedback"]
        assert "actor" not in feedback and feedback["name"] == "query_topology" and feedback["outcome"] == "EXECUTED"
        return [*(("report", {"request_id": ref, "content": "No new structural finding."})
                  for ref in ctx["inbound"]), WAIT]

    await diagnose(store, monkeypatch, respond)
    assert len(children) == 2 and len(set(children.values())) == 1
    with store.transaction(write=False) as tx:
        assert all(tx.message(CASE, request)["receiver"] == SCOPING for request in children)
        history = tx.history(CASE, SCOPING)
        assert len(history) == 2
        assert all(reply["tool_calls"][0]["id"] == "call-0" for reply, _ in history)
        assert {item["actor"] for _, records in history for item in records} == {SCOPING}
        closes = {event["request_id"] for event in tx.diagnosis_events(CASE)
                  if event["kind"] == "closed" and event["actor"] == SCOPING}
        assert closes == set(children)
        assert not tx.relations(CASE)
