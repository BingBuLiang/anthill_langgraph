"""P1B through the production SDK, Case admission, and SQLite journal."""

import json

import pytest
from test_runtime_p01 import (
    PREFIX,
    READ_ROUTE,
    SCOPING,
    completion,
    events,
    inspect_stdout,
    run_case,
    tools_reply,
)

from gda_fixtures import material_index, sdk_feedback

from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.enums import CaseStatus

HYPOTHESIS = {
    "ref": "local:h",
    "mechanism": "Possible import filtering",
    "rationale": "A bounded candidate",
}

def request_turn(request):
    request = json.loads(request.content)
    if "tools" not in request:
        return None, {}
    messages = request["messages"]
    return json.loads(messages[-1]["content"]), sdk_feedback(messages)



@pytest.mark.parametrize(("changed", "error"), [
    ("case", "MODEL_CASE_CONTEXT_CHANGED"),
    ("topology", "TOPOLOGY_CONTEXT_CHANGED"),
])
async def test_cognition_rejects_external_revision_then_uses_fresh_snapshot(
    tmp_path, monkeypatch, changed, error,
):
    from anthill.case.sqlite_store import SQLiteDomainStore
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.relations import RelationOrigin, TopologySource

    rounds = 0

    def provider(request):
        nonlocal rounds
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                if changed == "case":
                    before = tx.get("case:p01")
                    tx.replace(before.advance(CaseStatus.RUNNING), before.revision)
                else:
                    before = tx.topology("case:p01")
                    graph = before.model_copy(deep=True)
                    graph.put_node(
                        ObjectRef(object_type="DEVICE", identity={"device": "CE"}),
                        TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("report:fixture",)),
                    )
                    tx.replace_topology(before, graph)
        if rounds <= 2:
            if rounds == 2:
                assert receipts["call-0"]["code"] == error
                assert not payload["committed_hypothesis_refs"]
            return tools_reply("propose_hypotheses", {"hypotheses": [HYPOTHESIS]})
        assert rounds == 3 and receipts["call-0"]["committed"]
        return tools_reply("abstain", {"reason": "No evidence for an independent conclusion."})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [hypothesis] = result.context_pack.epistemic_state.hypotheses
    assert len(hypothesis.revisions) == 1



async def test_read_commit_rechecks_scope_after_dispatch(tmp_path, monkeypatch):
    from anthill.case.diagnosis_trace import DiagnosisTrace

    append = DiagnosisTrace.append
    dispatches = []

    def change_before_commit(self, kind, payload, **kwargs):
        if kind == "diagnosis_read":
            assert payload["adapter_calls"] == payload["physical_reads"] == 1
            with self.store.transaction() as tx:
                scope = tx.scope(self.case_id)
                tx.replace_scope(scope.model_copy(update={"revision": scope.revision + 1}), scope.revision)
            dispatches.append(payload["observation_id"])
        return append(self, kind, payload, **kwargs)

    monkeypatch.setattr(DiagnosisTrace, "append", change_before_commit)

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        return tools_reply("read_network", READ_ROUTE)

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert len(dispatches) == 1
    assert "DIAGNOSIS_READ_SCOPE_CHANGED" in json.dumps(result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        assert tx.scope(result.case_id).revision == 1
        assert tx.observations(result.case_id) == ()
        assert not tx.evidence(result.case_id)
        assert not tx.topology(result.case_id).nodes
