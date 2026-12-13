"""P3.0: observe assigned and nested resource authority on real SDK/SQLite."""

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import pytest

import test_runtime_p01 as runtime_fixture
from anthill.host.budget import BudgetLedger
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.host.grants import issue_verification_assignment
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.verification import VerificationAssignment
from anthill.communication.messages import VerificationRequestPayload
from anthill.contracts.network import READ_CLI
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, TRANSIT, _environment, _observe
from test_realignment_p2_native_history import ABSTAIN, _user_field, native_units
from test_runtime_p01 import completion, events, run_case, tools_reply


@pytest.mark.parametrize("read_cap,evidence_cap", [(None, None), (1, 4), (0, 4)],
                         ids=["uncapped", "finite", "zero"])
async def test_hva_nested_child_accounts_against_actual_parent(
    tmp_path, monkeypatch, read_cap, evidence_cap,
):
    device = TRANSIT[0]
    raw = "Synthetic authorized transit interface is up.\n"
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({
        SEED: "Synthetic seed interface is up.\n", device: raw,
    }))
    wires = defaultdict(list)
    errors = []
    probe_ref = None

    def handler(request):
        nonlocal probe_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={"goal": {"symptoms": [{
                "symptom_id": "p30-s1", "description": "The service is not reachable.",
                "object_hints": [SEED],
            }]}, "seed_hints": [SEED]})
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        header = messages[0]["content"].splitlines()[0]
        if header == "# Scoping Agent":
            role = ("initial" if _user_field(messages, payload, "mode") == "INITIAL_SCOPE"
                    else "directed")
        else:
            role = "hva" if header.startswith("# Hypothesis Verification Agent") else "gda"
        wires[role].append(wire)
        turn = len(wires[role])
        if role == "initial":
            return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})
        if role == "gda":
            if turn == 1:
                return tools_reply("hypothesize", {"hypotheses": [{
                    "mechanism": "The transit attachment may block the service.",
                    "rationale": "Check the local attachment.", "fault_targets": [device],
                }]})
            if turn == 2:
                [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
                return tools_reply("verify", {"question": "Does the local attachment block the service?",
                    "rationale": "Independently check the local attachment.", "coverage": "full_mechanism",
                    "purpose": "confirm", "target_hypotheses": [hypothesis["version_ref"]],
                    "focus_devices": [device]})
            return tools_reply("respond", ABSTAIN)
        if role == "hva":
            if turn == 1:
                return tools_reply("request_discovery", {
                    "question": "What is known about the local transit attachment?",
                    "purpose": "Check local attachment without inferring packet delivery.",
                    "focus_devices": [device],
                })
            return tools_reply("report", {"status": "UNDETERMINED",
                "rationale": "The available material does not demonstrate a packet forwarding outcome."})

        available = payload["remaining_resources"]
        if turn == 1:
            assert available["NETWORK_READ"] == read_cap
            assert available["EVIDENCE_ACCESS"] == (None if evidence_cap is None else evidence_cap - 1)
            return tools_reply(*_observe(TRANSIT[1]))
        if turn == 2:
            assert available["NETWORK_READ"] == read_cap
            assert "DISCOVER_DEVICE_NOT_AUTHORIZED" in json.dumps(wire)
            return tools_reply(*_observe(device))
        [own] = working_windows(payload, COMMAND)
        assert own["device"] == device and own["text"] == raw
        assert available["NETWORK_READ"] == (None if read_cap is None else 0)
        if turn in ((3, 4) if read_cap is None else (3,)):
            probe_ref = own["ref"]
            return tools_reply("look", {"request": {"operation": "search", "query": "transit",
                                                    "observation_ids": [probe_ref]}})
        return tools_reply("report", {
            "answer_status": "PARTIAL",
            "network_context": [{"statement": "Transit interface output was observed.",
                                 "epistemic_status": "OBSERVED", "source_refs": [own["evidence_ref"]]}],
        })

    def provider(request):
        try:
            return handler(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=(SEED, device), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_reads=None, max_calls=4, max_accesses=None, case_reserve=()),
        delegated_scoping_limits=ScopingLimits(max_reads=None, max_calls=5, max_accesses=None),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.NETWORK_READ: read_cap,
                BudgetResource.EVIDENCE_ACCESS: evidence_cap,
                BudgetResource.ARCHIVE_SCAN_BYTES: 8 * 1024 * 1024},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    (tmp_path / "nested-budget-wires.json").write_text(json.dumps(wires, indent=2))
    assert result.diagnostic_decision == "abstain", result.diagnosis_trace[-8:]
    if read_cap == 0:
        assert not events(result, "verification_assignment") and not wires["directed"] and not wires["hva"]
        [unavailable] = events(result, "verification_status_delivered")
        [status] = events(result, "verification_status")
        assert status["primitive"] == "STATUS" and "report_ref" not in status
        assert status["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
        assert "assignment_ref" not in unavailable and "assignment_ref" not in status
        assert unavailable["request_ref"] == status["request_ref"]
        assert not events(result, "verification_report")
        assert "NO_AUTHORIZED_VERIFICATION_PATH" in json.dumps(wires["gda"][-1])
        with store.transaction(write=False) as tx:
            _, ledger = tx.budget(result.case_id, "VERIFICATION")
            assert ledger.limits[BudgetResource.NETWORK_READ] == 0
            assert ledger.used.get(BudgetResource.NETWORK_READ, 0) == 0
            assert not tx.observations(result.case_id)
        return
    [assignment] = events(result, "verification_assignment")
    grant = assignment["budget"]
    quotas = {row["resource"]: row["limit"] for row in grant["quotas"]}
    assert quotas["NETWORK_READ"] == read_cap and quotas["EVIDENCE_ACCESS"] == evidence_cap
    assert "SCOPE_PIVOT" not in quotas
    assert len(wires["hva"]) == 2 and len(wires["directed"]) == (5 if read_cap is None else 4)
    feedback = [tool for _, batch in native_units(wires["hva"][1]["messages"]) for tool in batch]
    assert len([tool for tool in feedback if "discovery_report" in tool]) == 1
    assert len(events(result, "scoping_report_delivered")) == 1
    assert len(events(result, "verification_report_delivered")) == 1
    with store.transaction(write=False) as tx:
        [child] = [row for row in tx.scoping_results(result.case_id) if row.parent_assignment_ref]
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        lease = grant["lease_ref"]
        assert ledger.limits[BudgetResource.NETWORK_READ] == read_cap
        assert ledger.limits[BudgetResource.EVIDENCE_ACCESS] == evidence_cap
        assert ledger.planned[lease][BudgetResource.NETWORK_READ] == read_cap
        assert ledger.planned[lease][BudgetResource.EVIDENCE_ACCESS] == evidence_cap
        assert lease not in ledger.reservations
        assert ledger.completed[lease][BudgetResource.LLM_CALL] == len(wires["hva"]) + len(wires["directed"])
        assert ledger.used.get(BudgetResource.NETWORK_READ, 0) == child.physical_reads == 1
        assert [row.device for row in tx.observations(result.case_id)] == [device]
        assert child.budget_used["EVIDENCE_ACCESS"] >= 1
        assert ledger.completed[lease][BudgetResource.EVIDENCE_ACCESS] >= 1
    searches = [row for row in events(result, "evidence_access") if row["operation"] == "search"]
    first, *reuse = searches
    assert first["status"] == "OK" and first["backend_executed"]
    assert first["usage"]["ARCHIVE_SCAN_BYTES"] == len(raw)
    if read_cap is None:
        [reused] = reuse
        assert reused["status"] == "REUSED_QUERY" and not reused["backend_executed"]
        # A legal repeated lookup counts as an invocation, not another scan/read.
        assert reused["usage"] == {"EVIDENCE_ACCESS": 1}
        assert "REUSED_QUERY" in json.dumps(wires["directed"][-1])
    else:
        assert not reuse

    (tmp_path / "nested-budget-wires.json").write_text(json.dumps(wires, indent=2))



@pytest.mark.parametrize("parent,requested,granted", [
    (None, None, None), (None, 10, 10), (20, None, 20), (20, 10, 10), (0, None, 0),
])
def test_resource_authority_matrix_survives_sqlite_settlement(tmp_path, parent, requested, granted):
    """Requested None does not widen a finite lease; absence differs from 0 and None."""
    case = CaseRecord(case_id="case:p30-matrix", task=TaskContract(
        question="Check synthetic attachment.", goal=DiagnosisGoal.single_symptom("service down"),
        readable_devices=frozenset({SEED}), allowed_operations=frozenset({READ_CLI}),
    ))
    scope = InvestigationScope(scope_id="scope:p30", case_id=case.case_id, revision=1,
        targets=(InvestigationTarget(device=SEED),))
    goal = VerificationRequestPayload(
        request_ref="goal:p30", case_id=case.case_id, diagnosis_revision=1,
        question=case.task.question, purpose="DISCOVER_DEPENDENCY",
        requested_scope_ref=scope.scope_id, expected_decision_impact="Resolve the attachment.",
    )
    read, absent = BudgetResource.NETWORK_READ, BudgetResource.EVIDENCE_ACCESS
    budget = BudgetLedger({read: parent})
    with pytest.raises(BudgetExceeded):
        budget.reserve_lease("unallocated", {absent: None})
    with pytest.raises(BudgetExceeded):
        budget.reserve_lease("unallocated", {absent: 0})
    now = datetime.now(UTC)
    assignment = issue_verification_assignment(
        goal=goal, case=case, requested_scope=scope, active_scope=scope, granted_scope=scope,
        host_authorized_operations={READ_CLI}, installed_operations={READ_CLI},
        observation_operations={READ_CLI}, case_budget=budget,
        quotas={read: requested, absent: None}, assignment_ref="assignment:p30",
        authorization_ref="auth:p30", budget_lease_ref="lease:p30",
        now=now, deadline=now + timedelta(minutes=1), wall_time_seconds=60,
    )
    lease = assignment.budget.lease_ref
    assert VerificationAssignment.model_validate_json(assignment.model_dump_json()) == assignment
    assert [(row.resource, row.limit) for row in assignment.budget.quotas] == [(read, granted)]
    assert budget.reservations[lease] == {read: granted}
    assert absent not in budget.limits and budget.remaining(absent) == 0

    path = tmp_path / "quota.db"
    store = SQLiteDomainStore(path)
    with store.transaction() as tx:
        tx.create(case)
        tx.create_budget(case.case_id, "VERIFICATION", budget)
    with SQLiteDomainStore(path).transaction() as tx:
        revision, loaded = tx.budget(case.case_id, "VERIFICATION")
        assert loaded.limits == {read: parent} and loaded.reservations[lease] == {read: granted}
        assert loaded.planned[lease] == {read: granted}
        assert loaded.remaining(read) == (None if parent is None else parent - granted)
        assert absent not in loaded.limits
        actual = {read: 0 if granted == 0 else 1}
        loaded.commit(lease, actual)
        loaded.commit(lease, actual)
        tx.replace_budget(case.case_id, "VERIFICATION", loaded, expected_revision=revision)
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        _, settled = tx.budget(case.case_id, "VERIFICATION")
        assert settled.completed[lease] == actual and lease not in settled.reservations
        assert settled.used.get(read, 0) == actual[read]
        assert settled.remaining(read) == (None if parent is None else parent - actual[read])
