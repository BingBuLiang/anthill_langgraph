"""Native Scoping boundary without retired structural write or transport contracts."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import SCOPE, ReadEnvironment, delegate
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

RETIRED_TOOLS = (("record_lead", {"statement": "Check the other side."}),
                 ("record_unknown", {"question": "Which interface is connected?"}))


@pytest.mark.parametrize("delegated", [False, True])
async def test_sdk_and_host_exclude_both_legacy_writes(tmp_path, monkeypatch, delegated):
    store = SQLiteDomainStore(tmp_path / "tools.db")
    menus = []
    env = ReadEnvironment()
    turns = Counter()

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if menus[-1] != {"handoff"}:
            assert ("request" in menus[-1]) == (capability == GDA)
            assert "wait" in menus[-1]
            assert "inform" not in menus[-1]
        if capability == SCOPE:
            if turns[capability] == 1:
                return RETIRED_TOOLS
            if delegated:
                return [("report", {"request_id": ctx["inbound"][0], "reason": "The attachment remains unverified."}), WAIT]
            return [("handoff", {"receiver": GDA, "references": []}), WAIT]
        if delegated and turns[capability] == 1:
            return [delegate(SCOPE), WAIT]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, menus=menus, root=GDA if delegated else SCOPE,
        environment=env,
    )
    assert ("handoff" in menus[0]) == (not delegated)
    assert "report" not in menus[0]
    assert any("report" in menu and "handoff" not in menu for menu in menus) == delegated
    assert all(not {name for name, _ in RETIRED_TOOLS} & menu for menu in menus)
    assert not env.backend.calls and turns[SCOPE] == (2 if delegated else 3)
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE)
                   if e["kind"] == "action" and e["name"] in dict(RETIRED_TOOLS)]
        assert len(actions) == 2
        assert all(e["outcome"] == "REJECTED" and e["reason_code"] == "INVALID_ACTION"
                   for e in actions)
        assert not tx.topology(CASE).edges
