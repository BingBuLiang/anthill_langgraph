"""Snapshot checks at model return and at read commit, including charged stale reads."""

import pytest
from test_p2_material_visibility import READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, diagnose
from test_runtime_p2a import ABSTAIN, PROPOSE, finish

from anthill.network.object_ref import ObjectRef
from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.topology.relations import RelationOrigin, TopologySource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.reasoning.epistemic_state import EpistemicState


def advance_scope(store):
    with store.transaction() as tx:
        scope = tx.scope(CASE)
        tx.replace_scope(scope.model_copy(update={"revision": scope.revision + 1}), scope.revision)


@pytest.mark.parametrize(
    ("changed", "error"),
    [
        ("case", "MODEL_CASE_CONTEXT_CHANGED"),
        ("topology", "TOPOLOGY_CONTEXT_CHANGED"),
        ("scope", "DIAGNOSIS_READ_SCOPE_CHANGED"),
    ],
)
async def test_cognition_rejects_external_revision_then_uses_fresh_snapshot(
    tmp_path,
    monkeypatch,
    changed,
    error,
):
    store = SQLiteDomainStore(tmp_path / "basis.db")
    rounds = 0

    def respond(ctx):
        nonlocal rounds
        rounds += 1
        items = ctx["workbench"]["feedback"]
        if rounds == 1:
            if changed == "scope":
                advance_scope(store)
            else:
                with store.transaction() as tx:
                    if changed == "case":
                        before = tx.get(CASE)
                        tx.replace(before.advance(CaseStatus.RUNNING), before.revision)
                    else:
                        before = tx.topology(CASE)
                        graph = before.model_copy(deep=True)
                        graph.put_node(
                            ObjectRef(object_type="DEVICE", identity={"device": "EXAMPLE"}),
                            TopologySource(
                                origin=RelationOrigin.USER_REPORTED, refs=("report:fixture",)
                            ),
                        )
                        tx.replace_topology(before, graph)
            return [PROPOSE]
        if rounds == 2:
            assert items[0]["reason_code"] == error, items
            with store.transaction(write=False) as tx:
                assert not EpistemicState.from_events(
                    CASE, tx.diagnosis_events(CASE)
                ).hypothesis_refs
            return [PROPOSE]
        if rounds == 3:
            assert items[0]["result"]["hypotheses"][0].endswith("@1")
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.status is CaseStatus.ABSTAINED and rounds == 4
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert len([e for e in log if e["kind"] == "cognition_committed"]) == 1


async def test_read_commit_rechecks_scope_after_dispatch(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "read.db")

    class ScopeRace(Replay):
        async def request(self, path, payload=None):
            response = await super().request(path, payload)
            if self.reads:
                advance_scope(store)
            return response

    replay = ScopeRace()

    def respond(ctx):
        items = ctx["workbench"]["feedback"]
        if not items:
            return [READ]
        if items[0]["name"] == "read_cli":
            assert "DIAGNOSIS_READ_SCOPE_CHANGED" in str(items)
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        environment=replay.environment(),
        host_policy=READ_POLICY,
        capabilities=CapabilityRegistry(()),
        allow_model_raw_output=True,
    )
    assert replay.reads == 1 and result.status is CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert tx.scope(CASE).revision == 1
        assert not tx.observations(CASE) and not tx.evidence(CASE) and not tx.topology(CASE).nodes
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.NETWORK_READ] == 1
