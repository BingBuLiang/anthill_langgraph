"""Native runtime coverage for the hypothesis update tool."""

import pytest
from collections import Counter

from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, RECORD_SAMPLE, diagnose, inconclusive

from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


async def test_hypothesis_native_feedback_and_replay(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "hypothesis.db")
    turns = Counter()
    menus = []
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        event = dispatch(tx, case, turn, ordinal, **kwargs)
        if event and event.get("name") == "update_hypothesis" and event.get("feedback", {}).get("status") == "UPDATED":
            raise RuntimeError("restart after hypothesis commit")
        return event

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            try:
                await run(db, case, **kwargs)
            except RuntimeError as exc:
                assert str(exc) == "restart after hypothesis commit"
            else:
                raise AssertionError("restart was not exercised")
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        turns[ctx["capability"]] += 1
        n = turns[GDA]
        if n == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "fault A"}]})]
        if n == 2:
            return [("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "fault B"}]})]
        if n == 3:
            return [("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "fault C"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, menus=menus)
    assert "update_hypothesis" in menus[0]
    assert not {"record_hypotheses", "revise_hypothesis"} & menus[0]
    with store.transaction() as tx:
        actions = [event for event in tx.diagnosis_events(CASE)
                   if event["kind"] == "action" and event["name"] == "update_hypothesis"]
        assert [event["feedback"]["status"] for event in actions] == ["UPDATED", "UPDATED", "FAILED"]
        assert actions[0]["feedback"]["hypotheses"][0]["outcome"] == "CREATED"
        assert actions[1]["feedback"]["hypotheses"][0]["outcome"] == "REVISED"
        assert actions[0]["feedback"]["hypotheses"][0]["ref"] == "H1@1"
        assert actions[1]["feedback"]["hypotheses"][0]["ref"] == "H1@2"
        assert actions[2]["feedback"]["errors"][0]["current_ref"] == "H1@2"
        assert actions[2]["feedback"]["errors"][0]["path"] == "hypotheses[0].ref"
        for event in actions:
            assert loop.dispatch(tx, CASE, event["turn"], event["ordinal"],
                                 roles=None, authorize=None, resolve=None) == event


async def test_fault_target_feedback_uses_original_input_position(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "targets.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "valid"},
                {"mechanism": "invalid", "fault_targets": ["ZZZ", "EXAMPLE"]},
            ]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [action] = [e for e in events if e.get("name") == "update_hypothesis"]
        assert action["feedback"]["status"] == "FAILED"
        assert action["feedback"]["errors"][0]["path"] == "hypotheses[1].fault_targets[0]"
        assert not any(e["kind"] == "cognition_committed" for e in events)


async def test_sources_and_atomic_batch_through_runtime(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "sources.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [read("show version")]
        if turns == 2:
            return [RECORD_SAMPLE]
        if turns == 3:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "valid source", "sources": ["E1"]},
                {"mechanism": "invalid source", "sources": ["E999"]},
            ]})]
        if turns == 4:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "valid source", "sources": ["E1"]},
            ]})]
        if turns == 5:
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@1", "sources": ["E1"]},
            ]})]
        return [WAIT]

    await run_captures(store, monkeypatch, respond,
                       {"EXAMPLE": {"show version": "interface is down\n"}})
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_hypothesis"]
        commits = [e for e in events if e["kind"] == "cognition_committed"]
        assert [a["feedback"]["status"] for a in actions] == ["FAILED", "UPDATED", "UNCHANGED"]
        assert actions[0]["feedback"]["errors"][0]["path"] == "hypotheses[1].sources[0]"
        assert len(commits) == 2
        assert len(commits[0]["payload"]["hypotheses"]) == 1
        assert commits[0]["payload"]["relations"][0]["source"]["ref"] == "E1"


async def test_replay_after_commit_before_turn_completion(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "replay.db")
    run, end_turn = runtime.run_case, DomainTransaction.end_turn
    captured = []

    def interrupted(tx, case, turn):
        actions = tx.actions(case, turn)
        if actions and actions[0].get("name") == "update_hypothesis" and not captured:
            captured.append(actions[0])
            raise RuntimeError("after committed action")
        return end_turn(tx, case, turn)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "end_turn", interrupted)
            with pytest.raises(RuntimeError, match="after committed action"):
                await run(db, case, **kwargs)
        with SQLiteDomainStore(db.path).transaction(write=False) as tx:
            assert captured[0] in tx.diagnosis_events(case)
            assert not tx.turn(case, captured[0]["turn"])[2]
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    turns = 0
    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "committed"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction() as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_hypothesis"]
        assert actions == captured
        assert loop.dispatch(tx, CASE, actions[0]["turn"], actions[0]["ordinal"],
                             roles=None, authorize=None, resolve=None) == captured[0]


