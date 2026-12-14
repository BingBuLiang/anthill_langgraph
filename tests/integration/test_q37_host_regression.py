"""Offline Host regression from Q37 SDK calls and the recorded CLI admission receipts."""

import json
from collections import Counter
from pathlib import Path

import pytest
from test_runtime_evaluation import CASE, FACT, GDA, HVA, INSPECT, WAIT
from test_runtime_evaluation import append_observation, diagnose, proposal

from anthill.case.records import CaseStatus
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.budget import DEFAULT_QUOTAS
from anthill.host.history import delivered_messages
from anthill.host.policy import HostPolicy
from anthill.host.report_authority import formal_reports
from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.reads import READ_CLI

TRACE = json.loads((Path(__file__).parents[1] / "fixtures" / "q37_host_turns.json").read_text())
DEVICE = TRACE["calls"]["45"][0][1]["device"]
ALLOWED = TRACE["denial_catalog"][0]


def hypothesis(device):
    return ("record_hypotheses", {"hypotheses": [{
        "mechanism": "A closed state prevents the operation.",
        "rationale": "Check the current state.", "fault_targets": [device],
    }]})


def review(verdict, refs=()):
    return ("report", {"reviews": [{
        "coverage": "FULL_MECHANISM" if verdict == "SUPPORTED" else "PARTIAL",
        "verdict": verdict, "references": list(refs),
        "reason": "State checked independently; the report is limited to the available evidence.",
    }]})


