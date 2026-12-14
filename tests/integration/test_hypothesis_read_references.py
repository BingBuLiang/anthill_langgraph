"""Versioned reads are authorized before any fake adapter invocation."""

from collections import Counter

import pytest
from test_p4_a_2_vertical_slices import RecordEnvironment, read
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose
from test_runtime_p2a import PROPOSE
from tests.fixtures.config_evidence import SAMPLE_CONFIG, archived_config

from anthill.host.resources import BudgetResource
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.frr import READ_DEVICE_CONFIG, READ_LLDP_NEIGHBORS


@pytest.mark.parametrize("role", ["gda", "hva", "background"])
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
                    "record_hypotheses",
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
            if role != "gda":
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Review this task only.",
                            "targets": refs[:1] if role == "hva" else [],
                            "references": refs[1:] if role == "hva" else refs,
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
    allowed = (mode == "exact" and role != "background") or (mode == "wrong_target" and role == "gda")
    assert len(env.adapter.calls) == int(allowed)
    with store.transaction(write=False) as tx:
        reports = [
            e
            for e in tx.diagnosis_events(CASE)
            if e["kind"] == "action" and e.get("name") in {"read_cli", "read_network_state"}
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
        assert tx.budget(CASE)[1].used.get(BudgetResource.NETWORK_READ, 0) == int(
            allowed
        )


async def test_gda_can_read_only_authorized_config_after_proposal_without_handoff(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "proposal.db")
    env = RecordEnvironment()
    class ConfigAdapter(FakeReadGateway):
        supported_operations = frozenset({READ_DEVICE_CONFIG})

        async def read(self, request):
            self.calls.append(request)
            return archived_config(store.raw_outputs(CASE), request)

    env.adapter = ConfigAdapter({})
    target = None
    turns = 0

    def respond(ctx):
        nonlocal target, turns
        turns += 1
        assert ctx["capability"] == GDA
        if turns == 1:
            return [PROPOSE]
        if turns == 2:
            [item] = ctx["workbench"]["feedback"]
            [target] = item["result"]["hypotheses"]
            return [
                ("read_network_state", {
                    "device": "EXAMPLE", "operation": READ_DEVICE_CONFIG,
                    "args": {"section": section}, "hypothesis_refs": [target],
                    "purpose": "Check the proposed cause against the offline fixture.",
                })
                for section in ("all", "bgp")
            ]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=env,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({READ_DEVICE_CONFIG}),
            allowed_config_sections=frozenset({"bgp"}),
        ),
    )
    [call] = env.adapter.calls
    assert call.args == {"section": "bgp"} and call.task_ref is None
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        [agent] = tx.instances(CASE)
        [observation] = tx.observations(CASE)
        assert observation.initiator == agent and observation.operation == READ_DEVICE_CONFIG
        events = tx.diagnosis_events(CASE)
        denied, accepted = [e for e in events if e.get("name") == "read_network_state" and e["kind"] == "action"]
        assert denied["outcome"] == "REJECTED" and denied["reason_code"] == "POLICY_DENIED"
        assert accepted["outcome"] == "EXECUTED"
        [attribution] = [e for e in events if e["kind"] == "read_attribution"]
        assert attribution["observation_id"] == observation.observation_id
        assert attribution["hypothesis_refs"] == [target]
        [record] = tx.evidence(CASE)
        assert record.fact["kind"] == "raw_cli"
        [stdout] = observation.raw_output_refs
        assert tx.raw_outputs(CASE).read_range(
            stdout.digest, stdout.captured_bytes, 0, stdout.captured_bytes,
        ).data == SAMPLE_CONFIG
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