@pytest.mark.parametrize("reverse", [False, True])
async def test_batch_revisions_validate_final_state_in_input_order(tmp_path, monkeypatch, reverse):
    store = SQLiteDomainStore(tmp_path / "batch-final.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "A"}, {"mechanism": "B"}]})]
        if turns == 2:
            rows = [{"ref": "H1@1", "mechanism": "B"}, {"ref": "H2@1", "mechanism": "C"}]
            return [("update_hypothesis", {"hypotheses": rows[::-1] if reverse else rows})]
        if turns == 3:
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@2", "mechanism": "duplicate"},
                {"ref": "H2@2", "mechanism": "duplicate"},
            ]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_hypothesis"]
        assert [a["feedback"]["status"] for a in actions] == ["UPDATED", "UPDATED", "FAILED"]
        expected = ["H2@2", "H1@2"] if reverse else ["H1@2", "H2@2"]
        assert [item["ref"] for item in actions[1]["feedback"]["hypotheses"]] == expected
        assert all(item["outcome"] == "REVISED" for item in actions[1]["feedback"]["hypotheses"])
        commits = [e for e in events if e["kind"] == "cognition_committed"]
        assert len(commits) == 2
        graph = recover_cognition(tx, CASE)["T0"]
        assert {graph.hypothesis(ref).mechanism for ref in graph.hypothesis_refs} == {"B", "C"}


async def test_revision_matching_existing_hypothesis_returns_failed_feedback(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "duplicate.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "fault A"}, {"mechanism": "fault B"}]})]
        if turns == 2:
            return [("update_hypothesis", {"hypotheses": [{"ref": "H2@1", "mechanism": "fault A"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        updates = [e for e in events if e.get("name") == "update_hypothesis"]
        assert [e["feedback"]["status"] for e in updates] == ["UPDATED", "FAILED"]
        assert updates[1]["feedback"]["errors"][0]["path"] == "hypotheses[0]"
        commits = [e for e in events if e["kind"] == "cognition_committed"]
        assert len(commits) == 1


async def test_delivered_claim_can_ground_hypothesis(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "claim.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == HVA:
            if n == 1:
                return [read("show version")]
            if n == 2:
                return [RECORD_SAMPLE]
            if n == 3:
                return [("update_claim", {"claims": [
                    {"statement": "The interface is down.", "sources": ["E1"]},
                ]})]
            return [("report", {"request_id": ctx["inbound"][0], "references": ["C1@1"],
                                "coverage": "PARTIAL", "verdict": "SUPPORTED",
                                "reason": "The interface is down."}), WAIT]
        if n == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "initial fault"}]})]
        if n == 2:
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@1", "sources": ["C1@1"]},
            ]})]
        if n == 3:
            return [("request", {"receiver": HVA, "hypothesis": "H1@1",
                                 "instruction": "Investigate."}), WAIT]
        if n == 4:
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@1", "sources": ["C1@1"]},
            ]})]
        return [WAIT]

    await run_captures(store, monkeypatch, respond,
                       {"EXAMPLE": {"show version": "interface is down\n"}})
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        updates = [e for e in events if e.get("name") == "update_hypothesis"]
        assert [e["feedback"]["status"] for e in updates] == ["UPDATED", "FAILED", "UPDATED"]
        assert updates[1]["feedback"]["errors"][0]["path"] == "hypotheses[0].sources[0]"
        assert updates[2]["feedback"]["hypotheses"] == [{"ref": "H1@1", "outcome": "UPDATED"}]
        commits = [e for e in events if e["kind"] == "cognition_committed"]
        assert any(r["source"]["ref"].startswith("claim:")
                   for e in commits for r in e["payload"]["relations"])
        assert recover_cognition(tx, CASE)