class CatalogReplay:
    def __init__(self):
        self.commands = []

    async def request(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("/get_devices_list"):
            body = {"status": "success", "question_id": 37, "device_count": 1, "devices": [DEVICE]}
        else:
            command = payload["command"]
            self.commands.append(command)
            assert command == ALLOWED, "Denied CLI must not reach the capture adapter"
            body = {"status": "success", "command_executed": command, "device_name": DEVICE,
                    "result": "Neighbor 192.0.2.10 state Up."}
        return HTTPReply(200, json.dumps(body).encode())


@pytest.mark.parametrize("new_read", ["none", "before_offer", "during_offer"])
async def test_q37_denial_batches_offer_report_and_no_idle_invocation(
    tmp_path, monkeypatch, new_read,
):
    store = SQLiteDomainStore(tmp_path / "q37-cli.db")
    replay = CatalogReplay()
    counts, menus = Counter(), []
    assignments = []
    first_batches = (
        ["45", "46", None, "45", "46", "47"] if new_read == "before_offer" else ["45", "46", "47"]
    )
    lawful_read = ("read_cli", {"device": DEVICE, "command": ALLOWED, "purpose": "Check state"})

    def respond(ctx):
        actor = ctx["capability"]
        counts[actor] += 1
        n = counts[actor]
        feedback = ctx["workbench"]["feedback"]
        if actor == GDA:
            if n == 1:
                return [hypothesis(DEVICE)]
            if n == 2:
                targets = feedback[0]["result"]["hypotheses"]
                assignments.extend(targets)
                return [("request", {"content": "Verify the current target.", "targets": targets}), WAIT]
            if n in (3, 4):
                [report] = [e["message"] for e in ctx["events"] if e["message"]["primitive"] == "REPORT"]
                assert report["reviews"][0]["verdict"] == "UNDETERMINED"
                with store.transaction(write=False) as tx:
                    assert tx.instances(CASE)[HVA]["status"] == "SUSPENDED"
                if n == 3:
                    # A new message wakes the same durable HVA instance.
                    return [("request", {"content": "Review the target once more.",
                                         "targets": assignments}), WAIT]
            return [WAIT]
        assert actor == HVA and ctx["inbound"], "Historical Call 69 must not recur"
        if n == 1:
            assert ctx["events"][0]["message"]["primitive"] == "REQUEST"
            return [("list_commands", {"device": DEVICE})]
        n -= 1  # Calls 45–47 were after the assignment was delivered.
        if n <= len(first_batches):
            assert "report_opportunity" not in ctx
            if first_batches[n - 1] is None:
                return [lawful_read]
            return [(name, {**args, "purpose": f"Check state; round {n}"})
                    for name, args in TRACE["calls"][first_batches[n - 1]]]
        if n == len(first_batches) + 1:
            assert {"report", "read_cli"} <= menus[-1]
            offer = ctx["report_opportunity"]
            assert offer["reason_code"] == "REPEATED_COMMAND_DENIAL"
            assert "not network evidence" in offer["guidance"]
            repetition = ctx["repetition_feedback"]
            assert repetition["kind"] == "REPEATED_TOOL_BATCH"
            assert all(row["reason_code"] == "COMMAND_FAMILY_DENIED"
                       and not row["new_material"] for row in repetition["actions"])
            if new_read == "during_offer":
                return [lawful_read, review("UNDETERMINED")]
        else:
            assert n == len(first_batches) + 2 and ctx["events"][0]["message"]["primitive"] == "REQUEST"
            assert "read_cli" in menus[-1] and "report_opportunity" not in ctx
        return [review("UNDETERMINED")]

    await diagnose(
        store, monkeypatch, respond, menus=menus,
        environment=CTBenchEnvironment(replay, 37, {DEVICE: tuple(TRACE["denial_catalog"])}),
        question=f"Destination 192.0.2.10 is unreachable from {DEVICE}.",
        capabilities=CapabilityRegistry(()),
        host_policy=HostPolicy(readable_devices={DEVICE}, allowed_operations={READ_CLI}),
        quotas={**DEFAULT_QUOTAS, Budget.LLM_CALL: 30},
    )
    assert counts[HVA] == len(first_batches) + 3
    assert replay.commands == ([ALLOWED] if new_read != "none" else [])
    with store.transaction(write=False) as tx:
        [first, second] = formal_reports(tx, CASE)
        assert first["request_id"] != second["request_id"]
        actions = tx.diagnosis_events(CASE)
        rejections = [e for e in actions if e.get("reason_code") == "COMMAND_FAMILY_DENIED"]
        assert len(rejections) == 2 * (len(first_batches) - (new_read == "before_offer"))
        assert all("observation_id" not in e["result"] for e in rejections)
        assert len(tx.observations(CASE)) == int(new_read != "none")


@pytest.mark.parametrize("scenario", ["supported", "provisional", "hard_tokens"])
async def test_q37_last_report_reaches_gda_and_two_slots_preserve_admission(
    tmp_path, monkeypatch, scenario,
):
    store = SQLiteDomainStore(tmp_path / "q37-close.db")
    turns, menus = Counter(), []
    target, report_id = [], []

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        feedback = ctx["workbench"]["feedback"]
        if actor == HVA:
            assert ctx["inbound"]
            if n == 1:
                return [INSPECT]
            assert n == 2 and menus[-1] == {"report"}
            assert ctx["report_opportunity"]["reason_code"] == "CASE_CLOSING_RESERVE"
            verdict = "PROVISIONAL" if scenario == "provisional" else "SUPPORTED"
            return [review(verdict, [FACT])]
        if n == 1:
            append_observation(store)
            return [hypothesis("EXAMPLE"), INSPECT]
        if n == 2:
            target.extend(feedback[0]["result"]["hypotheses"])
            return [("request", {"content": "Independently review the target.", "targets": target}), WAIT]
        assert menus[-1] == {"save_diagnosis", "finish"}
        assert ctx["closing_budget"]["calls_remaining"] == 5 - n
        if n == 3:
            [report] = [e["message"] for e in ctx["events"] if e["message"]["primitive"] == "REPORT"]
            report_id.append(report["message_id"])
            # Even an out-of-menu model call is rejected before tool execution.
            return [WAIT, proposal(target[0], report_id)]
        assert n == 4 and feedback[0]["reason_code"] == "CLOSING_ACTION_REQUIRED"
        save = feedback[1]
        if scenario == "provisional":
            assert save["reason_code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
            return [("finish", {"results": ["result:nonexistent"]})]
        assert save["status"] == "SAVED"
        return [("finish", {"results": [save["result"]]})]

    ledger = {**DEFAULT_QUOTAS, Budget.LLM_CALL: 6, Budget.LLM_REGULAR_CALL: 6}
    if scenario == "hard_tokens":
        ledger[Budget.LLM_TOKEN] = 8192 + 4 * 25  # Last slot cannot reserve the hard token bound.
    result, wires = await diagnose(store, monkeypatch, respond, menus=menus, quotas=ledger)
    assert turns[HVA] == 2
    with store.transaction(write=False) as tx:
        assert report_id[0] in dict(delivered_messages(tx, CASE, GDA))
        used = tx.budget(CASE)[1].used
        assert used[Budget.LLM_CALL] == used[Budget.LLM_REGULAR_CALL] == len(wires)
        assert used[Budget.LLM_TOKEN] == 25 * len(wires)
        if scenario == "hard_tokens":
            assert len(wires) == 5 and result.status == CaseStatus.STOPPED
        elif scenario == "provisional":
            assert len(wires) == 6 and result.status == CaseStatus.STOPPED
            assert result.diagnosis_result is None
        else:
            assert len(wires) == 6 and result.status == CaseStatus.COMPLETED
            assert result.diagnosis_result is not None
