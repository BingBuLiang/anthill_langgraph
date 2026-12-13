"""Production startup uses no forced probes or synthetic handoffs under constraints."""

from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.resources import BudgetResource as Budget
from anthill.network.reads import READ_CLI
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY


@pytest.mark.parametrize("limit", [0, 3, None])
async def test_initial_scope_resource_constraints_preserve_real_read_feedback(
    tmp_path, monkeypatch, limit,
):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "state.db")
    turns = Counter()

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if capability == GDA:
            if turns[capability] == 1:
                assert not ctx["workbench"]["feedback"]
            return [WAIT]
        if turns[capability] == 1:
            assert not env.backend.calls and not ctx["workbench"]["evidence_summary"]
            return [READ]
        [feedback] = ctx["workbench"]["feedback"]
        if limit == 0:
            assert feedback["reason_code"] == "BUDGET_EXHAUSTED"
        else:
            assert feedback["result"]["observation_id"]
            assert ctx["workbench"]["evidence_summary"]
        return [("handoff", {"receiver": GDA, "content": "Continue with known limitations."}), WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env,
        quotas={Budget.NETWORK_READ: limit},
    )
    expected = int(limit != 0)
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert list(turns) == [SCOPE, GDA]
    assert len(env.backend.calls) == expected
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used.get(Budget.NETWORK_READ, 0) == expected
        assert len(tx.observations(CASE)) == expected
        assert not ledger.reservations
        assert tx.scope(CASE).observation_targets == {"EXAMPLE"}
        assert tx.handoff_count(CASE) == 1


async def test_no_fabricated_handoff_when_initial_scope_hits_turn_bound(tmp_path, monkeypatch):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "state.db")
    defaults = AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry([
        replace(defaults.get(key), initial_limits={"llm_calls": 1})
        if key == SCOPE else defaults.get(key)
        for key in defaults.ids()
    ])

    def respond(ctx):
        assert ctx["capability"] == SCOPE
        return [READ]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env, roles=roles,
    )
    assert len(wires) == len(env.backend.calls) == 1
    assert not result.diagnosis_result
    assert result.termination["reason_code"] == "TURN_LIMIT_REACHED"
    with store.transaction(write=False) as tx:
        assert not tx.handoff_count(CASE)
        assert len(tx.observations(CASE)) == 1
        assert not tx.relations(CASE)


async def test_permission_and_command_denials_do_not_acquire_initial_evidence(
    tmp_path, monkeypatch,
):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "state.db")
    n = 0

    def respond(ctx):
        nonlocal n
        n += 1
        if n == 1:
            return [
                ("read_network", {**READ[1], "device": "PRIVATE"}),
                ("read_cli", {"device": "EXAMPLE", "command": "configure terminal",
                              "purpose": "Invalid fixture command."}),
            ]
        if n == 2:
            assert len(ctx["workbench"]["feedback"]) == 2
            [outside, unsafe] = ctx["workbench"]["feedback"]
            assert outside["outcome"] == "REJECTED" and outside["reason_code"] == "POLICY_DENIED"
            assert unsafe["outcome"] == "REJECTED" and unsafe["reason_code"] == "POLICY_DENIED"
            assert DEFAULT_CLI_SAFETY_POLICY.admit(
                platform="frr", command="configure terminal", device="EXAMPLE",
            ).reason_code == "MODE_SWITCH_OR_WRITE_DENIED"
        return [WAIT]

    policy = HostPolicy(
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset({READ_CLI, READ[1]["operation"]}),
    )
    result, _ = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env, host_policy=policy,
    )
    assert not env.backend.calls and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE) and not tx.evidence(CASE)
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0


@pytest.mark.parametrize("target", ["OTHER", "PRIVATE"])
async def test_scope_pivot_respects_live_revision_and_authority(tmp_path, monkeypatch, target):
    env = ReadEnvironment()
    env.topology = SimpleNamespace(
        lab_name="records", devices=frozenset({"EXAMPLE", "OTHER"}), device_capabilities={},
    )
    store = SQLiteDomainStore(tmp_path / "scope.db")
    calls = 0

    def respond(ctx):
        nonlocal calls
        calls += 1
        if calls == 1:
            with store.transaction(write=False) as tx:
                scope = tx.scope(CASE)
            assert scope.observation_targets == {"EXAMPLE"}
            proposal = {
                "proposed_targets": [{"device": target}], "rationale": "Compare local records.",
            }
            return [("revise_scope", proposal), ("revise_scope", proposal)]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, root=SCOPE, environment=env)
    assert not env.backend.calls
    with store.transaction(write=False) as tx:
        scope = tx.scope(CASE)
        executed = target == "OTHER"
        assert scope.revision == int(executed)
        assert scope.observation_targets == ({"EXAMPLE", "OTHER"} if executed else {"EXAMPLE"})
        [first, second] = [e for e in tx.diagnosis_events(CASE)
                           if e["kind"] == "action" and e["name"] == "revise_scope"]
        assert first["outcome"] == ("EXECUTED" if executed else "REJECTED")
        assert second["outcome"] == "REJECTED"
        meter = tx.budget(CASE, "execution")[1]
        assert meter.used.get(Budget.SCOPE_PIVOT, 0) == int(executed)


async def test_read_material_rolls_back_on_journal_failure_retaining_charge(tmp_path, monkeypatch):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "case.db")
    record = DomainTransaction.record
    n = 0

    def fail_once(tx, case_id, **event):
        if event.get("kind") == "action" and event.get("name") == "read_network":
            raise RuntimeError("store failure after remote read, before journal commit")
        return record(tx, case_id, **event)

    def respond(ctx):
        nonlocal n
        n += 1
        return [READ] if n == 1 else [WAIT]

    monkeypatch.setattr(DomainTransaction, "record", fail_once)
    with pytest.raises(RuntimeError, match="before journal commit"):
        await diagnose(store, monkeypatch, respond, root=SCOPE, environment=env)
    assert len(env.backend.calls) == 1
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert not tx.observations(CASE) and not tx.evidence(CASE) and not tx.topology(CASE).edges
        ledger = tx.budget(CASE, "execution")[1]
        assert sum(row.get(Budget.NETWORK_READ, 0) for row in ledger.reservations.values()) == 1
        assert not any(row["kind"] == "action" and row["name"] == "read_network"
                       for row in tx.diagnosis_events(CASE))
