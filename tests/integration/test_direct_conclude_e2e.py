"""Agent Skill content is neither a structural fact nor a mandatory script."""

from collections import Counter

import pytest
from test_p4_a_2_vertical_slices import RecordEnvironment
from test_runtime_evaluation import CASE, GDA, diagnose

from anthill.contracts.enums import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("load", [False, True])
async def test_skill_is_loaded_only_after_agent_requests_it(tmp_path, monkeypatch, load):
    store = SQLiteDomainStore(tmp_path / "skill.db")
    calls = Counter()
    env = RecordEnvironment()

    def respond(ctx):
        calls[GDA] += 1
        n = calls[GDA]
        feedback = ctx["workbench"]["feedback"]
        if n == 1:
            assert not feedback
            if load:
                return [("load_skill", {"query": "VRRP"})]
        if n == 2 and load:
            assert feedback[0]["name"] == "load_skill"
            assert feedback[0]["outcome"] == "EXECUTED", feedback[0]
        if n == 2 + load:
            return [
                (
                    "finish",
                    {"content": "No supported diagnosis.", "references": [feedback[0]["result"]]},
                )
            ]
        return [("propose_result", {"kind": "ABSTAIN", "reason": "Skill text is not evidence."})]

    result, _ = await diagnose(store, monkeypatch, respond, environment=env)
    assert result.status == CaseStatus.ABSTAINED
    assert not result.diagnosis_result.evidence_ids and not env.adapter.calls
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert sum(e["kind"] == "action" and e["name"] == "load_skill" for e in log) == int(load)
