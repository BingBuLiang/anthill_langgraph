"""P3.0: genuine metered reads and evidence queries cross the retired count caps."""

import json
from dataclasses import replace

import pytest
import test_runtime_p01 as runtime

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from gda_fixtures import sdk_feedback
from native_tool_fixture import scoping_handoff
from test_r1_multihop_integration import _environment, _observe

READ = BudgetResource.NETWORK_READ
ACCESS = BudgetResource.EVIDENCE_ACCESS
CALL = BudgetResource.LLM_CALL
DEVICES = tuple(f"EDGE_{index:02}" for index in range(26))
KEYS = ("recorded link profile", "recorded peer profile", "recorded forwarding profile")


@pytest.mark.parametrize("profile", ["defaults", "case_caps", "role_caps"])
async def test_p30_real_resource_crossing(tmp_path, monkeypatch, profile):
    """Assertions come from the actual SDK, calls at the gateway and SQLite counts."""
    caps = {READ: 24, ACCESS: 64} if profile == "case_caps" else {}
    role_caps = {"max_reads": 4, "max_accesses": 8} if profile == "role_caps" else {}
    physical = []
    env = _environment({
        device: "\n".join(f"{key} on synthetic attachment {device}." for key in KEYS) + "\n"
        for device in DEVICES
    })

    class RecordReplay(type(env.client)):
        async def request(self, path, payload=None):
            if payload and "device_name" in payload:
                physical.append(payload["device_name"])
            return await super().request(path, payload)

    env = replace(env, client=RecordReplay())
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)

    def application(**kwargs):
        # The common test runner normally installs small synthetic Case budgets.
        # Keep the real constructor defaults except for the explicit Case caps.
        kwargs.pop("quotas")
        if caps:
            kwargs["quotas"] = caps
        return VerificationCaseApplication(**kwargs)

    monkeypatch.setattr(runtime, "VerificationCaseApplication", application)
    wire = []
    feedback = []
    previous_observation = None
    endpoint = {"defaults": 27, "case_caps": 26, "role_caps": 6}[profile]

    def provider(request):
        nonlocal previous_observation
        assert request.url.host == "fixture.invalid"
        raw = json.loads(request.content)
        if "tools" not in raw:
            return runtime.completion(content={
                "goal": {"symptoms": [{
                    "symptom_id": "s1", "description": "Compare the attachment profiles.",
                    "object_hints": [DEVICES[0]],
                }]},
                "seed_hints": [DEVICES[0]],
            })
        messages = raw["messages"]
        assert messages[0]["content"].startswith("# Scoping Agent")
        current = json.loads(messages[-1]["content"])
        wire.append(current)
        turn = len(wire)
        assert turn <= endpoint and current.get("phase") != "RETURN_ONLY"
        names = {item["function"]["name"] for item in raw["tools"]}
        latest = sdk_feedback(messages)
        feedback.extend(latest.values())
        if turn == endpoint:
            return runtime.tools_reply("handoff", scoping_handoff(
                ("Remote terminal attachment", "These local captures do not prove the end-to-end dependency."),
            ))
        actions = [_observe(DEVICES[turn - 1])]
        if turn > 1 and "look" in names:
            [previous] = [
                row["observation_id"] for row in current["context_pack"]["observation_summary"]
                if row["device"] == DEVICES[turn - 2]
            ]
            assert previous != previous_observation
            previous_observation = previous
            actions += [
                ("look", {"request": {
                    "operation": "search", "observation_ids": [previous], "stream": "stdout", "query": key,
                }})
                for key in KEYS
            ]
        return runtime.tools_reply(*actions[0], *actions[1:])

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=DEVICES, operations={READ_CLI},
        first_action_batch=True, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=30, case_reserve=(), **role_caps),
    )
    assert len(wire) == endpoint, result.termination
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        observations = tx.observations(result.case_id)
        [execution] = tx.scoping_results(result.case_id)
    expected_reads = {"defaults": 26, "case_caps": 24, "role_caps": 4}[profile]
    expected_accesses = {"defaults": 101, "case_caps": 64, "role_caps": 8}[profile]
    assert physical == list(DEVICES[:expected_reads])
    assert {observation.device for observation in observations} == set(physical)
    assert len(observations) == expected_reads == execution.physical_reads == ledger.used[READ]
    assert expected_accesses == execution.evidence_accesses == ledger.used[ACCESS]
    assert ledger.limits[CALL] == 36 and ledger.used[CALL] <= 36 and not ledger.reservations
    assert ledger.limits.get(READ) == caps.get(READ) and ledger.limits.get(ACCESS) == caps.get(ACCESS)
    assert execution.local_payload.handoff_readiness == "PARTIAL" and not execution.communication_ref
    metered = [row for row in runtime.events(result, "evidence_access")
               if row.get("usage", {}).get(ACCESS.value) == 1]
    assert len(metered) == expected_accesses
    searches = [row for row in metered if row["operation"] == "search"]
    assert searches and len({row["parameters_sha256"] for row in searches}) == len(searches)
    assert all(row["backend_executed"] and row["status"] == "OK" and row["scanned_range"] for row in searches)
    if profile == "defaults":
        # Explicit caller queries, not automatic output materialization, cross 64.
        assert len(searches) == 75
        assert len([row for row in metered if row["operation"] == "restore"]) == 26
        assert wire[0]["remaining_resources"][READ.value] is None
        assert wire[0]["remaining_resources"][ACCESS.value] is None
    else:
        expected_denial = (
            "NETWORK_READ_BUDGET_EXHAUSTED" if profile == "case_caps" else "SCOPING_NETWORK_READ_LIMIT"
        )
        assert expected_denial in {(item.get("feedback") or item).get("code") for item in feedback}
        assert any(item.get("code") == "SKIPPED_BUDGET_EXHAUSTED" and item["resource"] == ACCESS.value
                   for item in feedback)
        assert len(searches) == (47 if profile == "case_caps" else 5)
