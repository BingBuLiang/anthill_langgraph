"""An Observation ID is not permission to cite one of its raw windows."""

from types import SimpleNamespace

from anthill.host.observation_citations import observation_citation


class Sources:
    def span(self, case_id, pin):
        return SimpleNamespace(observation_id="obs:one") if pin != "span:other" else None

    def evidence(self, case_id):
        return ()


def test_observation_citation_requires_one_current_delivered_candidate():
    tx = Sources()
    current = {"span:one", "span:two", "span:not-delivered"}
    resolve = lambda pin: pin if pin in current else None
    assert observation_citation(tx, "c", "obs:one", {"span:one", "span:stale"}, resolve) == "span:one"
    assert observation_citation(tx, "c", "obs:one", {"span:one", "span:two"}, resolve) is None
    assert observation_citation(tx, "c", "obs:one", {"span:other", "span:stale"}, resolve) is None
    assert observation_citation(tx, "c", "obs:missing", {"span:one"}, resolve) is None
