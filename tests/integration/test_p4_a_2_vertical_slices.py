"""Offline read policy and resource authority through the production Case."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, WAIT, OfflineEnvironment, diagnose

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.cli_policy import CommandSafetyPolicy
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.network.gateway import GatekeepingReadGateway


class RecordEnvironment(OfflineEnvironment):
    def __init__(self):
        self.adapter = FakeReadGateway(
            {
                ("EXAMPLE", READ_LLDP_NEIGHBORS): {
                    "config_epoch": self.snapshot.config_epoch,
                    "state_epoch": self.snapshot.state_epoch,
                    "device": "EXAMPLE",
                    "completeness": "COMPLETE",
                    "adjacencies": [
                        {
                            "local_device": "EXAMPLE",
                            "local_interface": "first",
                            "remote_device": "PAPER",
                            "remote_interface": "second",
                        }
                    ],
                },
            }
        )

    def gateway(self, **settings):
        return GatekeepingReadGateway(
            self.adapter,
            device_platforms={"EXAMPLE": "frr"},
            cli_policy=CommandSafetyPolicy(),
            **settings,
        )


def read(*, role="structured", device="EXAMPLE", hypothesis=None):
    args = {"device": device, "purpose": "Review this fixture."}
    if hypothesis is not None:
        args["hypothesis_refs"] = [hypothesis]
    if role == "cli":
        return "read_cli", args | {"command": "show version"}
    return "read_network_state", args | {"operation": READ_LLDP_NEIGHBORS}


@pytest.mark.parametrize(
    ("limit", "operation", "error"),
    [
        (0, "structured", "BUDGET_EXHAUSTED"),
        (1, "cli", "POLICY_DENIED"),
    ],
)
async def test_denied_or_exhausted_read_does_not_fabricate_evidence(
    tmp_path, monkeypatch, limit, operation, error
):
    store = SQLiteDomainStore(tmp_path / "read.db")
    env = RecordEnvironment()
    counts = Counter()

    def respond(ctx):
        counts[GDA] += 1
        if counts[GDA] == 1:
            return [read(role=operation)]
        if counts[GDA] == 2:
            [item] = ctx["projection"]["feedback"]
            assert item["reason_code"] == error, item
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "No source was acquired."})]
        [item] = ctx["projection"]["feedback"]
        return [("finish", {"note": "No evidence.", "results": [item["result"]]})]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        environment=env,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
            denied_operations=frozenset({"READ_CLI"}),
        ),
        quotas={BudgetResource.NETWORK_READ: limit},
    )
    assert result.status == CaseStatus.ABSTAINED and not env.adapter.calls
    with store.transaction(write=False) as tx:
        assert not tx.observations(CASE) and not tx.spans(CASE)
        assert not tx.budget(CASE)[1].used.get(BudgetResource.NETWORK_READ)


async def test_duplicate_current_structured_query_reuses_authorized_observation(
    tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "reuse.db")
    env = RecordEnvironment()
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns <= 2:
            return [read()]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, environment=env)
    assert len(env.adapter.calls) == 1
    with store.transaction(write=False) as tx:
        reads = [
            e
            for e in tx.diagnosis_events(CASE)
            if e.get("name") == "read_network_state" and e["kind"] == "action"
        ]
        assert len(reads) == 2 and all(e["outcome"] == "EXECUTED" for e in reads)
        assert reads[0]["result"]["observation_id"] == reads[1]["result"]["observation_id"]
        assert reads[1]["result"]["reused"] is True
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
