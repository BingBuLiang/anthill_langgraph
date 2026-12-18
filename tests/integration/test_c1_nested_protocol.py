"""Nested free-text delegations return only to the authorized original caller."""

from collections import Counter

import pytest
from test_runtime_evaluation import CANDIDATE, inconclusive, CASE, GDA, HVA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LEAF = "diagnosis.scoping"
NOTE = "A plain-language lead; it makes no claim of observed evidence."


@pytest.mark.parametrize("truncated", (False, True))
async def test_nested_actual_requests_return_to_their_caller_not_the_root(
    tmp_path, monkeypatch, truncated,
):
    store = SQLiteDomainStore(tmp_path / "nested.db")
    counts = Counter()

    def wire_reply(ctx, payload):
        if truncated and ctx["capability"] == LEAF:
            payload["choices"][0]["finish_reason"] = "length"

    agents = {}

    def respond(ctx):
        cap = ctx["capability"]
        assert ctx["instance_handle"] == agents.setdefault(cap, ctx["instance_handle"]) != cap
        counts[cap] += 1
        if cap == GDA:
            assert NOTE not in str(ctx)
            if counts[cap] == 1:
                return [CANDIDATE]
            if counts[cap] == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "instruction": "Read preliminary note."}), WAIT]
            return [WAIT]
        [request] = ctx["inbound"]
        if cap == HVA:
            if counts[cap] == 1:
                return [("request", {"receiver": LEAF, "instruction": "Check a local source."}), WAIT]
            [found] = ctx["events"]
            if truncated:
                assert found["system"]["outcome"] == "FAILED"
                assert found["system"]["reason_code"] == "INVALID_MODEL_OUTPUT"
                assert NOTE not in str(ctx)
            else:
                assert found["message"]["sender"] == agents[LEAF]
                assert found["message"]["receiver"] == agents[HVA]
                assert found["message"]["reason"] == NOTE
            return [inconclusive(request, "No independent factual conclusion."), WAIT]
        assert cap == LEAF
        if counts[cap] == 1:
            assert ctx["events"][0]["message"]["sender"] == agents[HVA]
        else:
            assert truncated and counts[cap] == 2
            assert ctx["events"][0]["system"]["reason_code"] == "OUTPUT_TRUNCATED"
        return [("report", {"request_id": request, "reason": NOTE}), WAIT]

    _, wires = await diagnose(store, monkeypatch, respond, wire_reply=wire_reply)
    with store.transaction(write=False) as tx:
        assert {row["capability"]: key for key, row in tx.instances(CASE).items()} == agents
        assert not tx.relations(CASE)
        closes = {e["actor"]: e["outcome"] for e in tx.diagnosis_events(CASE)
                  if e["kind"] == "closed"}
        assert closes == {agents[HVA]: "REPORTED", agents[LEAF]: "FAILED" if truncated else "REPORTED"}
    assert len({ctx["instance_handle"] for ctx in wires}) == 3
