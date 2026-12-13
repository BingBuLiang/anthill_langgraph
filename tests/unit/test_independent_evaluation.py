"""Transaction admission regressions; Mock SDK/Case wire checks live in the integration suite."""

from datetime import UTC, datetime

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseRecord, CaseStatus, DiagnosisGoal, TaskContract
from anthill.case.results import admit_finish
from anthill.reasoning.reports import validate_report
from anthill.contracts.errors import ContractViolation
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.observation_records import ObservationRecord
from anthill.evidence.records import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.references import evidence_pin
from anthill.evidence.status import EvidenceOrigin
from anthill.host.executor import runtime_hooks
from anthill.host.report_authority import record_evaluation
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest
from anthill.reasoning.decision import propose_result
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    ClaimEvaluation,
    CognitionCommit,
    Hypothesis,
    IndependentEvaluation,
    Producer,
)

CASE = "case:evaluation"
ROOT = "diagnosis.general"
HVA = "diagnosis.verifier"
REQUEST = "r:one"
TARGET = "hyp:one@1"
FACT = "ev:observation:state"
EPOCH = "config:fixture"


def submit_hypothesis(tx, reference, revision, text, rationale="The record explains the symptom."):
    proposal = CognitionCommit(
        case_id=CASE,
        producer=Producer(role="diagnosis.general", instance_handle=ROOT),
        invocation="turn",
        tool_call_id=f"commit-{revision}-{reference}",
        request_digest="digest",
        revision=revision,
        hypotheses=(
            Hypothesis(
                ref=reference, mechanism=text, rationale=rationale, fault_targets=("EXAMPLE",)
            ),
        ),
    )
    tx.record(CASE, kind="cognition_committed", payload=proposal.model_dump(mode="json"))


@pytest.fixture
def authority(tmp_path):
    store = SQLiteDomainStore(tmp_path / "case.db")
    task = TaskContract(
        question="Check the record.",
        goal=DiagnosisGoal.single_symptom("Missing entry."),
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset({"READ_STATUS"}),
    )
    new = CaseRecord(case_id=CASE, task=task)
    now = datetime.now(UTC)
    read = ReadRequest(request_id="read", case_id=CASE, device="EXAMPLE", operation="READ_STATUS")
    source = ObservationRecord(
        observation_id="observation",
        request_id="read",
        case_id=CASE,
        device="EXAMPLE",
        operation="READ_STATUS",
        status="SUCCEEDED",
        request=read,
        collected_at=now,
    )
    evidence = EvidenceRecord(
        evidence_id=FACT,
        observation_id="observation",
        case_id=CASE,
        subject_key="EXAMPLE/status",
        fact={"kind": "test-state", "open": False},
        coverage=Coverage(
            domain="EXAMPLE/state", completeness="COMPLETE", negative_proof="CLOSED_WORLD"
        ),
        version=VersionAnchor(observed_at=now, config_epoch=EPOCH),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="fixture",
    )
    evidence_ref = f"{FACT}@{evidence_pin(evidence)}"
    with store.transaction() as tx:
        tx.create(new)
        tx.record(CASE, kind="initialized", config_epoch=EPOCH)
        tx.replace(new.advance(CaseStatus.RUNNING), 0)
        tx.add_instance(CASE, ROOT)
        tx.add_instance(CASE, HVA)
        tx.initialize_execution(CASE, ROOT, {})
        submit_hypothesis(tx, "hyp:one", 1, "An observed state explains the missing entry.")
        tx.append_observation(source)
        tx.append_evidence(evidence)
        tx.add_message(CASE, REQUEST, "REQUEST", ROOT, HVA, "Review the mechanism.", [TARGET])
        tx.open_request(CASE, REQUEST, ROOT, HVA)
        tx.record(
            CASE,
            kind="action",
            actor=ROOT,
            name="request",
            outcome="ACCEPTED",
            turn="original-root-turn",
            ordinal=0,
            request_id=REQUEST,
        )
        seq = tx.record(CASE, kind="sent", message_id=REQUEST)
        tx.enqueue(CASE, HVA, seq)
        tx.claim_turn(CASE, HVA, "hva-turn")
        tx.confirm(CASE, HVA, "hva-turn", [seq])
        tx.record(
            CASE,
            kind="delivery",
            actor=HVA,
            turn="hva-turn",
            confirmed=[seq],
            references={str(seq): [TARGET]},
        )
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[evidence_ref])
        tx.end_turn(CASE, "hva-turn")
        tx.claim_turn(CASE, ROOT, "root-turn")
        tx.record(
            CASE,
            kind="material_delivered",
            actor=ROOT,
            turn="root-turn",
            refs=[TARGET, evidence_ref],
        )
    return store, evidence_ref


