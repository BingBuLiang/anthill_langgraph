"""Scoping repeats legitimate observations without bypassing physical-read accounting."""

from types import SimpleNamespace

import pytest

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.gateway import GatekeepingReadGateway

from test_runtime_evaluation import CASE, WAIT, OfflineEnvironment, diagnose

DEVICE = "EXAMPLE"


@pytest.mark.parametrize("refresh", [False, True], ids=["reuse", "refresh-within-budget"])
async def test_scoping_read_reuse_and_physical_budget_follow_native_runtime(refresh, tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scoping.sqlite")
    capabilities = containerlab_capabilities()
    key = BudgetResource.NETWORK_READ
    physical = 2 if refresh else 1
    reads = FakeReadGateway({
        (DEVICE, READ_LLDP_NEIGHBORS): {
            "device": DEVICE, "completeness": "COMPLETE",
            "config_epoch": "fixture:config", "state_epoch": "fixture:state",
            "adjacencies": [{
                "local_device": DEVICE, "local_interface": "first",
                "remote_device": "PAPER", "remote_interface": "second",
            }],
        },
    })

    class Network(OfflineEnvironment):
        snapshot = SimpleNamespace(config_epoch="fixture:config", state_epoch="fixture:state")

        def gateway(self, **settings):
            return GatekeepingReadGateway(reads, **settings)

    wires, observations = [], []
    turn = 0

    def observe(force=False):
        return "read_network_state", {
            "device": DEVICE, "operation": READ_LLDP_NEIGHBORS,
            "purpose": "Inspect the persisted records.",
            **({"refresh_reason": "Independently recheck the current record."} if force else {}),
        }

    def respond(context):
        nonlocal turn
        turn += 1
        feedback = context["workbench"]["feedback"]
        assert context["capability"] == "diagnosis.scoping"
        if turn == 1:
            [fields] = [tool["function"]["parameters"]["properties"] for tool in wires[-1]["tools"]
                        if tool["function"]["name"] == "read_network_state"]
            assert fields["operation"]["enum"] == [READ_LLDP_NEIGHBORS]
            assert "refresh_reason" in fields and "hypothesis_refs" not in fields
            return [observe()]
        if turn in (2, 3, 4):
            [event] = feedback
            assert event["outcome"] == "EXECUTED", (turn, event)
            observations.append(event["result"]["observation_id"])
            if turn == 2:
                return [observe(refresh)]
            if turn == 3:
                assert event["result"]["reused"] is (not refresh)
                return [observe()]
            assert event["result"]["reused"]
            return [observe(True)]
        if turn == 5:
            [denied] = feedback
            assert denied["outcome"] == "REJECTED"
            assert denied["reason_code"] == "BUDGET_EXHAUSTED"
        return [WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, environment=Network(), capabilities=capabilities, submitted=wires,
        root="diagnosis.scoping", quotas={key: physical, BudgetResource.LLM_CALL: 10},
        host_policy=HostPolicy(readable_devices=frozenset({DEVICE}),
                               allowed_operations=frozenset({READ_LLDP_NEIGHBORS})),
    )
    assert result.status is CaseStatus.STOPPED
    assert result.termination["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    assert turn == 7
    assert len(reads.calls) == physical
    assert len(set(observations)) == physical
    assert observations[-1] == observations[-2]
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[key] == physical and ledger.available(key) == 0
        assert {row.observation_id for row in tx.observations(CASE)} == set(observations)
