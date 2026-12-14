"""HVA can follow a new lead without inheriting broader device or operation authority."""

from collections import Counter
from types import SimpleNamespace

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, OfflineEnvironment, diagnose

from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.frr import READ_BGP_PEER_STATUS, READ_LLDP_NEIGHBORS
from anthill.network.gateway import GatekeepingReadGateway

PUBLIC, OTHER, UNKNOWN = "EXAMPLE", "OTHER", "UNKNOWN"


@pytest.mark.parametrize("mode", ["authorized", "denied_device", "unknown_device", "denied_operation"])
async def test_delegation_uses_persisted_actual_read_authority(mode, tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "state.db")
    capabilities = containerlab_capabilities()
    reads = FakeReadGateway({
        (OTHER, READ_LLDP_NEIGHBORS): {
            "device": OTHER, "completeness": "COMPLETE",
            "config_epoch": "fixture:config", "state_epoch": "fixture:state",
            "adjacencies": [{
                "local_device": OTHER, "local_interface": "second",
                "remote_device": PUBLIC, "remote_interface": "first",
            }],
        },
    })
    class Network(OfflineEnvironment):
        topology = SimpleNamespace(
            lab_name="records", devices=frozenset({PUBLIC, OTHER}), device_capabilities={},
        )
        snapshot = SimpleNamespace(config_epoch="fixture:config", state_epoch="fixture:state")

        def gateway(self, **settings):
            return GatekeepingReadGateway(reads, **settings)

    turns = Counter()
    identities = {}
    target = UNKNOWN if mode == "unknown_device" else OTHER
    operation = READ_BGP_PEER_STATUS if mode == "denied_operation" else READ_LLDP_NEIGHBORS

    def respond(context):
        role = context["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                return [("request", {
                    "receiver": HVA, "content": "Check the record for EXAMPLE.",
                }), WAIT]
            if n == 2:
                [report] = [event["message"] for event in context["events"] if "message" in event]
                assert report["sender"] == identities["worker"]
                assert report["request_id"] == identities["request"]
            return [WAIT]
        assert role == HVA
        if n == 1:
            [request] = context["inbound"]
            identities.update(worker=context["instance_handle"], request=request)
            return [("read_network_state", {
                "device": target, "operation": operation,
                "purpose": "Review the inert live-role fixture.",
            })]
        [read] = context["workbench"]["feedback"]
        assert read["outcome"] == ("EXECUTED" if mode == "authorized" else "REJECTED")
        if mode != "authorized":
            assert read["reason_code"] == "POLICY_DENIED"
        return [("report", {"request_id": identities["request"],
                            "content": "Investigation outcome, not a formal causal evaluation."}),
                WAIT]

    readable = {PUBLIC} if mode == "denied_device" else {PUBLIC, OTHER}
    result, _ = await diagnose(
        store, monkeypatch, respond, environment=Network(), capabilities=capabilities,
        host_policy=HostPolicy(readable_devices=frozenset(readable),
                               allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
                               denied_operations=frozenset({READ_BGP_PEER_STATUS})),
    )
    assert result.status is CaseStatus.STOPPED
    dispatched = [(request.device, request.operation) for request in reads.calls]
    assert dispatched == ([(OTHER, READ_LLDP_NEIGHBORS)] if mode == "authorized" else [])
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        task = tx.get(CASE).task
        assert PUBLIC in task.scope_seeds
        assert OTHER not in task.scope_seeds and UNKNOWN not in task.scope_seeds
        assert task.can_read(OTHER) is (mode != "denied_device")
        assert not task.can_read(UNKNOWN)
        assert READ_BGP_PEER_STATUS not in task.allowed_operations
        assert READ_BGP_PEER_STATUS in task.denied_operations
        _, ledger = tx.budget(CASE)
        assert ledger.used.get(BudgetResource.NETWORK_READ, 0) == int(mode == "authorized")
        if mode == "authorized":
            [observation] = tx.observations(CASE)
            assert observation.device == OTHER
            assert observation.initiator == identities["worker"]
            assert observation.task_ref == identities["request"]
        else:
            assert not tx.observations(CASE)
