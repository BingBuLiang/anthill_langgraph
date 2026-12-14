"""Production startup uses no forced probes or synthetic handoffs under constraints."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose, feedback_from_wire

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
        if turns[capability] > 2:
            return [WAIT]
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
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.NETWORK_READ, 0) == expected
        assert len(tx.observations(CASE)) == expected
        assert not ledger.reservations
        task = tx.get(CASE).task
        assert task.readable_devices == {"EXAMPLE"}
        assert all(task.can_read(row.request.device) for row in tx.observations(CASE))
        assert tx.handoff_count(CASE) == 1


async def test_no_fabricated_handoff_when_case_call_budget_expires(tmp_path, monkeypatch):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "state.db")
    def respond(ctx):
        assert ctx["capability"] == SCOPE
        return [READ]

    result, wires = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env,
        quotas={Budget.LLM_CALL: 1, Budget.NETWORK_READ: 1},
    )
    assert len(wires) == len(env.backend.calls) == 1
    assert "handoff" not in wires[0]
    assert not result.diagnosis_result
    assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
    with store.transaction(write=False) as tx:
        assert not tx.handoff_count(CASE)
        assert len(tx.observations(CASE)) == 1 and not tx.relations(CASE)
        [blocked] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "handoff_blocked"]
        assert blocked["attempts_left"] == 3 and blocked["reason_code"] == "BUDGET_EXHAUSTED"
        assert tx.budget(CASE)[1].used[Budget.LLM_CALL] == 1


async def test_permission_and_command_denials_do_not_acquire_initial_evidence(
    tmp_path, monkeypatch,
):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "state.db")
    submitted = []

    def respond(ctx):
        n = len(submitted)
        if n == 1:
            return [
                ("read_network_state", {**READ[1], "device": "PRIVATE"}),
                ("read_cli", {"device": "EXAMPLE", "command": "configure terminal",
                              "purpose": "Invalid fixture command."}),
            ]
        if n == 2:
            [outside, unsafe] = feedback_from_wire(ctx, submitted[-1])
            assert outside["outcome"] == "REJECTED" and outside["reason_code"] == "POLICY_DENIED"
            assert "allowed_commands" not in str(outside)
            assert unsafe["outcome"] == "REJECTED" and unsafe["reason_code"] == "MODE_SWITCH_OR_WRITE_DENIED"
            [issue] = unsafe["detail"]
            assert issue["device"] == "EXAMPLE" and issue["code"] == unsafe["reason_code"]
            decision = DEFAULT_CLI_SAFETY_POLICY.admit(
                platform="frr", command="configure terminal", device="EXAMPLE",
            )
            assert not decision.admitted and decision.reason_code == issue["code"]
            assert issue["reason"] and "configure terminal" not in issue["allowed_commands"]
        return [WAIT]

    policy = HostPolicy(
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset({READ_CLI, READ[1]["operation"]}),
    )
    result, _ = await diagnose(
        store, monkeypatch, respond, root=SCOPE, environment=env, host_policy=policy, submitted=submitted,
    )
    assert len(submitted) == 5
    assert not env.backend.calls and result.termination["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE) and not tx.evidence(CASE)
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0


async def test_read_material_rolls_back_on_journal_failure_retaining_charge(tmp_path, monkeypatch):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "case.db")
    record = DomainTransaction.record
    n = 0

    def fail_once(tx, case_id, **event):
        if event.get("kind") == "action" and event.get("name") == "read_network_state":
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
        ledger = tx.budget(CASE)[1]
        assert sum(row.get(Budget.NETWORK_READ, 0) for row in ledger.reservations.values()) == 1
        assert not any(row["kind"] == "action" and row["name"] == "read_network_state"
                       for row in tx.diagnosis_events(CASE))
