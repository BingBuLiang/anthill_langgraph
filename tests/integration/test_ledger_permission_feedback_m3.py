"""Regression coverage for ledger permission feedback after M3 migration."""

from collections import Counter

from test_diagnostic_ledger import (
    CASE, GDA, SCOPING, WAIT, actions, handoff, item, query, rows, scenario,
    topology, update,
)

from anthill.contracts.errors import PermissionDenied
from anthill.host.dispatch import _feedback_rejection
from anthill.host.legacy_contract import apply_legacy_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_ledger_permission_rejection_uses_feedback_contract():
    outcome, reason, feedback = _feedback_rejection(
        PermissionDenied("POLICY_DENIED"), "update_ledger", {}, None,
    )
    assert outcome == "REJECTED"
    assert reason == "POLICY_DENIED"
    assert feedback["status"] == "FAILED"
    assert feedback["message"]


def test_legacy_policy_denial_uses_generic_guidance():
    feedback = apply_legacy_feedback(
        None, CASE, "actor", "update_ledger", {},
        {"outcome": "REJECTED", "reason_code": "POLICY_DENIED"}, None,
    )
    assert feedback["guidance"] == (
        "This action is unavailable in your current scope. Choose a tool from "
        "the current menu and use only authorized inputs."
    )


async def test_ledger_menu_denial_returns_new_feedback(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "ledger_permission.db")
    turns = Counter()
    menus = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        if role == SCOPING:
            return {
                1: [topology(), ("inform", {"receiver": "GDA", "note": "Checking scope."})],
                2: [query(), handoff("unknown")],
                3: [handoff("A")],
            }[turns[role]]
        assert role == GDA
        if turns[role] == 1:
            assert "update_ledger" not in menus[-1]
            return [update(item())]
        return [WAIT]

    await scenario(store, monkeypatch, respond, menus=menus)
    [denial] = actions(store)
    assert denial["outcome"] == "REJECTED"
    assert denial["reason_code"] == "POLICY_DENIED"
    assert denial["feedback"]["status"] == "FAILED"
    assert denial["feedback"]["message"]
    assert "guidance" not in denial
    assert rows(store) == [item("A", refs=[], note="")]
