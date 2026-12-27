"""Audit role tools by execution effect, independent of menu authorization."""

import tomllib
from pathlib import Path

import pytest

from anthill.host.legacy_contract import diagnostic_progress, recovery_progress
from anthill.host.tools import ACTIONS

LOOKUPS = {"read_cli", "read_observation", "read_evidence", "search_observations",
           "search_evidence", "query_topology", "recall_context", "load_skill", "list_commands"}
WRITES = {
    "update_ledger": ("UPDATED", {}),
    "record_evidence": ("RECORDED", {"created_refs": ["E1"]}),
    "update_claim": ("RECORDED", {"cognition_changed": True}),
    "update_hypothesis": ("UPDATED", {"cognition_changed": True}),
    "retract_relation": ("RETRACTED", {"cognition_changed": True}),
    "record_topology": ("UPDATED", {"topology_changed": True}),
    "correct_topology": ("PARTIAL", {"topology_changed": True}),
    "save_diagnosis": ("SAVED", {}),
}
MESSAGES = {"request", "report", "inform", "cancel_request", "handoff"}


def test_all_role_tools_accounted_for():
    definitions = Path(__file__).resolve().parents[2] / "src/anthill/agents/definitions"
    tags = set()
    for role in ("scoping", "diagnosis", "verifier"):
        tags.update(tomllib.loads((definitions / f"{role}.toml").read_text())["tool_tags"])
    assert tags == LOOKUPS | WRITES.keys() | {"wait", "finish_diagnosis"}
    assert ACTIONS.keys() == MESSAGES | {"wait"}


@pytest.mark.parametrize("name", sorted(MESSAGES))
def test_only_new_accepted_messages_advance(name):
    event = {"name": name, "outcome": "ACCEPTED"}
    assert recovery_progress(event)
    assert not recovery_progress({**event, "reused": True})
    assert not recovery_progress({**event, "outcome": "REJECTED"})


@pytest.mark.parametrize("name", sorted(LOOKUPS | {"wait", "finish_diagnosis"}))
def test_success_alone_is_not_diagnostic_progress(name):
    assert not recovery_progress({"name": name, "outcome": "EXECUTED",
                                  "feedback": {"status": "SUCCEEDED"}})


@pytest.mark.parametrize("name", WRITES)
def test_committed_write_effects(name):
    status, facts = WRITES[name]
    action = {"name": name, "outcome": "EXECUTED", "feedback": {"status": status},
              "runtime_facts": facts}
    assert recovery_progress(action)
    assert diagnostic_progress(action) is True
    assert not recovery_progress({**action, "outcome": "REJECTED"})
    for status in ("FAILED", "UNCHANGED", "UNKNOWN"):
        unchanged = {k: [] if k == "created_refs" else False for k in facts}
        event = {**action, "feedback": {"status": status}, "runtime_facts": unchanged}
        assert not recovery_progress(event)
        assert diagnostic_progress(event) is (False if status == "UNCHANGED" else None)
