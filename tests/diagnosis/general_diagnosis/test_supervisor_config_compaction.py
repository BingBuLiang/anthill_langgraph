from anthill.workbench.projection import project_workbench, suppress_delivered_fact_duplicates


def test_workbench_prefers_explicit_fact_body_and_keeps_locators_separate():
    fact = {"evidence_id": "ev:fact", "observation_id": "obs:state", "fact": {"mode": "active"}}
    empty = {"evidence_id": "ev:empty", "observation_id": "obs:empty", "subject_key": "unknown", "origin": "OBSERVED_STATE", "fact": {}}
    raw = {"evidence_id": "ev:raw", "observation_id": "obs:raw", "subject_key": "cli", "origin": "OBSERVED_STATE", "fact": {"kind": "raw_cli"}}
    view = project_workbench({"evidence_summary": [fact, empty, raw]})

    expected = [fact]
    assert view["evidence_summary"] == expected
    locator, capture = view["observation_summary"]
    assert locator["fact_locators"][0]["evidence_id"] == "ev:empty"
    assert capture["evidence_id"] == "ev:raw" and "fact" not in capture
    explicit = {"active": True, "epoch_match": "MATCH", "normalized_evidence": fact}
    assert suppress_delivered_fact_duplicates(view, explicit)["evidence_summary"] == []
    assert suppress_delivered_fact_duplicates(view, explicit | {"active": False})["evidence_summary"] == expected