async def test_verifier_cannot_invoke_hypothesis_update(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "authorization.db")
    turns = Counter()
    menus = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        if role == HVA:
            if turns[role] == 1:
                assert "update_hypothesis" not in menus[-1]
                return [("update_hypothesis", {"hypotheses": [{"mechanism": "forbidden"}]}),
                        inconclusive(ctx["inbound"][0], "Need more evidence."), WAIT]
            return [WAIT]
        if turns[role] == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "candidate"}]})]
        if turns[role] == 2:
            return [("request", {"receiver": HVA, "hypothesis": "H1@1",
                                 "instruction": "Check the hypothesis."}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, menus=menus)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        writes = [e for e in events if e.get("name") == "update_hypothesis"]
        assert len(writes) == 2
        assert writes[0]["feedback"]["status"] == "UPDATED"
        assert writes[1]["outcome"] == "REJECTED"
        assert writes[1]["feedback"]["status"] == "FAILED"
        assert len([e for e in events if e["kind"] == "cognition_committed"]) == 1


async def test_mixed_batch_order_and_same_version_rationale(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "existing"}]})]
        if turns == 2:
            return [("update_hypothesis", {"hypotheses": [
                {"mechanism": "second"},
                {"ref": "H1@1", "rationale": "additional rationale"},
                {"mechanism": "third"},
            ]})]
        if turns == 3:
            return [("update_hypothesis", {"hypotheses": [
                {"ref": "H1@1", "rationale": "additional rationale"},
            ]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_hypothesis"]
        assert actions[1]["feedback"]["hypotheses"] == [
            {"ref": "H2@1", "outcome": "CREATED"},
            {"ref": "H1@1", "outcome": "UPDATED"},
            {"ref": "H3@1", "outcome": "CREATED"},
        ]
        assert actions[2]["feedback"]["status"] == "UNCHANGED"


async def test_all_observation_sources_rejected_together_then_corrected(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "observations.db")
    refs = ["O68", "O82", "O85", "O86", "O76", "O80"]
    rows = iter([
        {"mechanism": "OSPF mismatch", "sources": refs},
        {"mechanism": "OSPF mismatch"},
        {"mechanism": "OSPF mismatch", "sources": ["O68"]},
        {"ref": "H1@1", "mechanism": "OSPF mismatch on uplink"},
        {"ref": "H1@1", "fault_targets": ["ZZZ", "EXAMPLE", "AAA"],
         "sources": ["E999", "H1@2", "O82"]},
        {"ref": "H99@1", "rationale": None, "fault_targets": ["ZZZ"],
         "sources": ["O68", None, "O82"]},
    ])

    def respond(ctx):
        row = next(rows, None)
        return [("update_hypothesis", {"hypotheses": [row]})] if row else [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_hypothesis"]
        first, created, repeated, revised, stale, malformed = [a["feedback"] for a in actions]
        assert len(first["errors"]) == len(refs)
        for i, (ref, issue) in enumerate(zip(refs, first["errors"], strict=True)):
            assert issue["path"] == f"hypotheses[0].sources[{i}]"
            for term in (ref, "Observation ID", "record_evidence", "line_ranges", "omit"):
                assert term in issue["message"]
        assert created["hypotheses"][0]["ref"] == "H1@1"
        assert repeated["errors"] == first["errors"][:1]
        assert revised["hypotheses"][0]["ref"] == "H1@2"
        assert stale["errors"][0]["current_ref"] == "H1@2"
        assert [e["path"] for e in stale["errors"]] == [
            "hypotheses[0]." + field for field in (
                "ref", "fault_targets[0]", "fault_targets[2]",
                "sources[0]", "sources[1]", "sources[2]",
            )
        ]
        assert {e["path"] for e in malformed["errors"]} == {
            "hypotheses[0]." + field for field in (
                "ref", "rationale", "fault_targets[0]", "sources[0]", "sources[1]", "sources[2]",
            )
        }
        by_path = {e["path"]: e["message"] for e in malformed["errors"]}
        assert "H1@1" in by_path["hypotheses[0].ref"]
        assert sum(e["kind"] == "cognition_committed" for e in events) == 2
        for action in actions:
            if action["feedback"]["status"] == "FAILED":
                assert action["runtime_facts"]["cognition_changed"] is False


async def test_duplicate_revision_and_invalid_sources_reported_together(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "duplicate-sources.db")
    rows = iter([
        {"mechanism": "A"},
        {"mechanism": "B"},
        {"ref": "H2@1", "mechanism": "A", "sources": ["O1", "E999"]},
    ])

    def respond(ctx):
        row = next(rows, None)
        return [("update_hypothesis", {"hypotheses": [row]})] if row else [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        last = [e for e in events if e.get("name") == "update_hypothesis"][-1]
        errors = last["feedback"]["errors"]
        assert [e["path"] for e in errors] == [
            "hypotheses[0]", "hypotheses[0].sources[0]", "hypotheses[0].sources[1]",
        ]
        assert "duplicates" in errors[0]["message"]
        assert "search_evidence" in errors[2]["message"]
        assert sum(e["kind"] == "cognition_committed" for e in events) == 2
