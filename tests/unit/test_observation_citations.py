"""An Observation ID is not permission to cite one of its raw windows."""

from types import SimpleNamespace

from anthill.host.observation_citations import observation_citation


class Sources:
    def span(self, case_id, pin):
        return SimpleNamespace(observation_id="O1") if pin != "E4" else None


def test_observation_citation_requires_one_current_delivered_candidate():
    tx = Sources()
    current = {"E1", "E2", "E5"}
    resolve = lambda pin: pin if pin in current else None
    assert observation_citation(tx, "c", "O1", {"E1", "E3"}, resolve) == "E1"
    assert observation_citation(tx, "c", "O1", {"E1", "E2"}, resolve) is None
    assert observation_citation(tx, "c", "O1", {"E4", "E3"}, resolve) is None
    assert observation_citation(tx, "c", "O2", {"E1"}, resolve) is None
