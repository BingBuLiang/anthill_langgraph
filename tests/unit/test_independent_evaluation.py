"""Transaction admission regressions; Mock SDK/Case wire checks live in the integration suite."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest

from anthill.case.records import CaseRecord, CaseStatus, DiagnosisGoal, TaskContract
from anthill.case.results import admit_finish, propose_result
from anthill.contracts.errors import ContractViolation
from anthill.agents.registry import AgentRoleRegistry
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.evidence.receipts import Receipt, retained_span_id
from anthill.evidence.records import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.references import evidence_pin
from anthill.evidence.status import EvidenceOrigin
from anthill.host.report_authority import formal_reports, validate_report
from anthill.host.executor import runtime_hooks
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI, STATIC_REPLAY_CONFIGURATION, ReadRequest
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
)

CASE = "case:report"
ROOT = "diagnosis.general"
HVA = "diagnosis.verifier"
REQUEST = "r:one"
TARGET = "hyp:one@1"
FACT = "ev:observation:state"
EPOCH = "config:fixture"


def submit_hypothesis(tx, reference, version, text, rationale="The record explains the symptom."):
    proposal = CognitionCommit(
        case_id=CASE,
        producer=Producer(role="diagnosis.general", instance_handle=ROOT),
        invocation="turn",
        tool_call_id=f"commit-{version}-{reference}",
        request_digest="digest",
        explanations={reference: rationale},
        hypotheses=(
            Hypothesis(
                ref=reference,
                version=version,
                producer=Producer(role="diagnosis.general", instance_handle=ROOT),
                mechanism=text,
                fault_targets=("EXAMPLE",),
            ),
        ),
    )
    tx.record(CASE, kind="cognition_committed", payload=proposal.model_dump(mode="json"))


@pytest.fixture
def authority(tmp_path, request):
    store = SQLiteDomainStore(tmp_path / "case.db")
    variant = getattr(request, "param", None)
    operations = {"READ_STATUS"}
    if variant == "archived-config":
        operations.add(READ_CLI)
    task = TaskContract(
        question="Check the record.",
        goal=variant if isinstance(variant, DiagnosisGoal) else DiagnosisGoal.single_symptom("Missing entry."),
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset(operations),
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
        tx.add_message(CASE, REQUEST, "REQUEST", ROOT, HVA, "Review the mechanism.", [], targets=[TARGET])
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
    topology_basis=dict, confirm=True, disclose=True, accepted=True,
):
    args = {"reviews": [dict(
        target_ref=target, coverage=coverage, verdict=verdict,
        references=[] if verdict == "UNDETERMINED" else [evidence],
        reason="The selected state supports the specifically named proposition.",
    )]}
    body = validate_report(tx, CASE, actor, request, args,
                           resolve=lambda _, case, who, ref: ref, topology_basis=topology_basis)
    caller, _ = tx.relations(CASE)[request]
    identity = f"m:{request.removeprefix('r:')}"
    tx.add_message(
        CASE, identity, "REPORT", actor, caller, body, [], request
    )
    if accepted:
        tx.record(CASE, kind="action", actor=actor, name="report", outcome="ACCEPTED",
                  request_id=request, message_id=identity, turn="hva-turn", ordinal=len(tx.actions(CASE, "hva-turn")))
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
            references={str(seq): [target] if disclose else []},
        )
    return identity


def single_proposal(target, refs, location=None):
    location = location or {
        "device": "EXAMPLE", "object": "state record",
        "references": [FACT], "fault_kind": "OPERATIONAL",
    }
    return {
        "kind": "CONCLUDE",
        "summary": "Observed state explains the missing entry.",
            "hypothesis": target,
            "reports": list(refs),
            "locations": location if isinstance(location, list) else [location],
        "basis": [FACT],
        "explained_symptoms": [
            dict(
                symptom="symptom-1",
                explanation="The observed state denied the recorded operation.",
            )
        ],
    }


def finish(
    tx, refs, *, target=TARGET, other_refs=None, location=None, extra=None, topology_basis=None,
):
    actions = [single_proposal(target, refs, location)]
    if other_refs is not None:
        actions.append(single_proposal("hyp:two@1", other_refs, location))
    candidates = [propose_result(tx, CASE, ROOT, item | (extra or {}), topology_basis=topology_basis)
                  for item in actions]
    return admit_finish(
        tx,
        CASE,
        ROOT,
        "The documented status explains the missing entry.",
        candidates,
        ("root-turn", "finish"), topology_basis=topology_basis,
    )


def test_exact_review_schema_and_directional_evidence(authority):
    from anthill.communication.messages import validate_action
    store, _ = authority
    review = dict(target_ref=TARGET, coverage="FULL_MECHANISM", verdict="SUPPORTED",
                  references=[], reason="Unsubstantiated.")
    args = dict(request_id=REQUEST, reviews=[review])
    assert validate_action("report", args) == args
    with pytest.raises(ValueError):
        validate_action("report", dict(args, reviews=[dict(review, producer=ROOT)]))
    with store.transaction() as tx, pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
        validate_report(tx, CASE, HVA, REQUEST, args, resolve=lambda *a: a[-1])


def test_current_independent_report_binds_confirmed_report_and_evidence(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        result = finish(tx, [ref])
        assert result.evidence_ids == (FACT,)
        assert result.proposal.report_refs == (ref,)
        assert result.basis_bindings[-1].reference == ref
        assert tx.get(CASE).diagnosis_result is None, "Admission alone never writes a result"
        tx.complete(CASE, ROOT, result, ("root-turn", "finish"))
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.get(CASE).diagnosis_result == result


@pytest.mark.parametrize(
    "coverage,verdict,error",
    [
        ("PARTIAL", "SUPPORTED", "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"),
        ("FULL_MECHANISM", "PROVISIONAL", "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"),
        ("FULL_MECHANISM", "UNDETERMINED", "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"),
        ("FULL_MECHANISM", "REFUTED", "RCA_CONTESTED_MECHANISM"),
    ],
)
def test_non_support_can_report_but_cannot_complete(authority, coverage, verdict, error):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage=coverage, verdict=verdict)
        with pytest.raises(ContractViolation, match=error):
            finish(tx, [ref])
        assert tx.get(CASE).status == CaseStatus.RUNNING


def test_missing_or_fabricated_report_preserves_delegation(authority):
    store, evidence = authority
    with store.transaction() as tx:
        for pins in ([], ["m:made-up"]):
            with pytest.raises(ContractViolation, match="REPORT_REVIEWS_REQUIRED"):
                validate_report(tx, CASE, HVA, REQUEST, {"references":pins}, resolve=None)
        with pytest.raises(ContractViolation, match="REPORT_REQUIRES_FORMAL_REQUEST"):
            assess(tx, evidence, actor=ROOT)
        submit_hypothesis(tx, "hyp:wrong", 1, "A different mechanism.")
        with pytest.raises(ContractViolation, match="REPORT_TARGET_MISMATCH"):
            assess(tx, evidence, target="hyp:wrong@1")
        assert tx.relations(CASE) == {REQUEST: (ROOT, HVA)}


@pytest.mark.parametrize("confirm,disclose", [(False, True), (True, False)])
def test_undelivered_or_withheld_report_cannot_complete(authority, confirm, disclose):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, confirm=confirm, disclose=disclose)
        with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref])


def test_t15_old_report_never_upgrades_after_mechanism_change(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        payload = next(e["payload"] for e in tx.diagnosis_events(CASE)
                       if e["kind"] == "cognition_committed")
        tx.record(CASE, kind="cognition_committed", payload={
            **payload, "tool_call_id": "explain-again",
            "explanations": {"hyp:one": "Additional details on the same observation."},
        })
        assert finish(tx, [ref]).evidence_ids == (FACT,)
        submit_hypothesis(
            tx,
            "hyp:one",
            2,
            "Another cause explains the missing entry.",
        )
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=["hyp:one@2"])
        with pytest.raises(ContractViolation, match="RCA_REPORT_TARGET_MISMATCH"):
            finish(tx, [ref], target="hyp:one@2")


@pytest.mark.parametrize("invalidate", [True, False])
def test_inapplicable_evidence_cannot_be_bypassed_by_delivery(authority, invalidate):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        if invalidate:
            tx.mark_evidence_invalid(CASE, FACT, "Replaced source.")
        else:
            tx.record(CASE, kind="runtime_epochs", config_epoch="new-epoch")
        with pytest.raises(ContractViolation, match="EVIDENCE_NOT_FOUND|EVIDENCE_STALE"):
            finish(tx, [ref])


@pytest.mark.parametrize("coverage", ["FULL_MECHANISM", "PARTIAL"])
def test_lawful_refutation_blocks_support_even_when_refutation_not_delivered(authority, coverage):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        second = open_parallel_request(tx, target=TARGET, delivered=True)
        assess(tx, evidence, verdict="REFUTED", coverage=coverage, request=second, confirm=False)
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            finish(tx, [ref])


def test_failed_admission_keeps_other_open_requests_and_owner(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage="PARTIAL")
        tx.add_instance(CASE, "diagnosis.scoping")
        tx.add_message(
            CASE, "r:other", "REQUEST", ROOT, "diagnosis.scoping", "Independent task.", []
        )
        tx.open_request(CASE, "r:other", ROOT, "diagnosis.scoping")
        before = tx.get(CASE), tx.relations(CASE), tx.instances(CASE), tx.execution(CASE)
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            finish(tx, [ref])
        assert before == (tx.get(CASE), tx.relations(CASE), tx.instances(CASE), tx.execution(CASE))


def test_partial_finish_preserves_adopted_report_without_upgrading_it(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage="PARTIAL")
        saved = propose_result(tx, CASE, ROOT, {
            "kind": "PARTIAL", "summary": "A premise is supported.", "reports": {TARGET: [ref]},
            "unresolved": ["The full mechanism remains unconfirmed."],
        })
        result = admit_finish(tx, CASE, ROOT, "Close.", [saved], ("root-turn", "finish"))
        assert result.proposal.decision.value == "PARTIAL"
        assert result.proposal.report_refs == (ref,)
        assert result.proposal.reports_by_target == {TARGET: (ref,)}


def test_finish_does_not_substitute_another_delivered_full_support(authority):
    store, evidence = authority
    with store.transaction() as tx:
        fact = tx.evidence(CASE)[0].model_copy(update={"evidence_id": "ev:observation:review"})
        tx.append_evidence(fact)
        pin = f"{fact.evidence_id}@{evidence_pin(fact)}"
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[pin])
        other = assess(tx, evidence)
        chosen = assess(tx, pin, request=open_parallel_request(tx, target=TARGET, delivered=True))
        ambiguous = single_proposal(TARGET, [chosen])
        del ambiguous["reports"]
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            propose_result(tx, CASE, ROOT, ambiguous)
        saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [chosen]))
    with store.transaction() as tx:
        result = admit_finish(tx, CASE, ROOT, "Close.", [saved], ("root-turn", "finish"))
        assert result.proposal.report_refs == (chosen,)
    with store.transaction() as tx:
        tx.mark_evidence_invalid(CASE, fact.evidence_id, "Review source withdrawn.")
    with store.transaction() as tx:
        error = "RCA_REPORT_NOT_CITED_OR_DELIVERED"
        with pytest.raises(ContractViolation, match=error) as rejected:
            admit_finish(tx, CASE, ROOT, "Close.", [saved], ("root-turn", "finish"))
        assert rejected.value.details["result_ref"] == saved
        assert finish(tx, [other]).proposal.report_refs == (other,)


def test_no_aggregation_of_partial_reports(authority):
    store, evidence = authority
    with store.transaction() as tx:
        second = open_parallel_request(tx, target=TARGET, delivered=True)
        refs = [assess(tx, evidence, coverage="PARTIAL", request=r) for r in (REQUEST, second)]
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            finish(tx, refs)


@pytest.mark.parametrize("authority", [
    DiagnosisGoal.single_symptom("Missing entry."),
    DiagnosisGoal.model_validate({"symptoms": [
        {"symptom_id": "symptom-1", "description": "Missing entry."},
        {"symptom_id": "symptom-2", "description": "Blocked operation."},
    ]}),
], indirect=True)
@pytest.mark.parametrize("coverage", ["FULL_MECHANISM", "PARTIAL"])
def test_t40_multiple_mechanisms_require_independent_support_per_exact_version(authority, coverage):
    store, evidence = authority
    with store.transaction() as tx:
        first = assess(tx, evidence)
        submit_hypothesis(tx, "hyp:two", 1, "A second mechanism.")
        second_target = "hyp:two@1"
        second_request = "r:second"
        tx.record(
            CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[second_target]
        )
        tx.add_message(
            CASE, second_request, "REQUEST", ROOT, HVA, "Review another mechanism.", [], targets=[second_target]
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
            tx, evidence, target=second_target, coverage=coverage, request=second_request
        )
        if coverage == "PARTIAL":
            with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
                finish(tx, [first], other_refs=[second])
        elif len(tx.get(CASE).task.goal.symptoms) == 2:
            a = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [first]))
            with pytest.raises(ContractViolation, match="RCA_UNEXPLAINED_SYMPTOMS"):
                admit_finish(tx, CASE, ROOT, "Close.", [a], ("root-turn", "finish"))
            action = single_proposal(second_target, [second])
            action["explained_symptoms"][0]["symptom"] = "symptom-2"
            b = propose_result(tx, CASE, ROOT, action)
            result = admit_finish(tx, CASE, ROOT, "Close.", [a, b, a], ("root-turn", "finish"))
            assert result.proposal.explained_symptoms == ("symptom-1", "symptom-2")
            assert len(result.proposal.locations) == 2
        else:
            result = finish(tx, [first], other_refs=[second])
            assert result.proposal.symptom_explanations[0].hypotheses == ("hyp:one", "hyp:two")
            assert len(result.proposal.locations) == 2


def test_faked_report_without_native_execution_cannot_be_adopted(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, accepted=False)
        assert not list(formal_reports(tx, CASE))
        with pytest.raises(ContractViolation, match="REPORT_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref])


def test_unreceived_material_cannot_be_used_even_with_a_resolver(authority):
    store, evidence = authority
    with store.transaction() as tx:
        # An exact resolvable source is still not evidence read by this producer.
        incomplete = f"{evidence}altered"
        with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
            assess(tx, incomplete)


@pytest.mark.parametrize(
    "mode,error",
    [
        ("delivered", None),
        ("undelivered", "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ("wrong-device", "FAULT_LOCATION_DEVICE_MISMATCH"),
    ],
)
@pytest.mark.parametrize("authority", ["archived-config"], indirect=True)
def test_t39_config_locations_freeze_only_valid_sources(authority, mode, error):
    store, evidence = authority
    now = datetime.now(UTC)
    raw_lines = (
        b"interface EXAMPLE\n", b" description archive-label\n",
        b"interface OTHER\n", b" description second\n", b"end\n",
    )
    data = b"".join(raw_lines)
    digest = store.raw_outputs(CASE).put(data)
    raw = RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data), capture_complete=True)
    command = "show running-config"
    request = ReadRequest(
        request_id="config", case_id=CASE, device="EXAMPLE", operation=READ_CLI,
        args={"command": command},
    )
    source = ObservationRecord(
        observation_id="cfg", request_id="config", case_id=CASE, device="EXAMPLE",
        operation=READ_CLI, status="SUCCEEDED", request=request, collected_at=now,
        raw_archive_status="AVAILABLE", raw_output_refs=(raw,),
        payload={"config_epoch": EPOCH, "source": "CTBENCH_STATIC_REPLAY",
                 "command_family": STATIC_REPLAY_CONFIGURATION, "executed_command": command},
    )
    coverage = Coverage(domain="EXAMPLE/config", completeness="UNKNOWN", negative_proof="OPEN_WORLD")
    record = EvidenceRecord(
        evidence_id="ev:cfg:raw-cli", observation_id=source.observation_id, case_id=CASE,
        subject_key="EXAMPLE/raw-config", fact={"kind": "raw_cli"}, coverage=coverage,
        version=VersionAnchor(observed_at=now, config_epoch=EPOCH),
        origin=EvidenceOrigin.OBSERVED_STATE, capability=READ_CLI, parser_version="fixture",
    )
    # Existing derived evidence is still usable as a historical basis and keeps its identity.
    historical = record.model_copy(update={
        "evidence_id": "ev:cfg:entry", "subject_key": "EXAMPLE/label",
        "fact": {"kind": "config_entry", "label": "archive-label"},
        "origin": EvidenceOrigin.EXPLICIT_CONFIG,
        "source_config_digest": "sha256:" + "f" * 64,
        "source_span": ConfigPath(
            blocks=("interface EXAMPLE", "description archive-label"),
            section="interfaces", view="config", line_start=2, line_end=2,
            raw_line_start=2, raw_line_end=2,
        ),
    })
    with store.transaction() as tx:
        tx.append_observation(source)
        tx.append_evidence(record)
        tx.append_evidence(historical)

        def retain(index):
            start = len(b"".join(raw_lines[:index]))
            end = start + len(raw_lines[index])
            receipt = Receipt(
                case_id=CASE, observation_id=source.observation_id, stream="stdout",
                start=start, end=end, blob_digest=digest, slice_digest=sha256(data[start:end]).hexdigest(),
                raw_ref=raw, epoch_match="MATCH", epochs=(EPOCH, None), task_revision=tx.get(CASE).revision,
            )
            span, _ = tx.retain_span(CASE, EvidenceSpan(
                span_id=retained_span_id(receipt), observation_id=source.observation_id, stream="stdout",
                start_byte=start, end_byte=end, blob_digest=digest, slice_digest=receipt.slice_digest,
                retained_by=ROOT, receipt_id=f"fixture:{index}",
            ))
            return span

        first, second = retain(1), retain(3)
        delivered = [first.span_id, second.span_id] if mode != "undelivered" else [second.span_id]
        tx.record(
            CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
            refs=[*delivered, f"{historical.evidence_id}@{evidence_pin(historical)}"],
            raw_spans=delivered,
        )
        ref = assess(tx, evidence)
        location = {
            "device": "OTHER" if mode == "wrong-device" else "EXAMPLE",
            "object": "Natural-language diagnosis at the first interface",
            "references": [first.span_id], "fault_kind": "INCORRECT",
        }
        if error:
            with pytest.raises(ContractViolation, match=error):
                finish(tx, [ref], location=location)
        else:
            other = location | {"object": "A second location", "references": [second.span_id]}
            result = finish(tx, [ref], location=[location, other],
                            extra={"basis": [FACT, historical.evidence_id]})
            assert [item.object for item in result.proposal.locations] == [location["object"], other["object"]]
            assert result.proposal.locations_by_target == {"hyp:one": (0, 1)}
            tx.complete(CASE, ROOT, result, ("root-turn", "finish"))
            assert tx.get(CASE).diagnosis_result == result
            binding = result.source_bindings[first.span_id]
            assert binding.span == first and result.source_bindings[second.span_id].span == second
            assert binding.stdout_digest == digest and binding.source_config_digest is None
            [old_binding] = [
                source for source in result.source_bindings.values()
                if source.evidence_id == historical.evidence_id
            ]
            assert old_binding.source_config_digest == historical.source_config_digest
            assert old_binding.config_path == historical.source_span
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
            claims=(
                Claim(ref=subject.ref, statement="Clear finding.", producer=producer, version=1),
            ),
            relations=(
                Relation(
                    target=subject,
                    producer=producer,
                    relation="GROUNDS",
                    source=BoundRef(ref=fact, version=stamp),
                ),
            ),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        exact = f"{subject.ref}@{subject.version}"
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[exact])
        ref = assess(tx, exact)
        if revise_after_assessment:
            updated = commit.model_copy(
                update={
                    "claims": (
                        commit.claims[0].model_copy(
                            update={"version": 2, "statement": "Different evidence."}
                        ),
                    ),
                    "relations": (),
                    "tool_call_id": "edit",
                }
            )
            tx.record(CASE, kind="cognition_committed", payload=updated.model_dump(mode="json"))
            with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
                finish(tx, [ref])
        else:
            result = finish(tx, [ref])
            assert result.evidence_ids == (FACT,)
            event = tx.message(CASE, ref, include_basis=True)
            assert event["reviews"][0]["references"] == [exact]
            assert event["claim_basis"][exact] == {"claims": [exact], "evidence": [evidence]}


def test_t48_host_commit_delivery_and_replay(authority):
    from anthill.host.cognition import commit_cognition
    from anthill.host.decision_sources import evidence_source
    from anthill.reasoning.graph import EpistemicState
    from anthill.reasoning.proposals import RecordClaims
    from anthill.infrastructure.diagnosis_graph_export import cognition_view

    store, evidence = authority

    def material(tx, case_id, ref):
        row, _, _ = evidence_source(tx, case_id, ref)
        return f"{row.evidence_id}@{evidence_pin(row)}"

    def write(tx, source):
        action = RecordClaims.model_validate(
            dict(claims=[dict(name="c", statement="Closed.", sources=[source])])
        )
        return commit_cognition(tx, CASE, ROOT, action, material=material, topology_basis=dict)

    with store.transaction() as tx:
        tx.save_reply(CASE, "root-turn", dict(tool_calls=[dict(id="tool:c")]))
        with pytest.raises(ContractViolation):
            write(tx, FACT + "@old")
        with pytest.raises(ContractViolation):
            write(tx, "ev:foreign")
        assert write(tx, FACT) == write(tx, FACT)
        with pytest.raises(ContractViolation, match="COGNITION_CALL_CONFLICT"):
            write(tx, evidence)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert len([e for e in events if e["kind"] == "cognition_committed"]) == 2
        graph = EpistemicState.from_events(CASE, events)
        [edge] = graph.relations
        assert (
            edge.producer.instance_handle == ROOT
            and edge.source.version == evidence.partition("@")[2]
        )
        view = cognition_view(graph, lambda ref, field: edge.source.version)
        assert view["relations"][0]["ref"] == edge.ref
        assert {r["kind"] for r in view["nodes"]} == {"claim", "hypothesis", "evidence"}


def test_t46_delivered_claim_with_only_refuting_material_cannot_supply_support(authority):
    store, evidence = authority
    with store.transaction() as tx:
        actor = Producer(role="diagnosis.general", instance_handle=ROOT)
        subject = BoundRef(ref="claim:counter", version=1)
        commit = CognitionCommit(
            case_id=CASE,
            producer=actor,
            invocation="turn",
            tool_call_id="counter",
            request_digest="counter",
            claims=(Claim(ref=subject.ref, version=1, statement="Open.", producer=actor),),
            relations=(
                Relation(
                    source=BoundRef(ref=FACT, version=evidence.split("@")[1]),
                    target=subject,
                    relation="REFUTES",
                    reason="Closed.",
                    producer=actor,
                ),
            ),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        tx.record(
            CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=["claim:counter@1"]
        )
        with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
            assess(tx, "claim:counter@1")


@pytest.mark.parametrize("producer_received", [True, False])
def test_shared_claim_checks_original_delivery_without_granting_source_access(
    authority, producer_received
):

    store, evidence = authority
    with store.transaction() as tx:
        fact = tx.evidence(CASE)[0].model_copy(
            update={"evidence_id": "ev:observation:extra", "subject_key": "extra"}
        )
        tx.append_evidence(fact)
        pin = f"{fact.evidence_id}@{evidence_pin(fact)}"
        if producer_received:
            tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[pin])
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        claim = Claim(ref="claim:shared", statement="Closed.", version=1, producer=producer)
        edge = Relation(
            source=BoundRef(ref=fact.evidence_id, version=evidence_pin(fact)),
            target=BoundRef(ref=claim.ref, version=1),
            relation="GROUNDS",
            producer=producer,
        )
        commit = CognitionCommit(
            case_id=CASE,
            producer=producer,
            invocation="root-turn",
            tool_call_id="shared",
            request_digest="shared",
            claims=(claim,),
            relations=(edge,),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        tx.record(
            CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=["claim:shared@1"]
        )
        if producer_received:
            ref = assess(tx, "claim:shared@1")
            assert fact.evidence_id in finish(tx, [ref]).evidence_ids
        else:
            with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
                assess(tx, "claim:shared@1")
        assert pin not in material_delivered(tx, CASE, HVA)


@pytest.mark.parametrize(
    "authority",
    [
        DiagnosisGoal.model_validate(
            {
                "symptoms": [
                    {"symptom_id": "symptom-1", "description": "Missing entry."},
                    {"symptom_id": "symptom-2", "description": "Blocked operation."},
                ]
            }
        )
    ],
    indirect=True,
)
def test_one_mechanism_two_explicit_symptoms_and_export(authority, tmp_path):
    import json

    from anthill.infrastructure.diagnosis_graph_export import export_graphs

    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        with pytest.raises(ContractViolation, match="RCA_UNEXPLAINED_SYMPTOMS"):
            finish(tx, [ref])
        explanations = [
            dict(symptom=f"symptom-{i}", explanation=text)
            for i, text in enumerate(("Entry not installed.", "Closed state blocks operation."), 1)
        ]
        result = finish(tx, [ref], extra={"explained_symptoms": explanations})
        assert result.proposal.explained_symptoms == ("symptom-1", "symptom-2")
        tx.complete(CASE, ROOT, result, ("root-turn", "finish"))
    assert export_graphs(store.path, CASE, tmp_path) == {}
    exported = json.loads((tmp_path / "cognition_graph.json").read_text())
    assert exported["diagnosis_result"] == result.model_dump(mode="json")
    assert exported["cognition_graph"]["nodes"][0]["version_ref"] == TARGET


@pytest.mark.parametrize("relation", ["SUPPORTS", "REFUTES"])
def test_relation_adoption_and_counterevidence(authority, relation):
    store, evidence = authority
    with store.transaction() as tx:
        if relation == "REFUTES":
            ref = assess(tx, evidence)
            saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [ref]))
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        edge = Relation(
            source=BoundRef(ref=FACT, version=evidence_pin(tx.evidence(CASE)[0])),
            target=BoundRef(ref="hyp:one", version=1),
            relation=relation,
            reason="Observed state.",
            producer=producer,
        )
        commit = CognitionCommit(
            case_id=CASE,
            producer=producer,
            invocation="root-turn",
            tool_call_id="edge",
            request_digest="edge",
            relations=(edge,),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        if relation == "REFUTES":
            with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
                finish(tx, [ref])
            with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM") as rejected:
                admit_finish(tx, CASE, ROOT, "Close", [saved], ("root-turn", "finish"))
            assert rejected.value.details["repair"] == "reasoning"
            assert rejected.value.details["result_ref"] == saved
        else:
            # E11. Even a current SUPPORTS edge cannot confer independent support.
            with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
                finish(tx, ["m:unsubmitted"])
            ref = assess(tx, evidence)
            with pytest.raises(ContractViolation, match="RCA_RELATION_NOT_CURRENT_OR_DELIVERED"):
                finish(tx, [ref], extra={"relation_refs": [edge.ref]})
            tx.record(
                CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[edge.ref]
            )
            assert finish(
                tx, [ref], extra={"relation_refs": [edge.ref]}
            ).proposal.relation_refs == (edge.ref,)


def test_mixed_claim_report_loses_withdrawn_topology_basis(authority):
    from anthill.topology.versions import topology_version
    from anthill.host.report_authority import current_reports
    from anthill.reasoning.graph import EpistemicState

    store, evidence = authority
    with store.transaction() as tx:
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        subject = BoundRef(ref="claim:mixed", version=1)
        fact, stamp = evidence.split("@")
        basis = {"topology:node:port": {"device": "EXAMPLE"}}
        structure = BoundRef(ref="topology:node:port", version=topology_version(basis["topology:node:port"]))
        commit = CognitionCommit(
            case_id=CASE, producer=producer, invocation="hva-turn", tool_call_id="mixed",
            request_digest="mixed", claims=(Claim(ref=subject.ref, statement="Mixed", producer=producer, version=1),),
            relations=tuple(Relation(target=subject, producer=producer, relation="GROUNDS", source=source)
                            for source in (BoundRef(ref=fact, version=stamp), structure)),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn",
                  refs=["claim:mixed@1", f"{structure.ref}@{structure.version}"])
        ref = assess(tx, "claim:mixed@1", topology_basis=lambda: basis)
        state = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE))
        assert (ref, TARGET) in current_reports(tx, CASE, ROOT, state, topology_version=lambda key: topology_version(basis[key]))
        assert finish(tx, [ref], topology_basis=lambda _: basis).evidence_ids == (FACT,)
        basis.clear()
        assert not current_reports(tx, CASE, ROOT, state)
        assert len(state.relations) == 2
        with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref], topology_basis=lambda _: basis)


def test_claim_refutation_requires_applicable_source_at_finish(authority):
    store, evidence = authority
    with store.transaction() as tx:
        support = assess(tx, evidence)
        other = tx.evidence(CASE)[0].model_copy(update={
            "evidence_id": "ev:counter", "subject_key": "opposing finding", "fact": {"open": True},
        })
        tx.append_evidence(other)
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        subject = BoundRef(ref="claim:counter", version=1)
        source = BoundRef(ref=other.evidence_id, version=evidence_pin(other))
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
                  refs=[f"{source.ref}@{source.version}"])
        commit = CognitionCommit(
            case_id=CASE, producer=producer, invocation="root-turn", tool_call_id="counter",
            request_digest="counter",
            claims=(Claim(ref=subject.ref, statement="Counterexample", version=1, producer=producer),),
            relations=(
                Relation(source=source, target=subject, relation="GROUNDS", producer=producer),
                Relation(source=subject, target=BoundRef(ref="hyp:one", version=1),
                         relation="REFUTES", reason="Opposing state", producer=producer),
            ),
        )
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            finish(tx, [support])
        tx.mark_evidence_invalid(CASE, other.evidence_id, "Withdrawn counter observation")
        assert finish(tx, [support]).evidence_ids == (FACT,)


def test_recovery_distinguishes_invalidated_and_missing_evidence(authority):
    from anthill.host.cognition import recover_cognition

    store, evidence = authority
    with store.transaction() as tx:
        tx.save_reply(CASE, "root-turn", {"tool_calls": [{"id": "original"}, {"id": "corrupt"}]})
        tx.end_turn(CASE, "root-turn")
        tx.claim_turn(CASE, ROOT, "turn")
        tx.save_reply(CASE, "turn", {"tool_calls": [{"id": "commit-1-hyp:one"}]})
        tx.end_turn(CASE, "turn")
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        edge = Relation(source=BoundRef(ref=FACT, version=evidence.split("@")[1]),
                        target=BoundRef(ref="hyp:one", version=1), relation="GROUNDS", producer=producer)
        commit = CognitionCommit(case_id=CASE, producer=producer, invocation="root-turn",
                                 tool_call_id="original", request_digest="fixture", relations=(edge,))
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        tx.mark_evidence_invalid(CASE, FACT, "Historical")
        assert recover_cognition(tx, CASE).relations == (edge,)
        damaged = commit.model_dump(mode="json")
        damaged["tool_call_id"] = "corrupt"
        damaged["relations"][0]["source"]["ref"] = "ev:missing"
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
                  refs=[f"ev:missing@{edge.source.version}"])
        tx.record(CASE, kind="cognition_committed", payload=damaged)
        with pytest.raises(ContractViolation, match="COGNITION_SOURCE_CORRUPT"):
            recover_cognition(tx, CASE)


def test_explicit_request_binds_only_its_delivered_target(authority):
    store, evidence = authority
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:two", 1, "Another investigation.")
        second = open_parallel_request(tx, target="hyp:two@1", delivered=True)
        first_ref = assess(tx, evidence)
        second_ref = assess(tx, evidence, target="hyp:two@1", request=second)
        assessments = {m["message_id"]: m["request_id"] for m in formal_reports(tx, CASE)}
        assert assessments == {first_ref: REQUEST, second_ref: second}


@pytest.mark.parametrize("other", ["delivered", "pending", "withheld", "wrong_actor"])
def test_identical_requests_never_guess_the_report_target(authority, other):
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
        with pytest.raises(ContractViolation, match="REPORT_REVIEWS_REQUIRED"):
            validate_report(tx, CASE, HVA, second, {"references":[first]}, resolve=None)
        assert before == tx.diagnosis_events(CASE)
        if other == "delivered":
            other_ref = assess(tx, evidence, request=second)
            assert [(m["message_id"], m["request_id"]) for m in formal_reports(tx, CASE)] == [
                (first, REQUEST), (other_ref, second)]
        else:
            with pytest.raises(ContractViolation, match="REPORT_REQUEST_NOT_DELIVERED"):
                assess(tx, evidence, request=second)
            assert before == tx.diagnosis_events(CASE)
        assert set(tx.relations(CASE)) == (set() if other == "delivered" else {second})


@pytest.mark.parametrize("issue", ["closed", "different_case", "wrong_role", "inactive", "version", "superseded"])
def test_invalid_request_association_has_no_domain_writes(authority, issue):
    store, evidence = authority
    with store.transaction() as tx:
        actor, request, target = HVA, REQUEST, TARGET
        error = "REPORT_REQUIRES_FORMAL_REQUEST"
        if issue == "closed":
            ref = assess(tx, evidence)
        elif issue == "different_case":
            case = "case:unrelated"
            tx.create(CaseRecord(case_id=case, task=tx.get(CASE).task))
            tx.add_instance(case, ROOT)
            tx.add_instance(case, HVA)
            request = "r:foreign"
            tx.add_message(case, request, "REQUEST", ROOT, HVA, "Review the other case.", [], targets=[TARGET])
            tx.open_request(case, request, ROOT, HVA)
        elif issue == "wrong_role":
            actor = ROOT
        elif issue == "inactive":
            assert tx.change_status(CASE, HVA, "RUNNING", "DONE")
        elif issue == "superseded":
            submit_hypothesis(tx, "hyp:one", 2, "A new explanation replaces the original.")
            error = "REPORT_TARGET_MISMATCH"
        else:
            target = "hyp:one@2"
            error = "REPORT_TARGET_MISMATCH"
        before = tx.changes
        with pytest.raises(ContractViolation, match=error):
            assess(tx, evidence, actor=actor, request=request, target=target)
        assert tx.changes == before
        if issue == "closed":
            assert finish(tx, [ref]).proposal.report_refs == (ref,)


def test_ordinary_report_cannot_adopt_another_request_report(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        ordinary = open_parallel_request(tx, target=evidence, delivered=True)
        validate_report(tx, CASE, HVA, ordinary, {"content": "Ordinary"}, resolve=None)
        before = tx.changes
        with pytest.raises(ContractViolation, match="REPORT_REQUIRES_FORMAL_REQUEST"):
            validate_report(tx, CASE, HVA, ordinary, {"reviews": tx.message(CASE, ref)["reviews"]}, resolve=None)
        assert tx.changes == before and set(tx.relations(CASE)) == {ordinary}


def open_parallel_request(tx, *, target, delivered, visible=True, delivered_by=HVA):
    request_id = "r:parallel"
    formal = target.startswith(("hyp:", "claim:"))
    tx.add_message(CASE, request_id, "REQUEST", ROOT, HVA, "Review one task.",
                   [] if formal else [target], targets=[target] if formal else [])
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
        with pytest.raises(ContractViolation, match="REPORT_REQUEST_NOT_DELIVERED"):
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
        submit_hypothesis(tx, "hyp:preview", 1, "A separate investigation.")
        pin = "hyp:preview@1"
        open_parallel_request(tx, target=pin, delivered=status != "pending", visible=status != "withheld")
        assert hooks["resolve"](tx, CASE, HVA, pin) == (None if status == "withheld" else pin)
        assert hooks["authorize"](tx, CASE, HVA, "disclose", (ROOT, pin)) is (status == "confirmed")
        delivered_pins = material_delivered(tx, CASE, HVA)
        assert (pin in delivered_pins) is (status == "confirmed")


@pytest.mark.parametrize("delivered_to_producer", [False, True])
def test_shared_claim_in_result_uses_producer_delivery(authority, delivered_to_producer):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        fact = tx.evidence(CASE)[0].model_copy(update={"evidence_id": "ev:observation:private"})
        tx.append_evidence(fact)
        pin = f"{fact.evidence_id}@{evidence_pin(fact)}"
        if delivered_to_producer:
            tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[pin])
        producer = Producer(role=HVA, instance_handle=HVA)
        claim = Claim(ref="claim:shared", statement="Independent observation.", version=1, producer=producer)
        edge = Relation(source=BoundRef(ref=fact.evidence_id, version=evidence_pin(fact)),
                        target=BoundRef(ref=claim.ref, version=1), relation="GROUNDS", producer=producer)
        commit = CognitionCommit(case_id=CASE, producer=producer, invocation="hva-turn",
                                 tool_call_id="shared", request_digest="shared", claims=(claim,), relations=(edge,))
        tx.record(CASE, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=["claim:shared@1"])
        action = single_proposal(TARGET, [ref]) | {"basis": ["claim:shared@1"]}
        if delivered_to_producer:
            saved = propose_result(tx, CASE, ROOT, action)
            result = admit_finish(tx, CASE, ROOT, "Close.", [saved], ("root-turn", "finish"))
            assert fact.evidence_id in result.evidence_ids
        else:
            with pytest.raises(ContractViolation, match="CLAIM_SOURCE_NOT_DELIVERED"):
                propose_result(tx, CASE, ROOT, action)
            assert not any(row["kind"] == "result_proposed" for row in tx.diagnosis_events(CASE))
        assert pin not in material_delivered(tx, CASE, ROOT)
