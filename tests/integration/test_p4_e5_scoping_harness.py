"""Native Scoping boundary without retired structural write or transport contracts."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment, delegate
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
        if capability == SCOPE:
            if turns[capability] == 1:
                return RETIRED_TOOLS
            if delegated:
                return [("report", {"request_id": ctx["inbound"][0], "content": "The attachment remains unverified."}), WAIT]
            return [("handoff", {"receiver": GDA, "content": "No structure was written."}), WAIT]
        if delegated and turns[capability] == 1:
            return [delegate(SCOPE), WAIT]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, menus=menus, root=GDA if delegated else SCOPE,
        environment=env,
    )
    assert menus and all({"request", "inform", "wait"} <= menu for menu in menus)
    assert "handoff" in menus[0] and "report" not in menus[0]
    assert any("report" in menu and "handoff" not in menu for menu in menus) == delegated
    assert all(not {name for name, _ in RETIRED_TOOLS} & menu for menu in menus)
    assert not env.backend.calls and turns[SCOPE] == 2
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE)
                   if e["kind"] == "action" and e["name"] in dict(RETIRED_TOOLS)]
        assert len(actions) == 2
        assert all(e["outcome"] == "REJECTED" and e["reason_code"] == "INVALID_ACTION"
                   for e in actions)
        assert not tx.topology(CASE).edges


async def test_confirmed_structured_material_supports_handoff_without_raw(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "state.db")
    env = ReadEnvironment()
    calls = Counter()
    pin = None

    def respond(ctx):
        nonlocal pin
        capability = ctx["capability"]
        calls[capability] += 1
        if capability == SCOPE:
            if calls[capability] == 1:
                return [READ]
            pin = next(item["version_ref"] for item in ctx["workbench"]["evidence_summary"]
                       if "version_ref" in item)
            return [("handoff", {
                "receiver": GDA, "content": "One local adjacency was observed.",
                "references": [pin],
            }), WAIT]
        if calls[capability] == 1:
            assert ctx["events"][0]["message"]["references"] == [pin]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPE, environment=env)
    assert len(env.backend.calls) == 1 and pin is not None
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE)
        assert tx.handoff_count(CASE) == 1
        assert any(pin in e.get("refs", ()) for e in tx.diagnosis_events(CASE)
                   if e["kind"] == "material_delivered")