def assess(
    tx,
    evidence,
    *,
    actor=HVA,
    target=TARGET,
    coverage="FULL_MECHANISM",
    verdict="SUPPORTED",
    request=REQUEST,
):
    evaluation = IndependentEvaluation(
        target_ref=target,
        coverage=coverage,
        verdict=verdict,
        references=[] if verdict == "UNDETERMINED" else [evidence],
        content="The selected state supports the specifically named proposition.",
    )
    ref = record_evaluation(tx, CASE, actor, request, evaluation, resolve=lambda _, case, who, ref: ref)
    ordinal = len(tx.actions(CASE, "hva-turn"))
    tx.record(
        CASE,
        kind="action",
        name="evaluate_independently",
        outcome="EXECUTED",
        actor=actor,
        turn="hva-turn",
        ordinal=ordinal,
        result={"evaluation_ref": ref},
    )
    return ref


def report(tx, evaluation, *, actor=HVA, request=REQUEST, confirm=True, disclose=True):
    caller, _ = tx.relations(CASE)[request]
    validate_report(tx, CASE, actor, request, [evaluation])
    identity = f"m:{request.removeprefix('r:')}"
    tx.add_message(
        CASE, identity, "REPORT", actor, caller, "Independent judgment.", [evaluation], request
    )
    tx.close_request(CASE, request, actor)
    seq = tx.record(
        CASE,
        kind="closed",
        actor=actor,
        request_id=request,
        outcome="REPORTED",
        message_id=identity,
    )
    tx.enqueue(CASE, caller, seq)
    if confirm:
        tx.confirm(CASE, caller, "root-turn", [seq])
        tx.record(
            CASE,
            kind="delivery",
            turn="root-turn",
            actor=caller,
            confirmed=[seq],
            references={str(seq): [evaluation] if disclose else []},
        )


def finish(tx, refs, *, target=TARGET, cite=True, other_refs=None, anchor=None):
    anchor = anchor or {
        "device": "EXAMPLE",
        "object": "state record",
        "entry": "closed",
        "evidence": FACT,
        "kind": "NON_CONFIGURATION",
    }
    action = {
        "kind": "CONCLUDE",
        "summary": "Observed state explains the missing entry.",
        "selected": [{"hypothesis": target, "evaluations": list(refs), "anchor": anchor}],
        "basis": [FACT],
        "explained_symptoms": ["The observed state denied the recorded operation."],
    }
    substantive_citations = list(refs)
    if other_refs is not None:
        action["selected"].append(
            {
                "hypothesis": "hyp:two@1",
                "evaluations": list(other_refs),
                "anchor": anchor,
            }
        )
        substantive_citations.extend(other_refs)
    candidate = propose_result(tx, CASE, ROOT, action)
    pins = [candidate, *(substantive_citations if cite else ())]
    return admit_finish(
        tx,
        CASE,
        ROOT,
        "The documented status explains the missing entry.",
        pins,
        ("root-turn", "finish"),
    )


def test_exact_evaluation_schema_and_directional_evidence():
    assert tuple(IndependentEvaluation.model_fields) == (
        "target_ref",
        "coverage",
        "verdict",
        "references",
        "content",
    )
    with pytest.raises(ValueError, match="requires lawful evidence"):
        IndependentEvaluation(
            target_ref=TARGET,
            coverage="FULL_MECHANISM",
            verdict="SUPPORTED",
            references=[],
            content="Unsubstantiated.",
        )


def test_current_independent_report_binds_confirmed_evaluation_and_evidence(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        report(tx, ref)
        result = finish(tx, [ref])
        assert result.evidence_ids == (FACT,)
        assert result.proposal.evaluation_refs == (ref,)
        assert result.basis_bindings[-1].reference == ref
        assert tx.get(CASE).diagnosis_result is None, "Admission alone never writes a result"
        tx.complete(CASE, ROOT, result, ("root-turn", "finish"))
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.get(CASE).diagnosis_result == result


@pytest.mark.parametrize(
    "coverage,verdict,error",
    [
        ("PARTIAL", "SUPPORTED", "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"),
        ("FULL_MECHANISM", "PROVISIONAL", "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"),
        ("FULL_MECHANISM", "UNDETERMINED", "RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"),
        ("FULL_MECHANISM", "REFUTED", "RCA_CONTESTED_MECHANISM"),
    ],
)
def test_non_support_can_report_but_cannot_complete(authority, coverage, verdict, error):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage=coverage, verdict=verdict)
        report(tx, ref)
        with pytest.raises(ContractViolation, match=error):
            finish(tx, [ref])
        assert tx.get(CASE).status == CaseStatus.RUNNING


