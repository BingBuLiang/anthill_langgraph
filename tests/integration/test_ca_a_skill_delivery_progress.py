"""Legitimate Skill loads and malformed actions on actual native Runtime wires."""

from types import SimpleNamespace

import pytest

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, GDA, WAIT, OfflineEnvironment, diagnose

SCOPING = "diagnosis.scoping"
SKILL = "diagnostic.l3_reachability"


class AdvisoryEnvironment(OfflineEnvironment):
    def gateway(self, **kwargs):
        # Skill catalog applicability needs deployed platform metadata, not a physical read.
        return SimpleNamespace(device_platforms={"EXAMPLE": "frr"})


@pytest.mark.parametrize("kind", ["catalog", "load", "repeated"])
async def test_scoping_skill_information_is_available_without_forcing_an_action(kind, tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "skills.db")
    turns = 0
    query = ("load_skill", {"query": "reachability"})
    load = ("load_skill", {"skill_id": SKILL})

    def respond(context):
        nonlocal turns
        turns += 1
        assert context["capability"] == SCOPING
        if turns == 1:
            return [query] if kind == "catalog" else [load]
        if turns == 2:
            [first] = context["workbench"]["feedback"]
            result = first["result"]
            assert first["outcome"] == "EXECUTED"
            if kind == "catalog":
                assert result["status"] == "CATALOG_SEARCHED"
                assert any(item["skill_id"] == SKILL for item in result["matching_skills"])
            else:
                assert result["status"] == "LOADED"
                assert any(item["skill_id"] == SKILL and item["content"]
                           for item in result["knowledge_slices"])
            if kind == "repeated":
                return [load]
        if kind == "repeated" and turns == 3:
            [second] = context["workbench"]["feedback"]
            assert second["result"]["status"] == "REUSED"
        return [WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, environment=AdvisoryEnvironment(), root=SCOPING,
    )
    assert result.status is CaseStatus.STOPPED
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE)
        loaded = [event for event in tx.diagnosis_events(CASE) if event["kind"] == "skill_loaded"]
        assert len(loaded) == (0 if kind == "catalog" else 1)


async def test_repeated_invalid_discovery_does_not_force_scoping_handoff_or_drop_valid_actions(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "malformed.db")
    turns = 0
    captures = []

    def respond(context):
        nonlocal turns
        if context["capability"] == GDA:
            if not captures:
                assert context["events"][0]["message"]["primitive"] == "HANDOFF"
            captures.append(context)
            return [WAIT]
        turns += 1
        if turns > 1:
            [previous] = context["workbench"]["feedback"]
            assert previous["outcome"] == "EXECUTED"
            assert previous["result"]["assertions"][0]["outcome"] == "INVALID_ARGUMENTS"
        if turns <= 3:
            return [("assert_structure", {"assertions": [
                {"subject": {"device": "EXAMPLE"}, "basis_refs": ["span:missing"]},
            ]})]
        return [("handoff", {"receiver": GDA, "content": "No structural assertion was made."}), WAIT]

    menus = []
    result, _ = await diagnose(
        store, monkeypatch, respond, environment=AdvisoryEnvironment(), root=SCOPING, menus=menus,
    )
    assert result.status is CaseStatus.STOPPED
    assert turns == 4 and captures
    assert all({"assert_structure", "read_network", "handoff"} <= menu for menu in menus[:4])
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert not tx.topology(CASE).nodes
        assert not tx.observations(CASE)
