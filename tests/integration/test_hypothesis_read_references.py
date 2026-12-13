"""Versioned reads are authorized before any fake adapter invocation."""

from collections import Counter

import pytest
from test_p4_a_2_vertical_slices import RecordEnvironment, read
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS


@pytest.mark.parametrize("role", ["gda", "hva"])
@pytest.mark.parametrize("kind", ["structured", "cli"])
@pytest.mark.parametrize("mode", ["exact", "unknown", "stale", "wrong_target"])
async def test_read_binding_is_authorized_against_the_actual_actor_and_wire(
    tmp_path, monkeypatch, role, kind, mode
):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    env = RecordEnvironment()
    counts = Counter()
    refs = []

    def read_turn():
        target = refs[0]
        if mode == "unknown":
            target = "hyp:another-case@1"
        elif mode == "stale":
            target = f"{target.rsplit('@', 1)[0]}@999"
        elif mode == "wrong_target":
            target = refs[1]
        return read(role=kind, hypothesis=target)

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        if cap == HVA:
            return [read_turn(), WAIT] if n == 1 else [WAIT]
        assert cap == GDA
        if n == 1:
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A state changed.",
                                "rationale": "Review one record.",
                                "fault_targets": ["EXAMPLE"],
                            },
                            {
                                "mechanism": "Another state changed.",
                                "rationale": "Review a separate record.",
                                "fault_targets": ["EXAMPLE"],
                            },
                        ]
                    },
                )
            ]
        if n == 2:
            refs.extend(ctx["workbench"]["feedback"][0]["result"]["hypotheses"])
            if role == "hva":
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Review this task only.",
                            "references": refs[:1],
                        },
                    ),
                    WAIT,
                ]
            return [read_turn(), WAIT]
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        environment=env,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({READ_LLDP_NEIGHBORS, "READ_CLI"}),
        ),
    )
    allowed = mode == "exact" or mode == "wrong_target" and role == "gda"
    assert len(env.adapter.calls) == int(allowed)
    with store.transaction(write=False) as tx:
        reports = [
            e
            for e in tx.diagnosis_events(CASE)
            if e["kind"] == "action" and e.get("name") in {"read_cli", "read_network"}
        ]
        [event] = reports
        if allowed:
            assert event["outcome"] == "EXECUTED", event
            [attribution] = [
                e for e in tx.diagnosis_events(CASE) if e["kind"] == "read_attribution"
            ]
            assert attribution["observation_id"] == event["result"]["observation_id"]
            assert attribution["hypothesis_refs"] == [refs[int(mode == "wrong_target")]]
        else:
            assert event["outcome"] == "REJECTED", event
        assert tx.budget(CASE, "execution")[1].used.get(BudgetResource.NETWORK_READ, 0) == int(
            allowed
        )