def test_missing_or_fabricated_report_evaluation_preserves_delegation(authority):
    store, evidence = authority
    with store.transaction() as tx:
        for pins in ([], ["v:made-up"]):
            with pytest.raises(ContractViolation, match="REPORT_EVALUATION_"):
                validate_report(tx, CASE, HVA, REQUEST, pins)
        with pytest.raises(ContractViolation, match="EVALUATION_REQUIRES_FORMAL_REQUEST"):
            assess(tx, evidence, actor=ROOT)
        submit_hypothesis(tx, "hyp:wrong", 2, "A different mechanism.")
        with pytest.raises(ContractViolation, match="EVALUATION_TARGET_MISMATCH"):
            assess(tx, evidence, target="hyp:wrong@1")
        assert tx.relations(CASE) == {REQUEST: (ROOT, HVA)}


@pytest.mark.parametrize(
    "confirm,disclose,cite", [(False, True, True), (True, False, True), (True, True, False)]
)
def test_undelivered_withheld_or_uncited_evaluation_cannot_complete(
    authority, confirm, disclose, cite
):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        report(tx, ref, confirm=confirm, disclose=disclose)
        with pytest.raises(ContractViolation, match="RCA_EVALUATION_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref], cite=cite)


def test_old_snapshot_never_upgrades_even_if_mechanism_unchanged(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        report(tx, ref)
        submit_hypothesis(
            tx,
            "hyp:one",
            2,
            "An observed state explains the missing entry.",
            "A changed rationale, not a changed mechanism.",
        )
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=["hyp:one@2"])
        with pytest.raises(ContractViolation, match="RCA_EVALUATION_TARGET_MISMATCH"):
            finish(tx, [ref], target="hyp:one@2")


@pytest.mark.parametrize("invalidate", [True, False])
def test_inapplicable_evidence_cannot_be_bypassed_by_delivery(authority, invalidate):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        report(tx, ref)
        if invalidate:
            tx.mark_evidence_invalid(CASE, FACT, "Replaced source.")
        else:
            tx.record(CASE, kind="runtime_epochs", config_epoch="new-epoch")
        with pytest.raises(ContractViolation, match="EVIDENCE_NOT_FOUND|EVIDENCE_STALE"):
            finish(tx, [ref])


def test_lawful_refutation_blocks_support_even_when_refutation_not_delivered(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        assess(tx, evidence, verdict="REFUTED")
        report(tx, ref)
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            finish(tx, [ref])


def test_failed_admission_keeps_other_open_requests_and_owner(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage="PARTIAL")
        report(tx, ref)
        tx.add_instance(CASE, "diagnosis.scoping")
        tx.add_message(
            CASE, "r:other", "REQUEST", ROOT, "diagnosis.scoping", "Independent task.", []
        )
        tx.open_request(CASE, "r:other", ROOT, "diagnosis.scoping")
        before = tx.get(CASE), tx.relations(CASE), tx.instances(CASE), tx.execution(CASE)
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"):
            finish(tx, [ref])
        assert before == (tx.get(CASE), tx.relations(CASE), tx.instances(CASE), tx.execution(CASE))


def test_no_aggregation_of_partial_reports(authority):
    store, evidence = authority
    with store.transaction() as tx:
        refs = [assess(tx, evidence, coverage="PARTIAL") for _ in range(2)]
        validate_report(tx, CASE, HVA, REQUEST, refs)
        tx.add_message(CASE, "m:both", "REPORT", HVA, ROOT, "Two partial findings.", refs, REQUEST)
        tx.close_request(CASE, REQUEST, HVA)
        seq = tx.record(
            CASE,
            kind="closed",
            actor=HVA,
            request_id=REQUEST,
            outcome="REPORTED",
            message_id="m:both",
        )
        tx.enqueue(CASE, ROOT, seq)
        tx.confirm(CASE, ROOT, "root-turn", [seq])
        tx.record(
            CASE,
            kind="delivery",
            actor=ROOT,
            turn="root-turn",
            confirmed=[seq],
            references={str(seq): refs},
        )
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"):
            finish(tx, refs)


def test_multiple_mechanisms_require_independent_support_per_exact_version(authority):
    store, evidence = authority
    with store.transaction() as tx:
        first = assess(tx, evidence)
        report(tx, first)
        submit_hypothesis(tx, "hyp:two", 2, "A second mechanism.")
        second_target = "hyp:two@1"
        second_request = "r:second"
        tx.record(
            CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[second_target]
        )
        tx.add_message(
            CASE, second_request, "REQUEST", ROOT, HVA, "Review another mechanism.", [second_target]
        )
        tx.open_request(CASE, second_request, ROOT, HVA)
        tx.record(
            CASE,
            kind="action",
            actor=ROOT,
            name="request",
            outcome="ACCEPTED",
            turn="original-root-turn",
            ordinal=1,
            request_id=second_request,
        )
        seq = tx.record(CASE, kind="sent", message_id=second_request)
        tx.enqueue(CASE, HVA, seq)
        tx.confirm(CASE, HVA, "hva-turn", [seq])
        tx.record(
            CASE,
            kind="delivery",
            actor=HVA,
            turn="hva-turn",
            confirmed=[seq],
            references={str(seq): [second_target]},
        )
        second = assess(
            tx, evidence, target=second_target, coverage="PARTIAL", request=second_request
        )
        report(tx, second, request=second_request)
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED"):
            finish(tx, [first], other_refs=[second])


def test_faked_evaluation_row_without_native_execution_is_not_reportable(authority):
    store, evidence = authority
    with store.transaction() as tx:
        tx.record(
            CASE,
            kind="independent_evaluation",
            ref="v:forged",
            actor=HVA,
            request_id=REQUEST,
            evaluation={
                "target_ref": TARGET,
                "coverage": "FULL_MECHANISM",
                "verdict": "SUPPORTED",
                "references": [evidence],
                "content": "Fake.",
            },
        )
        with pytest.raises(ContractViolation, match="REPORT_EVALUATION_PROVENANCE"):
            validate_report(tx, CASE, HVA, REQUEST, ["v:forged"])


def test_unreceived_material_cannot_be_used_even_with_a_resolver(authority):
    store, evidence = authority
    with store.transaction() as tx:
        # An exact resolvable source is still not evidence read by this producer.
        incomplete = f"{evidence}altered"
        with pytest.raises(ContractViolation, match="EVALUATION_EVIDENCE_DENIED"):
            assess(tx, incomplete)


@pytest.mark.parametrize(
    "entry,error",
    [
        ("description archive-label", None),
        ("description invented-label", "CONFIGURATION_ANCHOR_RANGE_MISMATCH"),
    ],
)
def test_config_anchor_must_match_the_current_normalized_source(authority, entry, error):
    store, evidence = authority
    now = datetime.now(UTC)
    identifier = "ev:cfg:entry"
    request = ReadRequest(
        request_id="config", case_id=CASE, device="EXAMPLE", operation="READ_STATUS"
    )
    source = ObservationRecord(
        observation_id="cfg",
        request_id="config",
        case_id=CASE,
        device="EXAMPLE",
        operation="READ_STATUS",
        status="SUCCEEDED",
        request=request,
        collected_at=now,
    )
    record = EvidenceRecord(
        evidence_id=identifier,
        observation_id=source.observation_id,
        case_id=CASE,
        subject_key="EXAMPLE/label",
        fact={"kind": "config_entry", "label": "archive-label"},
        coverage=Coverage(
            domain="EXAMPLE/config", completeness="COMPLETE", negative_proof="OPEN_WORLD"
        ),
        version=VersionAnchor(observed_at=now, config_epoch=EPOCH),
        origin=EvidenceOrigin.EXPLICIT_CONFIG,
        parser_version="fixture",
        source_span=ConfigPath(
            blocks=("interface EXAMPLE", "description archive-label"),
            section="interfaces",
            view="config",
            line_start=2,
            line_end=2,
            raw_line_start=2,
            raw_line_end=2,
        ),
        source_config_digest="sha256:" + "f" * 64,
    )
    with store.transaction() as tx:
        tx.append_observation(source)
        tx.append_evidence(record)
        tx.record(
            CASE,
            kind="material_delivered",
            actor=ROOT,
            turn="root-turn",
            refs=[f"{identifier}@{evidence_pin(record)}"],
        )
        ref = assess(tx, evidence)
        report(tx, ref)
        anchor = {
            "device": "EXAMPLE",
            "object": "interface EXAMPLE",
            "entry": entry,
            "evidence": identifier,
            "kind": "CONFIGURATION",
            "fault_kind": "INCORRECT",
        }
        if error:
            with pytest.raises(ContractViolation, match=error):
                finish(tx, [ref], anchor=anchor)
        else:
            result = finish(tx, [ref], anchor=anchor)
            binding = result.anchor_bindings["hyp:one"]
            assert binding.anchor_entry == entry
            assert binding.source_config_digest == record.source_config_digest
            assert result.config_epoch == EPOCH


@pytest.mark.parametrize("revise_after_assessment", [False, True])
def test_exact_claim_basis_uses_its_frozen_authorized_source_closure(
    authority, revise_after_assessment
):
    store, evidence = authority
    with store.transaction() as tx:
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        subject = BoundRef(ref="claim:basis", version=1)
        fact, _, stamp = evidence.partition("@")
        commit = CognitionCommit(
            case_id=CASE,
            producer=producer,
            invocation="hva-turn",
            tool_call_id="submit",
            request_digest="digest",
            revision=1,
            claims=(
                Claim(ref=subject.ref, statement="Clear finding.", producer=producer, version=1),
            ),
            evaluations=(
                ClaimEvaluation(
                    subject=subject,
                    producer=producer,
                    status="SUPPORTED",
                    basis=(BoundRef(ref=fact, version=stamp),),
                ),
            ),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        exact = f"{subject.ref}@{subject.version}"
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[exact])
        ref = assess(tx, exact)
        report(tx, ref)
        if revise_after_assessment:
            updated = commit.model_copy(
                update={
                    "claims": (
                        commit.claims[0].model_copy(
                            update={"version": 2, "statement": "Different evidence."}
                        ),
                    ),
                    "evaluations": (),
                }
            )
            tx.record(CASE, kind="cognition_committed", payload=updated.model_dump(mode="json"))
            with pytest.raises(ContractViolation, match="RCA_EVALUATION_NOT_CITED_OR_DELIVERED"):
                finish(tx, [ref])
        else:
            result = finish(tx, [ref])
            assert result.evidence_ids == (FACT,)
            event = next(e for e in tx.diagnosis_events(CASE) if e.get("ref") == ref)
            assert event["evaluation"]["references"] == [exact]
            assert event["claim_basis"][exact] == {"claims": [exact], "evidence": [evidence]}


def test_explicit_request_binds_only_its_delivered_target(authority):
    store, evidence = authority
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:two", 2, "Another investigation.")
        second = open_parallel_request(tx, target="hyp:two@1", delivered=True)
        first_ref = assess(tx, evidence)
        second_ref = assess(tx, evidence, target="hyp:two@1", request=second)
        assessments = {
            row["ref"]: row["request_id"]
            for row in tx.diagnosis_events(CASE)
            if row["kind"] == "independent_evaluation"
        }
        assert assessments == {first_ref: REQUEST, second_ref: second}


@pytest.mark.parametrize("other", ["delivered", "pending", "withheld", "wrong_actor"])
def test_identical_requests_never_guess_the_evaluation_target(authority, other):
    store, evidence = authority
    with store.transaction() as tx:
        second = open_parallel_request(
            tx,
            target=TARGET,
            delivered=other != "pending",
            visible=other != "withheld",
            delivered_by=ROOT if other == "wrong_actor" else HVA,
        )
        first = assess(tx, evidence)
        before = tx.diagnosis_events(CASE)
        with pytest.raises(ContractViolation, match="REPORT_EVALUATION_PROVENANCE"):
            validate_report(tx, CASE, HVA, second, [first])
        assert before == tx.diagnosis_events(CASE)
        if other == "delivered":
            other_ref = assess(tx, evidence, request=second)
            assert [(row["ref"], row["request_id"]) for row in tx.diagnosis_events(CASE)
                    if row["kind"] == "independent_evaluation"] == [(first, REQUEST), (other_ref, second)]
        else:
            with pytest.raises(ContractViolation, match="EVALUATION_REQUEST_NOT_DELIVERED"):
                assess(tx, evidence, request=second)
            assert before == tx.diagnosis_events(CASE)
        assert set(tx.relations(CASE)) == {REQUEST, second}


@pytest.mark.parametrize("issue", ["closed", "different_case", "wrong_role", "inactive", "version", "superseded"])
def test_invalid_request_association_has_no_domain_writes(authority, issue):
    store, evidence = authority
    with store.transaction() as tx:
        actor, request, target = HVA, REQUEST, TARGET
        error = "EVALUATION_REQUIRES_FORMAL_REQUEST"
        if issue == "closed":
            ref = assess(tx, evidence)
            report(tx, ref)
        elif issue == "different_case":
            case = "case:unrelated"
            tx.create(CaseRecord(case_id=case, task=tx.get(CASE).task))
            tx.add_instance(case, ROOT)
            tx.add_instance(case, HVA)
            request = "r:foreign"
            tx.add_message(case, request, "REQUEST", ROOT, HVA, "Review the other case.", [TARGET])
            tx.open_request(case, request, ROOT, HVA)
        elif issue == "wrong_role":
            actor = ROOT
        elif issue == "inactive":
            assert tx.change_status(CASE, HVA, "RUNNING", "DONE")
        elif issue == "superseded":
            submit_hypothesis(tx, "hyp:one", 2, "A new explanation replaces the original.")
            error = "EVALUATION_TARGET_MISMATCH"
        else:
            target = "hyp:one@2"
            error = "EVALUATION_TARGET_MISMATCH"
        before = tx.changes
        with pytest.raises(ContractViolation, match=error):
            assess(tx, evidence, actor=actor, request=request, target=target)
        assert tx.changes == before
        if issue == "closed":
            assert finish(tx, [ref]).proposal.evaluation_refs == (ref,)


def test_ordinary_report_cannot_adopt_another_request_evaluation(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        ordinary = open_parallel_request(tx, target=evidence, delivered=True)
        validate_report(tx, CASE, HVA, ordinary, [])
        before = tx.changes
        with pytest.raises(ContractViolation, match="REPORT_EVALUATION_PROVENANCE"):
            validate_report(tx, CASE, HVA, ordinary, [ref])
        assert tx.changes == before and set(tx.relations(CASE)) == {REQUEST, ordinary}


def open_parallel_request(tx, *, target, delivered, visible=True, delivered_by=HVA):
    request_id = "r:parallel"
    tx.add_message(CASE, request_id, "REQUEST", ROOT, HVA, "Review one task.", [target])
    tx.open_request(CASE, request_id, ROOT, HVA)
    tx.record(
        CASE,
        kind="action",
        actor=ROOT,
        name="request",
        outcome="ACCEPTED",
        turn="root-turn",
        ordinal=0,
        request_id=request_id,
    )
    sequence = tx.record(CASE, kind="sent", message_id=request_id)
    tx.enqueue(CASE, HVA, sequence)
    if delivered:
        tx.end_turn(CASE, "root-turn")
        tx.claim_turn(CASE, HVA, "hva-parallel")
        tx.confirm(CASE, HVA, "hva-parallel", [sequence])
        tx.record(
            CASE,
            kind="delivery",
            actor=delivered_by,
            turn="hva-parallel",
            confirmed=[sequence],
            references={str(sequence): [target] if visible else []},
        )
        tx.record(CASE, kind="no_action", actor=HVA, turn="hva-parallel")
        tx.end_turn(CASE, "hva-parallel")
    return request_id


def test_only_matching_request_without_visible_target_is_not_evaluable(authority):
    store, evidence = authority
    with store.transaction() as tx:
        tx.close_request(CASE, REQUEST, HVA)
        other = open_parallel_request(tx, target=TARGET, delivered=True, visible=False)
        before = tx.diagnosis_events(CASE)
        with pytest.raises(ContractViolation, match="EVALUATION_REQUEST_NOT_DELIVERED"):
            assess(tx, evidence, request=other)
        assert before == tx.diagnosis_events(CASE)
        assert tx.relations(CASE) == {other: (ROOT, HVA)}


@pytest.mark.parametrize("status", ["pending", "withheld", "confirmed"])
def test_authorized_request_preview_cannot_substitute_for_delivery(authority, status):
    store, _ = authority
    hooks = runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, capabilities=None,
        epochs=ContextEpochs(config_epoch=EPOCH), store=store,
    )
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:preview", 2, "A separate investigation.")
        pin = "hyp:preview@1"
        open_parallel_request(tx, target=pin, delivered=status != "pending", visible=status != "withheld")
        assert hooks["resolve"](tx, CASE, HVA, pin) == pin
        assert hooks["authorize"](tx, CASE, HVA, "disclose", (ROOT, pin)) is (status == "confirmed")
