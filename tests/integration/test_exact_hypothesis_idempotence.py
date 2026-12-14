"""Exact structured proposals reuse one hypothesis; similar mechanisms remain separate."""
import pytest

from anthill.reasoning.graph import EpistemicState
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose, feedback_from_wire


@pytest.mark.parametrize("workbench", [True, False])
async def test_identical_hypothesis_is_idempotent_across_independent_turns(tmp_path, monkeypatch, workbench):
    store = SQLiteDomainStore(tmp_path / "hypotheses.sqlite3")
    wires, versions = [], []
    mechanism = "An installed route selects the wrong next hop."
    distinct = "An installed route selects the wrong next hop after a policy transition."
    revised = "The static route selects the wrong next hop."

    def propose(text):
        return "record_hypotheses", {"hypotheses": [{
            "mechanism": text, "fault_targets": ["EXAMPLE"],
        }]}

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [propose(mechanism)]
        if 2 <= n <= 6:
            [action] = feedback_from_wire(ctx, wires[-1])
            assert action["outcome"] == "EXECUTED", action
            [version] = action["result"]["hypotheses"]
            versions.append(version)
            assert action["result"]["status"] == ("UNCHANGED" if n in (3, 6) else "RECORDED")
        if n == 2:
            return [propose(mechanism)]
        if n == 3:
            assert versions[0] == versions[1]
            return [propose(distinct)]
        if n == 4:
            assert versions[2] != versions[0]
            return [("revise_hypothesis", {"ref": versions[0], "mechanism": revised})]
        if n == 5:
            assert versions[3] == versions[0].split("@")[0] + "@2"
            return [propose(revised)]
        if n == 6:
            assert versions[4] == versions[3]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench)
    assert len(versions) == 5
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        changes = [e["changed"] for e in events if e["kind"] == "cognition_committed"]
        assert changes == [True, False, True, True, False]
        state = EpistemicState.from_events(CASE, events)
        first, other = (version.split("@")[0] for version in (versions[0], versions[2]))
        assert set(state.hypothesis_refs) == {first, other}
        assert state.hypothesis_at(first, 1).mechanism == mechanism
        assert state.hypothesis(first).mechanism == revised and state.hypothesis(first).producer.role == GDA
        assert state.hypothesis(other).mechanism == distinct
