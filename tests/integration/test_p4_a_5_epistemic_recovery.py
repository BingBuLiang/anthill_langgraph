"""Case restart through the production Application and SQLite."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from test_p4_a_1_vertical_slices import LAB
from test_p4_a_2_vertical_slices import CE_MTU, run
from test_p4_a_3_vertical_slices import ScopedInvestigation, fact_steps

from anthill.case.application import VerificationCaseApplication
from anthill.case.policies.resolution import HostPolicy
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.network.environment import LabEnvironment

CASE = "case:p4a2"
RECOVER = """
import asyncio
import json
import sys
from pathlib import Path
from anthill.case.application import VerificationCaseApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.network.environment import LabEnvironment

app = VerificationCaseApplication(
    environment=LabEnvironment(lab_name=sys.argv[1], docker_endpoint="unix:///unused",
                               docker_cli="/unavailable-device-transport"),
    domain_store=SQLiteDomainStore(Path(sys.argv[2])),
    allow_model_raw_output=True,
)
snapshot = asyncio.run(app.recover_diagnosis(
    "case:p4a2", current_epochs=ContextEpochs.model_validate_json(sys.argv[3]),
))
print(json.dumps(snapshot))
"""


def application(path: Path, *, policy=None):
    return VerificationCaseApplication(
        environment=LabEnvironment(lab_name=LAB, docker_endpoint="unix:///unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(path),
        host_policy=policy, allow_model_raw_output=True,
    )


async def recover(app, epochs) -> dict[str, Any]:
    return cast(dict[str, Any], await app.recover_diagnosis(CASE, current_epochs=epochs))


@pytest.mark.asyncio
@pytest.mark.parametrize(("judgment", "stop"), [
    ("SUPPORTED", "SUFFICIENT"), ("REFUTED", "REFUTATION"),
])
async def test_restart_and_epoch_reopen(tmp_path, judgment, stop):
    statement = CE_MTU if judgment == "SUPPORTED" else "CE eth0 has MTU 1400."
    model = ScopedInvestigation(
        fact_steps(statement, judgment)[:-1], targets=[{"device": "CE"}], question=statement,
    )
    _, report, store = await run(tmp_path, model)
    legacy = {
        "kind": "verification_plan",
        "payload": {"goal_id": report["goal_id"], "claims": [], "read_network": None,
                    "stopping_rationale": "Historical suggestion"},
    }
    with store.transaction() as tx:
        source = tx.observations(CASE)[0]
        tx.append_diagnosis_event(CASE, len(tx.diagnosis_events(CASE)) + 1, legacy)
        events = tx.diagnosis_events(CASE)
        _, budget = tx.budget(CASE, "VERIFICATION")
    epochs = ContextEpochs(
        config_epoch=source.payload["config_epoch"], state_epoch=source.payload["state_epoch"],
    )
    app = application(store.path)
    recovered = await recover(app, epochs)
    process = subprocess.run(
        [sys.executable, "-c", RECOVER, LAB, str(store.path), epochs.model_dump_json()],
        check=True, capture_output=True, text=True, timeout=15,
    )
    restarted = json.loads(process.stdout)
    current = recovered["current_epistemic"]
    independent = restarted["current_epistemic"]
    assert legacy in restarted["events"]
    assert independent["open_assessments"] == current["open_assessments"]
    assert independent["explanation_graph"] == current["explanation_graph"]
    assert independent["metrics"]["device_reads"] == independent["metrics"]["llm_calls"] == 0
    assert not independent["verified_claims"]
    goal = current["open_assessments"][0]
    assert goal["assessment"] == report["agent_assessment"]
    assert goal["historical_stop"]["kind"] == stop
    assert goal["feedback_reusable"]
    assert not recovered["budgets"]["VERIFICATION"]["pending_leases"]
    assert set(node["kind"] for node in current["explanation_graph"]["nodes"]) >= {
        "observation", "evidence_span", "assessment_record", "goal_assessment",
    }

    changed = await recover(app, epochs.model_copy(update={"state_epoch": "later"}))
    goal = changed["current_epistemic"]["open_assessments"][0]
    assert goal["historical_status"] == judgment
    assert goal["assessment"]["status"] == "UNDETERMINED"
    assert goal["reopen_reasons"] == ["STOP_BASIS_NO_LONGER_SUFFICIENT"]
    assert not changed["current_epistemic"]["verified_claims"]

    denied = application(store.path, policy=HostPolicy(
        readable_devices=frozenset({"ISP"}), allowed_operations=frozenset({"READ_CLI"}),
    ))
    result = await recover(denied, epochs)
    [denied_goal] = result["current_epistemic"]["open_assessments"]
    exclusions = denied_goal["assessment"]["excluded_assessments"]
    assert any("OBSERVATION_PERMISSION_REVOKED:" in reason
               for reasons in exclusions.values() for reason in reasons)
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_events(CASE) == events
        assert tx.budget(CASE, "VERIFICATION")[1] == budget


@pytest.mark.asyncio
async def test_changed_hypothesis_rechecks_evidence_independently(tmp_path, monkeypatch):
    from datetime import timedelta

    from test_p4_a_2_vertical_slices import ROUTE
    from test_p4_a_3_vertical_slices import discriminative_read, fact
    from test_p4_a_4_vertical_slices import ROUTE_READ, ROUTE_STATEMENT

    from anthill.case.orchestration.verification_host import VerificationHost

    completed = []
    receive_report = VerificationHost.receive_report

    def capture(host, report):
        result = receive_report(host, report)
        completed.append((host, host._assignments[report.assignment_ref]))
        return result

    monkeypatch.setattr(VerificationHost, "receive_report", capture)

    def support(payload, _):
        return {"action": {"kind": "EVALUATE", "assessments": [fact(
            ROUTE_STATEMENT, assessment="SUPPORTED",
            evidence_refs=payload["context"]["read_feedback"]["evidence_refs"],
        )]}}

    model = ScopedInvestigation(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(ROUTE_STATEMENT)]}},
            lambda p, _: discriminative_read(
                p, ROUTE_STATEMENT, action=ROUTE_READ, kind="READ_NETWORK"
            ),
            support,
        ],
        targets=[ROUTE], question=ROUTE_STATEMENT,
    )
    model.echo = "cross-goal"
    _, report, store = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "SUPPORTED"
    [(host, grant)] = completed
    [record] = [row for row in host.assessments(grant) if row.proposal.evidence_refs]
    evidence_refs = record.proposal.evidence_refs
    assert evidence_refs

    current = host.aggregate(grant)
    assert current.status == "UNDETERMINED"
    assert "ASSESSMENT_CONTEXT_CHANGED" in current.reason_codes
    assert not any("EVIDENCE_NOT_CURRENT" in issue
                   for issues in current.excluded_assessments.values() for issue in issues)

    epochs = original_epochs(store)
    recovered = await recover(application(store.path), epochs)
    [goal] = recovered["current_epistemic"]["open_assessments"]
    assert "ASSESSMENT_CONTEXT_CHANGED" in goal["assessment"]["reason_codes"]
    assert "EVIDENCE_NOT_CURRENT" not in str(goal["assessment"]["excluded_assessments"])

    now = host.now()
    host.now = lambda: now + timedelta(days=1)
    stale = host.aggregate(grant)
    assert "ASSESSMENT_CONTEXT_CHANGED" in stale.reason_codes
    assert all(
        f"EVIDENCE_NOT_CURRENT:{ref}" in stale.excluded_assessments[record.assessment_id]
        for ref in evidence_refs
    )

    changed = await recover(
        application(store.path), epochs.model_copy(update={"state_epoch": "later"})
    )
    [goal] = changed["current_epistemic"]["open_assessments"]
    assert "ASSESSMENT_CONTEXT_CHANGED" in goal["assessment"]["reason_codes"]
    assert "OBSERVATION_EPOCH_NOT_CURRENT" in str(goal["assessment"]["excluded_assessments"])


def original_epochs(store):
    with store.transaction(write=False) as tx:
        source = tx.observations(CASE)[0]
    return ContextEpochs(
        config_epoch=source.payload["config_epoch"], state_epoch=source.payload["state_epoch"],
    )


@pytest.mark.asyncio
async def test_formal_finding_rechecked_after_local_invalidation(tmp_path):
    from test_p4_a_2_vertical_slices import ROUTE
    from test_p4_a_3_vertical_slices import discriminative_read
    from test_p4_a_4_vertical_slices import (
        ROUTE_CLAIM,
        ROUTE_READ,
        ROUTE_STATEMENT,
        Hybrid,
        direct_fact,
    )

    def support(payload, _):
        return {"action": {"kind": "EVALUATE", "assessments": [direct_fact(
            assessment="SUPPORTED",
            evidence_refs=payload["context"]["read_feedback"]["evidence_refs"],
        )]}}

    model = Hybrid(
        [
            {"action": {"kind": "EVALUATE", "assessments": [direct_fact()]}},
            lambda p, _: discriminative_read(
                p, ROUTE_STATEMENT, action=ROUTE_READ, kind="READ_NETWORK"
            ),
            support,
            {"action": {"kind": "EVALUATE", "claims": [ROUTE_CLAIM]}},
        ],
        targets=[ROUTE],
        question=ROUTE_STATEMENT,
    )
    result, report, store = await run(tmp_path, model)
    epochs = original_epochs(store)
    [ref] = report["current_finding_refs"]
    assert any(
        row["kind"] == "verification_finding_committed" and ref in row["payload"]["finding_refs"]
        for row in result.diagnosis_trace
    )
    first = await recover(application(store.path), epochs)
    assert first["current_partial_diagnosis"]["verified_claims"] == [ref]
    [verified] = first["current_partial_diagnosis"]["verified_claim_details"]
    assert verified["assertion_truth"] == "TRUE"
    graph = first["current_epistemic"]["explanation_graph"]
    assert {node["kind"] for node in graph["nodes"]} >= {"atomic_claim", "goal_assessment"}
    assert all(edge["authority"] == "agent" and edge["kind"] not in {"SUPPORTS", "GROUNDED_IN"}
               for edge in graph["edges"]
               if edge["source_kind"] in {"assessment_record", "goal_assessment"})

    from anthill.evidence.ledger import InMemoryEvidenceLedger

    ledger = InMemoryEvidenceLedger()
    with store.transaction() as tx:
        [finding] = tx.findings(CASE)
        for row in tx.evidence(CASE):
            ledger.append_once(row)
        for evidence_ref in finding.evidence_refs:
            event = ledger.mark_invalid(evidence_ref, "The original basis was invalidated.")
            tx.append_invalidation(CASE, event)

    second = await recover(application(store.path), epochs)
    assert not second["current_partial_diagnosis"]["verified_claims"]
    assert second["current_epistemic"]["finding_applicability"][ref] == "HISTORICAL"
    assert second["current_epistemic"]["open_assessments"][0]["reopen_reasons"]
    assert second["partial_diagnosis"]["verified_claims"] == [ref]
    assert result.diagnosis_result is None


@pytest.mark.asyncio
async def test_report_transaction_failure_preserves_plan_and_pending_cost(tmp_path, monkeypatch):
    from test_p4_a_1_vertical_slices import _app

    from anthill.case.sqlite_store import DomainTransaction
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.enums import CaseStatus

    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED")[:-1], targets=[{"device": "CE"}], question=CE_MTU,
    )
    app, store = _app(tmp_path, model)
    append = DomainTransaction.append_diagnosis_event

    def fail_after_insert(tx, case_id, sequence, event):
        append(tx, case_id, sequence, event)
        if event["kind"] == "verification_report":
            raise RuntimeError("fault after report INSERT before COMMIT")

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_after_insert)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a2", question=CE_MTU,
        requested_read_devices={"CE", "ISP"},
    ))
    assert result.status is CaseStatus.FAILED
    first = await recover(application(store.path), original_epochs(store))
    current = first["current_epistemic"]["open_assessments"]
    assert current[0]["historical_status"] is None
    assert current[0]["assignment_termination"] == "CHECKPOINT"
    assert not current[0]["feedback_reusable"]
    assert first["budgets"]["VERIFICATION"]["pending_leases"]
    assert "verification_report" not in {event["kind"] for event in first["events"]}
    assert any(event["kind"] == "verification_assessment_committed" for event in first["events"])
    second = await recover(application(store.path), original_epochs(store))
    assert second["events"] == first["events"]
    assert second["budgets"] == first["budgets"]


@pytest.mark.asyncio
async def test_checker_finding_survives_report_transaction_rollback(tmp_path, monkeypatch):
    from test_p4_a_1_vertical_slices import _app
    from test_p4_a_2_vertical_slices import ROUTE
    from test_p4_a_4_vertical_slices import ROUTE_CLAIM, ROUTE_STATEMENT, Hybrid

    from anthill.case.sqlite_store import DomainTransaction
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.enums import CaseStatus

    model = Hybrid(
        [{"action": {"kind": "EVALUATE", "claims": [ROUTE_CLAIM]}}],
        targets=[ROUTE], question=ROUTE_STATEMENT,
    )
    app, store = _app(tmp_path, model)
    append = DomainTransaction.append_diagnosis_event

    def fail_after_insert(tx, case_id, sequence, event):
        append(tx, case_id, sequence, event)
        if event["kind"] == "verification_report":
            raise RuntimeError("injected report transaction failure")

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_after_insert)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a2", question=ROUTE_STATEMENT,
        requested_read_devices={"CE", "ISP"},
    ))
    assert result.status is CaseStatus.FAILED
    with store.transaction(write=False) as tx:
        [finding] = [row for row in tx.findings(CASE) if row.assertion_truth == "TRUE"]
    recovered = await recover(application(store.path), original_epochs(store))
    assert finding.finding_id in recovered["current_epistemic"]["verified_claims"]
    assert not any(row["kind"] == "verification_report" for row in recovered["events"])
    assert any(
        row["kind"] == "verification_finding_committed"
        and finding.finding_id in row["payload"]["finding_refs"]
        for row in recovered["events"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_commit_fails", [False, True])
async def test_interruption_preserves_prior_checkpoint(tmp_path, monkeypatch, interrupt_commit_fails):
    from test_p4_a_1_vertical_slices import _app

    from anthill.case.orchestration.verification_host import VerificationHost
    from anthill.case.sqlite_store import DomainTransaction
    from anthill.contracts.commands import StartDiagnosisCommand
    from anthill.contracts.enums import CaseStatus

    def fail_receive_report(host, report):
        raise AssertionError("injected verifier failure")

    monkeypatch.setattr(VerificationHost, "receive_report", fail_receive_report)
    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED")[:-1],
        targets=[{"device": "CE"}], question=CE_MTU,
    )
    app, store = _app(tmp_path, model)
    append = DomainTransaction.append_diagnosis_event

    def fail_interruption_insert(tx, case_id, sequence, event):
        append(tx, case_id, sequence, event)
        if interrupt_commit_fails and event["kind"] == "verification_interrupted":
            raise RuntimeError("injected interruption transaction failure")

    monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_interruption_insert)
    result = await app.start(StartDiagnosisCommand(
        case_id=CASE, scenario_id="scenario:p4a2", question=CE_MTU,
        requested_read_devices={"CE", "ISP"},
    ))
    assert result.status is CaseStatus.FAILED
    snapshot = await recover(application(store.path), original_epochs(store))
    kinds = [event["kind"] for event in snapshot["events"]]
    assert "verification_assessment_committed" in kinds
    assert "verification_report" not in kinds
    assert ("verification_interrupted" in kinds) is not interrupt_commit_fails
    [assessment] = snapshot["current_epistemic"]["open_assessments"]
    assert assessment["assignment_termination"] == (
        "CHECKPOINT" if interrupt_commit_fails else "INTERRUPTED"
    )
    assert not assessment["feedback_reusable"]
    if interrupt_commit_fails:
        assert "interruption transaction failure" in result.rendered_answer
    else:
        event = next(event for event in snapshot["events"]
                     if event["kind"] == "verification_interrupted")
        assert event["payload"]["reason_code"] == "AssertionError"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "changed"])
async def test_archive_damage_is_a_material_exclusion(tmp_path, damage):
    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED")[:-1], targets=[{"device": "CE"}], question=CE_MTU,
    )
    _, _, store = await run(tmp_path, model)
    with store.transaction(write=False) as tx:
        source = tx.observations(CASE)[0]
    digest = next(ref.digest for ref in source.raw_output_refs if ref.stream == "stdout")
    [blob] = list(tmp_path.rglob(digest))
    if damage == "missing":
        blob.unlink()
    else:
        data = blob.read_bytes()
        blob.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    snapshot = await recover(application(store.path), original_epochs(store))
    [goal] = snapshot["current_epistemic"]["open_assessments"]
    assert goal["assessment"]["status"] == "UNDETERMINED"
    assert goal["historical_status"] == "SUPPORTED"
    excluded = repr(goal["assessment"]["excluded_assessments"])
    assert any(marker in excluded for marker in ("RAW_OUTPUT_MISSING", "RAW_OUTPUT_DIGEST"))


@pytest.mark.asyncio
async def test_resource_stop_requires_persisted_quota_change(tmp_path):
    from test_p4_a_3_vertical_slices import discriminative_read, fact

    from anthill.contracts.enums import BudgetResource

    model = ScopedInvestigation([
        {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}},
        lambda p, _: discriminative_read(p, CE_MTU),
        {"action": {"kind": "STOP", "reason": "The Case has exhausted the read quota."}},
    ], targets=[{"device": "CE"}], question=CE_MTU)
    _, report, store = await run(tmp_path, model, quota_overrides={BudgetResource.NETWORK_READ: 0})
    assert report["investigation"]["assessment_stop"]["kind"] == "RESOURCE"
    epochs = ContextEpochs(config_epoch="trusted-config", state_epoch="trusted-state")
    first = await recover(application(store.path), epochs)
    [goal] = first["current_epistemic"]["open_assessments"]
    assert not goal["reopen_reasons"]
    with store.transaction() as tx:
        revision, _ = tx.budget(CASE, "VERIFICATION")
        tx.extend_verification_budget(
            CASE, {BudgetResource.NETWORK_READ: 1}, expected_revision=revision,
        )
    second = await recover(application(store.path), epochs)
    [goal] = second["current_epistemic"]["open_assessments"]
    assert goal["reopen_reasons"] == ["CASE_RESOURCES_INCREASED"]
    assert not goal["feedback_reusable"]
    assert not second["budgets"]["VERIFICATION"]["pending_leases"]


@pytest.mark.asyncio
async def test_interpretation_revision_and_bound_assessment_survive_restart(tmp_path):
    from test_p4_a_2_vertical_slices import cli, inspect
    from test_p4_a_3_vertical_slices import fact

    class Revising(ScopedInvestigation):
        stages = 0
        original = None

        def general(self, payload):
            self.stages += 1
            pack = payload["context_pack"]
            turn = {"hypotheses": [], "critical_unknowns": []}
            if self.stages == 1:
                return {**turn, "action": {"kind": "READ_CLI", "request": cli()}}
            if self.stages == 2:
                return {
                    **turn, "action": {"kind": "INSPECT_EVIDENCE", "request": inspect(pack["read_feedback"]["observation_id"])},
                }
            if self.stages == 3:
                return {**turn, "action": {"kind": "INSPECT_EVIDENCE", "request": {"operation": "retain", "receipt_id":
                        pack["evidence_access_feedback"]["windows"][0]["receipt_id"]}}}
            if self.stages == 4:
                turn = super().general(payload)
                [span] = pack["retained_spans"]
                self.original = {
                    "ref": "mtu-value", "claim_text": CE_MTU, "hypothesis_refs": ["h1"],
                    "span_refs": [span["span_id"]],
                }
                turn["candidate_interpretations"] = [
                    self.original,
                    {"ref": "mtu-derived", "kind": "COMBINATION_INFERENCE",
                     "claim_text": CE_MTU, "depends_on_interpretations": ["mtu-value"],
                     "hypothesis_refs": ["h1"]},
                    {**self.original, "ref": "independent-observation"},
                ]
                return turn
            if self.stages == 5:
                assert self.original is not None
                return {
                    **turn,
                    "candidate_interpretations": [
                        {**self.original, "claim_text": "Reconsider the original MTU value."},
                    ],
                    "action": {"kind": "LOAD_SKILL", "request": {"skill_id": "diagnostic.ospf", "section": "adjacency"}},
                }
            return super().general(payload)

    def propose(payload, _):
        [span] = payload["context"]["retained_spans"]
        return {
            "action": {
                "kind": "INSPECT_EVIDENCE",
                "request": {"operation": "selected", "span_id": span["span_id"]},
            }
        }

    def assess(payload, _):
        return {"action": {"kind": "EVALUATE", "assessments": [fact(
            CE_MTU, assessment="SUPPORTED", interpretation_refs=["mtu-derived"],
        )]}}

    model = Revising(
        [
            propose,
            assess,
            {"action": {"kind": "STOP", "reason": "The versioned interpretation gives the MTU."}},
        ],
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    _, report, store = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "SUPPORTED"
    recovered = await recover(application(store.path), original_epochs(store))
    cur = recovered["current_epistemic"]
    rows = cur["interpretation_history"]
    original, revised = [row for row in rows if row["ref"] == "mtu-value"]
    assert original["revision"] < revised["revision"]
    derived = next(row for row in rows if row["ref"] == "mtu-derived")
    assert derived["dependency_revisions"] == [["mtu-value", original["revision"]]]
    assert next(row for row in rows if row["ref"] == "independent-observation")
    [goal] = cur["open_assessments"]
    assert goal["assessment"]["status"] == "UNDETERMINED"
    assert goal["reopen_reasons"] == ["STOP_BASIS_NO_LONGER_SUFFICIENT"]
    graph = cur["explanation_graph"]
    assert any(edge["source_kind"] == "assessment_record"
               and edge["target_kind"] == "candidate_interpretation_revision"
               and edge["applicability"] == "HISTORICAL" for edge in graph["edges"])


@pytest.mark.asyncio
async def test_missing_knowledge_projection_reopens_only_dependent_assessment(tmp_path):
    from hashlib import sha256
    from sqlite3 import connect

    from test_p4_a_3_vertical_slices import fact

    def assess(payload, _):
        [slice_] = payload["context"]["knowledge_slices"]
        ref = (f"{slice_['skill_id']}:{slice_['section_id']}@{slice_['skill_version']}"
               f"#{slice_['content_digest'][:12]}")
        return {"action": {"kind": "EVALUATE", "assessments": [fact(
            CE_MTU, assessment="SUPPORTED",
            span_refs=[payload["context"]["retained_spans"][0]["span_id"]],
            knowledge_refs=[ref],
        )]}}

    model = ScopedInvestigation(
        [
            *fact_steps(CE_MTU, "SUPPORTED")[:4],
            {
                "action": {
                    "kind": "LOAD_SKILL",
                    "request": {"skill_id": "diagnostic.ospf", "section": "adjacency"},
                }
            },
            assess,
        ],
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    _, report, store = await run(tmp_path, model)
    assert report["agent_assessment"]["status"] == "SUPPORTED"
    epochs = original_epochs(store)
    recovered = await recover(application(store.path), epochs)
    [goal] = recovered["current_epistemic"]["open_assessments"]
    assert goal["assessment"]["status"] == "SUPPORTED"
    loaded = next(event["payload"]["knowledge_projection"] for event in recovered["events"]
                  if event["kind"] == "skill_loaded")
    assert loaded["projection_digest"] == sha256(loaded["slice"]["content"].encode()).hexdigest()
    actual = model.actor_inputs[-1]["context"]["knowledge_slices"][0]["content"]
    assert loaded["slice"]["content"] == actual
    # Mutate the test database to emulate a lost legacy projection record.
    with connect(store.path) as connection:
        connection.execute(
            "UPDATE diagnosis_events SET payload = "
            "json_remove(payload, '$.payload.knowledge_projection') "
            "WHERE json_extract(payload, '$.kind') = 'skill_loaded'"
        )
    missing = await recover(application(store.path), epochs)
    [goal] = missing["current_epistemic"]["open_assessments"]
    assert goal["assessment"]["status"] == "UNDETERMINED"
    assert "KNOWLEDGE_PROJECTION_UNAVAILABLE" in repr(goal["assessment"]["excluded_assessments"])
    assert not missing["current_epistemic"]["verified_claims"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["legacy", "rule-version", "foreign-case"])
async def test_legacy_rule_and_cross_case_history(tmp_path, change):
    from sqlite3 import connect

    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED")[:-1], targets=[{"device": "CE"}], question=CE_MTU,
    )
    _, _, store = await run(tmp_path, model)
    with connect(store.path) as conn:
        if change == "legacy":
            conn.execute(
                "UPDATE diagnosis_events SET payload = json_remove(payload, '$.epistemic_commit')"
            )
        elif change == "rule-version":
            conn.execute(
                "UPDATE diagnosis_events SET payload = json_set("
                "payload, '$.payload.agent_assessment.rule_version', 'SEA-previous') "
                "WHERE json_extract(payload, '$.kind') = 'verification_report'"
            )
        else:
            conn.execute(
                "UPDATE diagnosis_events SET payload = json_set("
                "payload, '$.epistemic_commit.assignment.goal.case_id', 'case:foreign') "
                "WHERE json_extract(payload, '$.kind') = 'verification_report'"
            )
    snapshot = await recover(application(store.path), original_epochs(store))
    current = snapshot["current_epistemic"]
    if change == "rule-version":
        [goal] = current["open_assessments"]
        assert goal["historical_rule_version"] == "SEA-previous"
        assert goal["assessment"]["rule_version"] == "SEA-A3.2"
        assert not goal["feedback_reusable"]
    elif change == "legacy":
        assert not current["open_assessments"]
        assert "LEGACY_REPORT_REQUIRES_REASSESSMENT" in repr(current["history_limitations"])
    else:
        assert "EPISTEMIC_HISTORY_INVALID" in repr(current["history_limitations"])
        assert not current["open_assessments"][0]["feedback_reusable"]
    assert not current["verified_claims"]


@pytest.mark.asyncio
async def test_identical_event_replay_and_conflicting_payload(tmp_path):
    from anthill.contracts.errors import ContractViolation

    model = ScopedInvestigation(
        fact_steps(CE_MTU, "SUPPORTED")[:-1], targets=[{"device": "CE"}], question=CE_MTU,
    )
    _, _, store = await run(tmp_path, model)
    with store.transaction() as tx:
        events = tx.diagnosis_events(CASE)
        sequence = next(index for index, row in enumerate(events, 1)
                        if row["kind"] == "verification_assessment_committed")
        event = events[sequence - 1]
        tx.append_diagnosis_event(CASE, sequence, event)
        with pytest.raises(ContractViolation, match="conflicting diagnosis event"):
            tx.append_diagnosis_event(CASE, sequence, {**event, "payload": {}})
        assert tx.diagnosis_events(CASE) == events


@pytest.mark.asyncio
@pytest.mark.parametrize("new_command", [False, True])
async def test_epistemic_stop_ignores_repeat_and_detects_new_observation(
    tmp_path, new_command,
):
    from test_p4_a_2_vertical_slices import cli
    from test_p4_a_3_vertical_slices import discriminative_read, fact

    class Boundary(ScopedInvestigation):
        def general(self, payload):
            turn = super().general(payload)
            if self.gda_calls == 2:
                action = cli(command="show ip ospf neighbor json") if new_command else cli()
                return {
                    "hypotheses": [], "critical_unknowns": [],
                    "action": {
                        "kind": "READ_CLI",
                        "request": {
                            **action,
                            "refresh_reason": "Compare the state after the scoped assessment.",
                        },
                    },
                }
            return turn

    model = Boundary(
        [
            {"action": {"kind": "EVALUATE", "assessments": [fact(CE_MTU)]}},
            lambda p, _: discriminative_read(p, CE_MTU),
            {
                "action": {
                    "kind": "STOP",
                    "reason": "This observation alone leaves the premise unresolved.",
                }
            },
        ],
        targets=[{"device": "CE"}],
        question=CE_MTU,
    )
    _, report, store = await run(tmp_path, model)
    assert report["investigation"]["assessment_stop"]["kind"] == "EPISTEMIC"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 2
    snapshot = await recover(application(store.path), original_epochs(store))
    [goal] = snapshot["current_epistemic"]["open_assessments"]
    assert goal["reopen_reasons"] == (["ASSESSMENT_MATERIAL_CHANGED"] if new_command else [])
    assert goal["feedback_reusable"] is not new_command
