"""Nested native requests spend one Case ledger, not nested assignment wallets."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, OfflineEnvironment, diagnose

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.host.resources import BudgetResource as Budget
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation
from anthill.host.budget import BudgetLedger
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.gateway import GatekeepingReadGateway

SCOPE = "diagnosis.scoping"
DEVICE = "EXAMPLE"
READ = ("read_network", {"device": DEVICE, "operation": READ_LLDP_NEIGHBORS,
                         "purpose": "Inspect the local fixture.",
                         "refresh_reason": "Measure each independent charge."})


class ReadEnvironment(OfflineEnvironment):
    def __init__(self):
        self.backend = FakeReadGateway({
            (DEVICE, READ_LLDP_NEIGHBORS): {
                "device": DEVICE, "completeness": "COMPLETE", "adjacencies": [{
                    "local_device": DEVICE, "local_interface": "first",
                    "remote_device": "PAPER", "remote_interface": "second",
                }],
            },
        })

    def gateway(self, **kwargs):
        return GatekeepingReadGateway(
            self.backend, cli_policy=DEFAULT_CLI_SAFETY_POLICY, device_platforms={DEVICE: "frr"},
            **kwargs,
        )


def delegate(receiver, content="Review the records."):
    return "request", {"receiver": receiver, "content": content}


def reported(context):
    return any(item.get("message", {}).get("primitive") == "REPORT"
               for item in context["events"])


@pytest.mark.parametrize("read_cap,evidence_cap", [(None, None), (1, 4), (0, 4)])
async def test_nested_resources_conserve_case_reads_and_accesses(
    tmp_path, monkeypatch, read_cap, evidence_cap,
):
    store = SQLiteDomainStore(tmp_path / "state.db")
    env = ReadEnvironment()
    turns = Counter()

    def respond(ctx):
        capability = ctx["capability"]
        turns[capability] += 1
        if capability == SCOPE:
            if turns[capability] == 1:
                return [READ, READ]
            return [("report", {"request_id": ctx["inbound"][0], "content": "Local review complete."}), WAIT]
        if capability == HVA:
            if turns[capability] == 1:
                return [delegate(SCOPE), WAIT]
            if reported(ctx):
                return [("report", {"request_id": ctx["inbound"][0], "content": "Nested review closed."}), WAIT]
        elif turns[capability] == 1:
            return [delegate(HVA), WAIT]
        return [WAIT]

    result, wires = await diagnose(
        store, monkeypatch, respond, environment=env, quotas={
            Budget.NETWORK_READ: read_cap, Budget.EVIDENCE_ACCESS: evidence_cap,
        },
    )
    expected = 2 if read_cap is None else read_cap
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert len(env.backend.calls) == expected
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        _, ledger = tx.budget(CASE)
        assert ledger.limits[Budget.NETWORK_READ] == read_cap
        assert ledger.limits[Budget.EVIDENCE_ACCESS] == evidence_cap
        assert ledger.used.get(Budget.NETWORK_READ, 0) == expected
        assert ledger.used[Budget.LLM_CALL] >= len(wires)
        assert sum(row.get(Budget.NETWORK_READ, 0) for row in ledger.completed.values()) == expected
        assert not ledger.reservations and not tx.relations(CASE)
        rows = tx.instances(CASE)
        observations = tx.observations(CASE)
        assert len(observations) == expected
        assert all(rows[row.initiator]["capability"] == SCOPE for row in observations)
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e["kind"] == "action" and e["name"] == "read_network"]
        assert [a["outcome"] for a in actions] == (
            ["EXECUTED"] * expected + ["REJECTED"] * (2 - expected)
        )
        assert all(e["reason_code"] == "BUDGET_EXHAUSTED"
                   for e in actions if e["outcome"] == "REJECTED")
        assert [e["outcome"] for e in events if e["kind"] == "closed"] == ["REPORTED"] * 2


async def test_two_callers_reuse_scoping_and_all_three_spend_only_case_costs(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "collaboration.db")
    env = ReadEnvironment()
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if n == 1 or (role == SCOPE and n == 3):
            return [READ]
        if role == SCOPE:
            [ref] = ctx["inbound"]
            return [("report", {"request_id": ref, "content": "Checked the fixture."}), WAIT]
        if n == 2:
            return [delegate(SCOPE), WAIT]
        if role == GDA and n == 5:
            assert [e["system"]["kind"] for e in ctx["events"]] == ["quiescence"]
            return [WAIT]
        assert reported(ctx)
        if role == GDA:
            return [delegate(HVA), WAIT] if n == 3 else [WAIT]
        [ref] = ctx["inbound"]
        return [("report", {"request_id": ref, "content": "No causal conclusion."}), WAIT]

    result, wires = await diagnose(
        store, monkeypatch, respond, environment=env, quotas={Budget.NETWORK_READ: 4},
    )
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert turns == {GDA: 5, HVA: 3, SCOPE: 4}
    assert len(env.backend.calls) == 4
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        roles = tx.instances(CASE)
        assert len(roles) == 3 and not tx.relations(CASE)
        spend = Counter(roles[row.initiator]["capability"] for row in tx.observations(CASE))
        assert spend == {GDA: 1, HVA: 1, SCOPE: 2}
        _, budget = tx.budget(CASE)
        assert budget.used[Budget.NETWORK_READ] == 4 and not budget.reservations
        assert budget.used[Budget.LLM_CALL] == len(wires)
        assert budget.used[Budget.LLM_TOKEN] == 25 * len(wires)
        closed = [e["outcome"] for e in tx.diagnosis_events(CASE) if e["kind"] == "closed"]
        assert closed == ["REPORTED"] * 3


@pytest.mark.parametrize("case_limit,upper", [
    (None, 10), (None, 20), (20, 10), (20, 20), (0, 10),
])
def test_case_budget_hold_and_idempotent_settlement_survive_reopen(tmp_path, case_limit, upper):
    path = tmp_path / "quota.db"
    store = SQLiteDomainStore(path)
    frozen = CaseRecord(case_id=CASE, task=TaskContract(
        question="Check the local record.", goal=DiagnosisGoal.single_symptom("Entry missing."),
        readable_devices=frozenset({DEVICE}), allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
    ))
    read, missing = Budget.NETWORK_READ, Budget.EVIDENCE_ACCESS
    operation = "real-operation"
    with store.transaction() as tx:
        tx.create(frozen)
        tx.create_budget(CASE, BudgetLedger({read: case_limit}))
    with SQLiteDomainStore(path).transaction() as tx:
        revision, meter = tx.budget(CASE)
        assert meter.limits == {read: case_limit}
        assert missing not in meter.limits and meter.remaining(missing) == 0
        with pytest.raises(BudgetExceeded):
            meter.reserve("missing-resource", {missing: 1})
        if case_limit == 0:
            with pytest.raises(BudgetExceeded):
                meter.reserve(operation, {read: upper})
            assert not meter.reservations and not meter.used
            return
        if case_limit is not None:
            with pytest.raises(BudgetExceeded):
                meter.reserve("beyond-cap", {read: case_limit + 1})
        meter.reserve(operation, {read: upper})
        meter.reserve(operation, {read: upper})
        tx.replace_budget(CASE, meter, expected_revision=revision)
    with SQLiteDomainStore(path).transaction() as tx:
        revision, meter = tx.budget(CASE)
        assert meter.reservations == meter.planned == {operation: {read: upper}}
        assert meter.remaining(read) == (None if case_limit is None else case_limit - upper)
        with pytest.raises(ContractViolation):
            meter.commit(operation, {read: upper + 1})
        meter.commit(operation, {read: 1})
        meter.commit(operation, {read: 1})
        tx.replace_budget(CASE, meter, expected_revision=revision)
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        _, meter = tx.budget(CASE)
        assert meter.completed == {operation: {read: 1}}
        assert meter.used == {read: 1} and not meter.reservations
        assert meter.remaining(read) == (None if case_limit is None else case_limit - 1)
