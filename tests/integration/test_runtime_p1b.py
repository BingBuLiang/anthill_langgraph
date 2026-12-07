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

from gda_fixtures import material_index

from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.enums import CaseStatus

HYPOTHESIS = {
    "ref": "local:h",
    "mechanism": "Possible import filtering",
    "rationale": "A bounded candidate",
}
LIST = {"request": {"operation": "list_observations"}}


def request_turn(request):
    request = json.loads(request.content)
    if "tools" not in request:
        return None, {}
    messages = request["messages"]
    return json.loads(messages[-1]["content"]), {
        row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"
    }


@pytest.mark.parametrize("mode", [
    "pool", "invalid_source", "local_query", "partial_pool", "write_failure",
    "replay", "duplicate", "terminal", "mixed_terminal",
])
async def test_cognition_commit_and_independent_companions(tmp_path, monkeypatch, mode):
    rounds = 0
    obs = None
    if mode == "write_failure":
        append = DomainTransaction.append_diagnosis_event

        def fail_write(self, case, sequence, entry):
            if entry["kind"] == "cognition_committed":
                raise RuntimeError("injected journal write failure")
            return append(self, case, sequence, entry)

        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_write)
    if mode == "replay":
        review = TurnAdmissionService.review_reasoning

        def replay(self, delta, revision, stop, key, *, defer_progress):
            first = review(self, delta, revision, stop, key, defer_progress=defer_progress)
            if first[1] is None:
                case_revision = self.session.case.revision
                assert review(self, delta, revision, stop, key, defer_progress=defer_progress) == first
                assert self.session.case.revision == case_revision
            return first

        monkeypatch.setattr(TurnAdmissionService, "review_reasoning", replay)

    def handle(request):
        nonlocal rounds, obs
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            return tools_reply("read_network", READ_ROUTE)
        if rounds == 2:
            [evidence] = material_index(payload["context_pack"])
            obs = evidence["observation_id"]
            return tools_reply("inspect_evidence", {"request": inspect_stdout(obs, PREFIX)["request"]})
        if rounds == 3:
            [window] = payload["evidence_working_set"]
            source = "ev:missing" if mode == "invalid_source" else "receipt:" + window["receipt_id"]
            claim = {"ref": "local:c", "statement": "The local RIB selects a route to this prefix."}
            write = ("submit_claims", {"claims": [claim] * (2 if mode == "duplicate" else 1),
                                       "relations": [{"source_ref": source, "target_ref": "local:c",
                                                      "relation": "SUPPORTS", "reason": "The route is selected in the returned RIB."}]})
            if mode == "terminal":
                return tools_reply("abstain", {"reason": "More path information is required."}, write)
            if mode == "mixed_terminal":
                return tools_reply("abstain", {"reason": "Unknown path"}, write, ("inspect_evidence", LIST))
            ref = {"local_query": "local:c", "partial_pool": "span:unknown"}.get(mode, obs)
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": ref}},
                               write, ("inspect_evidence", LIST))
        if rounds == 4 and mode in {"pool", "partial_pool", "replay"}:
            assert receipts["call-1"]["committed"]
            claim_ref = receipts["call-1"]["local_refs"]["local:c"]
            assert receipts["call-2"]["status"] == "OK"
            assert receipts["call-0"]["status"] == ("REJECTED" if mode == "partial_pool" else "OK")
            return tools_reply("inspect_evidence", {"request": {"operation": "get_cognition_graph",
                                                               "refs": [claim_ref]}})
        if rounds == 5:
            graph = payload["context_pack"]["evidence_access_feedback"]["cognition_graph"]
            assert {node["kind"] for node in graph["nodes"]} == {"claim", "evidence"}
            [relation] = graph["relations"]
            assert relation["relation"] == "SUPPORTS"
        if rounds == 4 and mode == "invalid_source":
            assert receipts["call-1"]["status"] == "REJECTED"
            assert receipts["call-0"]["status"] == receipts["call-2"]["status"] == "OK"
        return tools_reply("abstain", {"reason": "Fixture complete."})

    errors = []

    def provider(request):
        try:
            return handle(request)
        except Exception as error:
            errors.append(error)
            raise

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    if errors:
        raise errors[0]
    assert result.status is (CaseStatus.FAILED if mode == "write_failure" else CaseStatus.ABSTAINED)
    with store.transaction(write=False) as tx:
        commits = [row["payload"] for row in tx.diagnosis_events(result.case_id)
                   if row["kind"] == "cognition_committed"]
    if mode in {"pool", "partial_pool", "terminal", "replay"}:
        [commit] = commits
        assert commit["tool_call_id"] == "call-1"
        assert commit["local_refs"]["local:c"].startswith("claim:")
    else:
        assert not commits
        assert not result.context_pack.cognition_graph["nodes"]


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


async def test_raw_budget_zero_allows_reasoning_and_metadata(tmp_path, monkeypatch):
    from anthill.contracts.enums import BudgetResource

    rounds = 0

    def provider(request):
        nonlocal rounds
        payload, receipts = request_turn(request)
        if payload is None:
            return completion(content=SCOPING)
        rounds += 1
        if rounds == 1:
            assert not payload["required_stop"]
            return tools_reply(
                "propose_hypotheses", {"hypotheses": [HYPOTHESIS]},
                ("inspect_evidence", LIST),
            )
        assert rounds == 2 and receipts["call-0"]["committed"]
        assert receipts["call-1"]["status"] == "OK"
        return tools_reply("abstain", {"reason": "Fixture complete"})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, first_action_batch=True,
        quotas={BudgetResource.MODEL_RAW_BYTES: 0},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "evidence_working_set_dispatched")
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0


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
