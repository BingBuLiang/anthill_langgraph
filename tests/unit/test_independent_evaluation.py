"""Transaction admission regressions; Mock SDK/Case wire checks live in the integration suite."""

from datetime import UTC, datetime

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseRecord, CaseStatus, DiagnosisGoal, OutputSpec, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.evidence.pool import register_span
from anthill.evidence.observations import ContextEpochs
from anthill.host.executor import runtime_hooks
from anthill.host.history import material_delivered
from anthill.host.history import formal_reports
from anthill.host.report_authority import validate_report
from anthill.host.results import admit_finish, propose_result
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
ROOT = "A1"
HVA = "A2"
REQUEST = "r:one"
TARGET = "hyp:one@1"
FACT = "E1"
EPOCH = "config:fixture"


def add_agents(tx, case):
    tx.add_task(case, "T0", ())
    for role, expected in (("diagnosis.general", ROOT), ("diagnosis.verifier", HVA)):
        assert tx.add_instance(case, role, task_id="T0", fingerprint="fixture",
                               hypothesis_id="hyp:one" if expected == HVA else None) == expected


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
    tx.record(CASE, kind="cognition_committed", task_id="T0", payload=proposal.model_dump(mode="json"))


def show_windows(tx, actor, turn, *spans):
    """A successful input with raw windows, independently of any E ID receipt."""
    from hashlib import sha256

    from anthill.host.history import record_reply

    tx.claim_turn(CASE, actor, turn)
    resident, pins = [], []
    for span in spans:
        oid, start, end = span.observation_id, span.start_byte, span.end_byte
        pin = f"window:{oid}:{start}:{end}"
        resident.append([oid, span.stream, start, end, pin])
        pins.append(pin)
    presentation = {"resident": resident}
    attempt = dict(actor=actor, turn=turn, attempt=1,
                   wire_sha256=sha256(repr(resident).encode()).hexdigest())
    tx.record(CASE, kind="invoked", actor=actor, turn=turn, basis={"presentation": presentation})
    tx.record(CASE, kind="provider_request", payload=dict(attempt, presentation=presentation))
    tx.record(CASE, kind="provider_response", payload=attempt)
    tx.record(CASE, kind="material_delivered", actor=actor, turn=turn, refs=pins, raw_spans=pins)
    record_reply(tx, CASE, actor, turn, {"tool_calls": []})
    tx.end_turn(CASE, turn)


@pytest.fixture
def authority(tmp_path, request):
    store = SQLiteDomainStore(tmp_path / "case.db")
    variant = getattr(request, "param", None)
    operations = {READ_CLI}
    task = TaskContract(
        question="Check the record.",
        output_spec=variant if isinstance(variant, OutputSpec) else None,
        goal=variant if isinstance(variant, DiagnosisGoal) else DiagnosisGoal.single_symptom("Missing entry."),
        readable_devices=frozenset({"EXAMPLE"}),
        allowed_operations=frozenset(operations),
    )
    new = CaseRecord(case_id=CASE, task=task)
    now = datetime.now(UTC)
    read = ReadRequest(request_id="read", case_id=CASE, device="EXAMPLE", command="show version")
    source = ObservationRecord(
        observation_id="O1",
        request_id="read",
        case_id=CASE,
        device="EXAMPLE",
        operation=READ_CLI,
        status="SUCCEEDED",
        request=read,
        collected_at=now,
    )
    evidence_ref = FACT
    data = b"observed state"
    raw = RawOutputRef(stream="stdout",digest=store.raw_outputs(CASE).put(data),
                        captured_bytes=len(data),capture_complete=True)
    source = source.model_copy(update={"raw_archive_status":"AVAILABLE","raw_output_refs":(raw,),
                               "payload":{"executed_command":read.command,"state_epoch":"state","config_epoch":EPOCH}})
    with store.transaction() as tx:
        tx.create(new)
        tx.record(CASE, kind="initialized", state_epoch="state", config_epoch=EPOCH)
        tx.replace(new.advance(CaseStatus.RUNNING), 0)
        add_agents(tx, CASE)
        tx.initialize_execution(CASE, ROOT, {})
        submit_hypothesis(tx, "hyp:one", 1, "An observed state explains the missing entry.")
        tx.append_observation(source)
        assert register_span(tx, CASE, "O1", raw, 0, data).span_id == FACT
        tx.add_message(CASE, REQUEST, "REQUEST", ROOT, HVA, {"hypothesis": TARGET, "targets": []})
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
        show_windows(tx, ROOT, "root-read", tx.span(CASE, FACT))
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
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[evidence_ref], raw_spans=[FACT])
        # This turn also creates the Claim, so keep its original call identity.
        from anthill.host.history import record_reply

        presentation = {"resident": [["O1", "stdout", 0, len(data), FACT]]}
        tx.record(CASE, kind="invoked", actor=HVA, turn="hva-turn")
        attempt = dict(actor=HVA, turn="hva-turn", attempt=1, wire_sha256=raw.digest)
        tx.record(CASE, kind="provider_request", payload=dict(attempt, presentation=presentation))
        tx.record(CASE, kind="provider_response", payload=attempt)
        record_reply(tx, CASE, HVA, "hva-turn", {"tool_calls": [{"id": f"write-{FACT}"}]})
        ground_claim(tx, FACT)
        tx.end_turn(CASE, "hva-turn")
        tx.claim_turn(CASE, ROOT, "root-turn")
        tx.record(
            CASE,
            kind="material_delivered",
            actor=ROOT,
            turn="root-turn",
            refs=[TARGET, evidence_ref], raw_spans=[FACT],
        )
    return store, evidence_ref


def ground_claim(tx, evidence):
    producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
    subject = BoundRef(ref=f"claim:source{evidence}", version=1)
    commit = CognitionCommit(
        case_id=CASE, producer=producer, invocation="hva-turn", tool_call_id=f"write-{evidence}",
        request_digest=evidence, claims=(Claim(ref=subject.ref, statement=f"Observed state {evidence}.",
                                              producer=producer, version=1),),
        relations=(Relation(target=subject, producer=producer, relation="GROUNDS",
                            source=BoundRef(ref=evidence, version=evidence), citation_receipt_ids=("hva-turn",)),),
    )
    tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
    tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[subject.ref+"@1"])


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
    args = dict(coverage=coverage, verdict=verdict,
                references=[] if verdict == "UNDETERMINED" else [evidence],
                reason="The selected state supports the specifically named proposition.")
    if evidence in {"E1", "E2"} and args["references"]:
        args["references"] = [f"claim:source{evidence}@1"]
    body = validate_report(tx, CASE, actor, request, args,
                           resolve=lambda _, case, who, ref: ref, topology_basis=topology_basis)
    caller, _ = tx.relations(CASE)[request]
    identity = f"m:{request.removeprefix('r:')}"
    tx.add_message(
        CASE, identity, "REPORT", actor, caller, body, request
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
        candidates, topology_basis=topology_basis,
    )


def commit_finish(tx, result):
    import json

    args = json.dumps({"results": [row.result_id for row in result.results]})
    turn = tx.instances(CASE)[ROOT]["turn"]
    tx.save_reply(CASE, turn, {"tool_calls": [
        {"id": "finish_diagnosis", "function": {"name": "finish_diagnosis", "arguments": args}}
    ]})
    tx.complete(CASE, ROOT, result, (turn, "finish_diagnosis"))


@pytest.mark.parametrize("coverage", ["FULL_MECHANISM", "PARTIAL"])
@pytest.mark.parametrize("verdict", ["SUPPORTED", "REFUTED", "PROVISIONAL"])
def test_exact_review_schema_and_directional_evidence(authority, coverage, verdict):
    from anthill.communication.messages import Report
    store, _ = authority
    args = dict(request_id=REQUEST, coverage=coverage, verdict=verdict,
                references=[], reason="Unsubstantiated.")
    assert Report.model_validate(args).model_dump() == args
    with pytest.raises(ValueError):
        Report.model_validate(dict(args, producer=ROOT))
    with store.transaction() as tx, pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
        validate_report(tx, CASE, HVA, REQUEST, args, resolve=lambda *a: a[-1])


def test_current_independent_report_binds_confirmed_report_and_evidence(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        result = finish(tx, [ref])
        assert result.evidence_ids == (FACT,)
        assert tuple(ref for row in result.results for refs in row.reports.values() for ref in refs) == (ref,)
        assert result.results[0].basis_bindings[-1].reference == ref
        assert tx.get(CASE).diagnosis_result is None, "Admission alone never writes a result"
        commit_finish(tx, result)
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
        if verdict == "REFUTED":
            with pytest.raises(ContractViolation, match=error) as rejected:
                action = single_proposal(TARGET, [])
                del action["reports"]
                propose_result(tx, CASE, ROOT, action)
            assert rejected.value.details["conflicts"][0]["report"] == ref
        assert tx.get(CASE).status == CaseStatus.RUNNING


def test_missing_or_fabricated_report_preserves_delegation(authority):
    store, evidence = authority
    with store.transaction() as tx:
        for pins in ([], ["m:made-up"]):
            with pytest.raises(ContractViolation, match="COVERAGE_REQUIRED"):
                validate_report(tx, CASE, HVA, REQUEST, {"references":pins}, resolve=None)
        with pytest.raises(ContractViolation, match="REPORT_REQUIRES_FORMAL_REQUEST"):
            assess(tx, evidence, actor=ROOT)
        with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
            assess(tx, "hyp:one@1")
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
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload={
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
            tx.record(CASE, kind="runtime_epochs",config_epoch=EPOCH,state_epoch="changed")
        else:
            tx.record(CASE, kind="runtime_epochs", config_epoch="new-epoch")
        # The same expired capture invalidates both the REPORT and the direct basis.
        with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref])
        with pytest.raises(ContractViolation, match="EVIDENCE_NOT_FOUND|EVIDENCE_STALE|EVIDENCE_VERSION_MISMATCH"):
            propose_result(tx, CASE, ROOT, {
                "kind": "PARTIAL", "basis": [evidence], "summary": "Observed state.",
                "unresolved": ["Cause unknown."],
            })


@pytest.mark.parametrize("confirm", [False, True])
def test_full_refutation_blocks_support_even_before_delivery(authority, confirm):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        second = open_parallel_request(tx, target=TARGET, delivered=True)
        assess(tx, evidence, verdict="REFUTED", request=second, confirm=confirm)
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            finish(tx, [ref])


def test_partial_refutation_does_not_override_full_support_or_explicit_objections(authority):
    store, evidence = authority
    with store.transaction() as tx:
        support = assess(tx, evidence)
        saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [support]))
        second = open_parallel_request(tx, target=TARGET, delivered=True)
        report = assess(tx, evidence, verdict="REFUTED", coverage="PARTIAL", request=second)
        assert admit_finish(tx, CASE, ROOT, [saved]).diagnostic_decision == "complete"
        assert finish(tx, [support]).diagnostic_decision == "complete"
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            finish(tx, [report])

        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        objection = Relation(
            source=BoundRef(ref="claim:sourceE1", version=1),
            target=BoundRef(ref="hyp:one", version=1),
            relation="REFUTES", reason="A necessary condition fails.", producer=producer,
        )
        commit = CognitionCommit(
            case_id=CASE, producer=producer, invocation="hva-parallel", tool_call_id="object",
            request_digest="object", relations=(objection,),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0",
                  payload=commit.model_dump(mode="json"))
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM") as rejected:
            admit_finish(tx, CASE, ROOT, [saved])
        assert rejected.value.details["conflicts"][0]["relation"] == "REFUTES"


def test_failed_admission_keeps_other_open_requests_and_owner(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence, coverage="PARTIAL")
        scoping = tx.add_instance(CASE, "diagnosis.scoping", fingerprint="fixture")
        tx.add_message(
            CASE, "r:other", "REQUEST", ROOT, scoping, {"instruction": "Independent task.", "targets": []}
        )
        tx.open_request(CASE, "r:other", ROOT, scoping)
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
        result = admit_finish(tx, CASE, ROOT, [saved])
        assert result.decision.value == "PARTIAL"
        assert tuple(ref for row in result.results for refs in row.reports.values() for ref in refs) == (ref,)
        assert result.results[0].reports == {TARGET: (ref,)}


def damage_independent_capture(store,tx):
    archive = store.path.parent
    digest = tx.observation(CASE, "O2").raw_output_refs[0].digest
    path, = archive.rglob(digest)
    path.write_bytes(b"corrupt")


def independent_capture(tx):
    source = tx.observation(CASE, "O1")
    data = b"independent state"
    raw = RawOutputRef(stream="stdout",digest=tx.raw_outputs(CASE).put(data),
                        captured_bytes=len(data),capture_complete=True)
    request = source.request.model_copy(update={"request_id":"independent"})
    tx.append_observation(source.model_copy(update={"observation_id":"O2","request":request,
        "request_id":"independent","raw_output_refs":(raw,)}))
    return register_span(tx, CASE, "O2", raw, 0, data).span_id


def test_finish_does_not_substitute_another_delivered_full_support(authority):
    store, evidence = authority
    with store.transaction() as tx:
        pin = independent_capture(tx)
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[pin],raw_spans=[pin])
        show_windows(tx, HVA, "second-read", tx.span(CASE, pin))
        ground_claim(tx, pin)
        other = assess(tx, evidence)
        chosen = assess(tx, pin, request=open_parallel_request(tx, target=TARGET, delivered=True))
        ambiguous = single_proposal(TARGET, [chosen])
        del ambiguous["reports"]
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            propose_result(tx, CASE, ROOT, ambiguous)
        saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [chosen]))
    with store.transaction() as tx:
        result = admit_finish(tx, CASE, ROOT, [saved])
        assert tuple(ref for row in result.results for refs in row.reports.values() for ref in refs) == (chosen,)
    with store.transaction() as tx:
        damage_independent_capture(store,tx)
    with store.transaction() as tx:
        error = "RCA_REPORT_NOT_CITED_OR_DELIVERED"
        with pytest.raises(ContractViolation, match=error) as rejected:
            admit_finish(tx, CASE, ROOT, [saved])
        assert rejected.value.details["result_ref"] == saved
        assert tuple(ref for row in finish(tx, [other]).results for refs in row.reports.values() for ref in refs) == (other,)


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
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[second_target])
        second_request = open_parallel_request(tx, target=second_target, delivered=True)
        tx.claim_turn(CASE, ROOT, "root-next")
        second = assess(
            tx, evidence, actor=tx.message(CASE, second_request)["receiver"],
            target=second_target, coverage=coverage, request=second_request
        )
        if coverage == "PARTIAL":
            with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
                finish(tx, [first], other_refs=[second])
        elif len(tx.get(CASE).task.goal.symptoms) == 2:
            a = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [first]))
            with pytest.raises(ContractViolation, match="RCA_UNEXPLAINED_SYMPTOMS"):
                admit_finish(tx, CASE, ROOT, [a])
            action = single_proposal(second_target, [second])
            action["explained_symptoms"][0]["symptom"] = "symptom-2"
            b = propose_result(tx, CASE, ROOT, action)
            result = admit_finish(tx, CASE, ROOT, [a, b, a])
            assert tuple(c.symptom for row in result.results for c in row.contributions) == ("symptom-1", "symptom-2")
            assert [len(row.locations) for row in result.results] == [1, 1]
        else:
            result = finish(tx, [first], other_refs=[second])
            assert tuple(pin for row in result.results if row.contributions for pin in row.mechanisms) == (TARGET, second_target)
            assert [len(row.locations) for row in result.results] == [1, 1]


def test_legacy_cross_references_do_not_block_joint_finish(authority):
    from anthill.host.results import _LegacyConclude, _result_binder

    store, evidence = authority
    with store.transaction() as tx:
        first = assess(tx, evidence)
        submit_hypothesis(tx, "hyp:two", 1, "A second mechanism.")
        other = "hyp:two@1"
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=[other])
        request = open_parallel_request(tx, target=other, delivered=True)
        tx.claim_turn(CASE, ROOT, "root-next")
        second = assess(tx, evidence, actor=tx.message(CASE, request)["receiver"],
                        target=other, request=request)
        bind = _result_binder(tx, tx.get(CASE), ROOT, None, None)
        refs = []
        for target, report, alternative in [(TARGET, first, other), (other, second, TARGET)]:
            old = _LegacyConclude(**single_proposal(target, [report]), alternative_hypotheses=[alternative])
            proposal, fingerprint, _, _ = bind(old)
            refs.append(tx.save_result(CASE, ROOT, proposal, fingerprint))
        result = admit_finish(tx, CASE, ROOT, refs)
        assert result.diagnostic_decision == "complete"
        assert [row.result_id for row in result.results] == refs
        assert all("alternatives" not in row.model_dump() for row in result.results)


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
        with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
            assess(tx, "claim:sourceE1@2")


@pytest.mark.parametrize(
    "mode,error",
    [
        ("delivered", None),
        ("undelivered", None),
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
        request_id="config", case_id=CASE, device="EXAMPLE", command=command,
    )
    source = ObservationRecord(
        observation_id="O2", request_id="config", case_id=CASE, device="EXAMPLE",
        operation=READ_CLI, status="SUCCEEDED", request=request, collected_at=now,
        raw_archive_status="AVAILABLE", raw_output_refs=(raw,),
        payload={"config_epoch": EPOCH, "state_epoch":"state", "source": "CTBENCH_STATIC_REPLAY",
                 "command_family": STATIC_REPLAY_CONFIGURATION, "executed_command": command},
    )
    with store.transaction() as tx:
        tx.append_observation(source)
        def retain(index):
            start = len(b"".join(raw_lines[:index]))
            end = start + len(raw_lines[index])
            return register_span(tx,CASE,"O2",raw,start,data[start:end])

        first, second = retain(1), retain(3)
        delivered = [first.span_id, second.span_id] if mode != "undelivered" else [second.span_id]
        tx.record(
            CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
            refs=delivered,
            raw_spans=delivered,
        )
        tx.end_turn(CASE, "root-turn")
        show_windows(tx, ROOT, "config-read", first, second)
        tx.claim_turn(CASE, ROOT, "config-finish")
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
                            extra={"basis": [FACT, first.span_id]})
            assert [item.object for item in result.results[0].locations] == [location["object"], other["object"]]
            assert tuple(result.results[0].mechanisms) == (TARGET,)
            commit_finish(tx, result)
            assert tx.get(CASE).diagnosis_result == result
            binding = result.source_bindings[first.span_id]
            assert bool(binding.citation_receipt_ids) == (mode == "delivered")
            assert binding.span == first and result.source_bindings[second.span_id].span == second
            assert binding.span.blob_digest == digest
            assert result.config_epoch == EPOCH


@pytest.mark.parametrize("revise_after_assessment", [False, True])
def test_exact_claim_basis_uses_its_frozen_authorized_source_closure(
    authority, revise_after_assessment, monkeypatch
):
    store, evidence = authority
    with store.transaction() as tx:
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        subject = BoundRef(ref="claim:basis", version=1)
        fact = stamp = evidence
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
                    source=BoundRef(ref=fact, version=stamp), citation_receipt_ids=("hva-turn",),
                ),
            ),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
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
            tx.record(CASE, kind="cognition_committed", task_id="T0", payload=updated.model_dump(mode="json"))
            with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
                finish(tx, [ref])
        else:
            result = finish(tx, [ref])
            assert result.evidence_ids == (FACT,)
            event = tx.message(CASE, ref, include_basis=True)
            assert event["references"] == [exact]
            assert event["claim_basis"][exact] == {
                "claims": [exact], "evidence": [evidence], "relations": [commit.relations[0].ref],
            }
            tx.record(CASE, kind="relation_retracted", task_id="T0", relation_ref=commit.relations[0].ref,
                      actor=producer.instance_handle, reason="Incorrect grounding")
            with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
                finish(tx, [ref])
            # Replay the same original REPORT in the pre-correction storage format.
            del event["claim_basis"][exact]["relations"]
            monkeypatch.setattr("anthill.host.report_authority.formal_reports", lambda *_, receiver: [event])
            with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
                finish(tx, [ref])


def test_t48_host_commit_delivery_and_replay(authority):
    from anthill.reasoning.tools import commit_cognition
    from anthill.evidence.sources import evidence_source
    from anthill.reasoning.export import cognition_view
    from anthill.reasoning.graph import EpistemicState
    from anthill.reasoning.proposals import RecordClaims

    store, evidence = authority

    def material(tx, case_id, ref):
        return evidence_source(tx, case_id, ref)[1].span_id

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
        pin = independent_capture(tx)
        tx.record(CASE,kind="material_delivered",actor=ROOT,turn="root-turn",refs=[pin],raw_spans=[pin])
        assert write(tx, FACT) == write(tx, FACT)
        with pytest.raises(ContractViolation, match="COGNITION_CALL_CONFLICT"):
            write(tx, "E2")
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert len([e for e in events if e["kind"] == "cognition_committed"]) == 3
        graph = EpistemicState.from_events(CASE, events, task_id="T0")
        _, edge = graph.relations
        assert (
            edge.producer.instance_handle == ROOT
            and edge.source.version == evidence
        )
        view = cognition_view(graph, lambda ref, field: edge.source.version)
        assert {"ref": edge.ref, **edge.model_dump(mode="json")} in view["relations"]
        assert all(node["version_ref"] == f"{node['ref']}@{node['version']}"
                   for node in view["nodes"] if node["kind"] != "evidence")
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
                    source=BoundRef(ref=FACT, version=evidence), citation_receipt_ids=("root-turn",),
                    target=subject,
                    relation="REFUTES",
                    reason="Closed.",
                    producer=actor,
                ),
            ),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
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
        pin = independent_capture(tx)
        if producer_received:
            tx.end_turn(CASE, "root-turn")
            show_windows(tx, ROOT, "read-source", tx.span(CASE, pin))
            tx.claim_turn(CASE, ROOT, "root-write")
            tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-write",
                      refs=[pin], raw_spans=[pin])
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        claim = Claim(ref="claim:shared", statement="Closed.", version=1, producer=producer)
        edge = Relation(
            source=BoundRef(ref=pin, version=pin), citation_receipt_ids=("root-write",),
            target=BoundRef(ref=claim.ref, version=1),
            relation="GROUNDS",
            producer=producer,
        )
        commit = CognitionCommit(
            case_id=CASE,
            producer=producer,
            invocation="root-write",
            tool_call_id="shared",
            request_digest="shared",
            claims=(claim,),
            relations=(edge,),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        tx.record(
            CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=["claim:shared@1"]
        )
        if producer_received:
            with pytest.raises(ContractViolation, match="REPORT_INDEPENDENT_EVIDENCE_REQUIRED"):
                assess(tx, "claim:shared@1")
            show_windows(tx, HVA, "review-read", tx.span(CASE, pin))
            ref = assess(tx, "claim:shared@1")
            assert pin in finish(tx, [ref]).evidence_ids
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
        assert tuple(c.symptom for row in result.results for c in row.contributions) == ("symptom-1", "symptom-2")
        commit_finish(tx, result)
    assert export_graphs(store.path, CASE, tmp_path) == {}
    exported = json.loads((tmp_path / "cognition_graph.json").read_text())
    assert exported["diagnosis_result"] == result.model_dump(mode="json")
    assert exported["verification_reports"]
    assert not list(tmp_path.glob("*.svg"))
    assert any(n.get("version_ref") == TARGET for n in exported["cognition_graph"]["nodes"])


@pytest.mark.parametrize("relation", ["SUPPORTS", "REFUTES"])
def test_relation_adoption_and_counterevidence(authority, relation):
    store, evidence = authority
    with store.transaction() as tx:
        if relation == "REFUTES":
            ref = assess(tx, evidence)
            saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [ref]))
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        edge = Relation(
            source=BoundRef(ref=FACT, version=FACT), citation_receipt_ids=("root-turn",),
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
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        if relation == "REFUTES":
            with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
                finish(tx, [ref])
            with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM") as rejected:
                admit_finish(tx, CASE, ROOT, [saved])
            assert rejected.value.details["repair"] == "reasoning"
            assert rejected.value.details["result_ref"] == saved
            assert rejected.value.field == "hypothesis"
            assert rejected.value.details["conflicts"] == [
                {"target": TARGET, "relation": "REFUTES", "withheld": True}
            ]
            assert tx.get(CASE).status == CaseStatus.RUNNING
            assert tx.get(CASE).diagnosis_result is None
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
            ).results[0].relation_refs == (edge.ref,)


def test_mixed_claim_report_loses_withdrawn_topology_basis(authority):
    from anthill.host.report_authority import current_reports
    from anthill.reasoning.graph import EpistemicState
    from anthill.topology.versions import topology_version

    store, evidence = authority
    with store.transaction() as tx:
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        subject = BoundRef(ref="claim:mixed", version=1)
        fact = stamp = evidence
        basis = {"topology:node:port": {"device": "EXAMPLE"}}
        structure = BoundRef(ref="topology:node:port", version=topology_version(basis["topology:node:port"]))
        commit = CognitionCommit(
            case_id=CASE, producer=producer, invocation="hva-turn", tool_call_id="mixed",
            request_digest="mixed", claims=(Claim(ref=subject.ref, statement="Mixed", producer=producer, version=1),),
            relations=tuple(Relation(target=subject, producer=producer, relation="GROUNDS", source=source, citation_receipt_ids=("hva-turn",) if source.ref==FACT else ())
                            for source in (BoundRef(ref=fact, version=stamp), structure)),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn",
                  refs=["claim:mixed@1", f"{structure.ref}@{structure.version}"])
        ref = assess(tx, "claim:mixed@1", topology_basis=lambda: basis)
        state = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE), task_id="T0")
        assert (ref, TARGET) in current_reports(tx, CASE, ROOT, state, topology_version=lambda key: topology_version(basis[key]))
        assert finish(tx, [ref], topology_basis=lambda _: basis).evidence_ids == (FACT,)
        basis.clear()
        assert not current_reports(tx, CASE, ROOT, state)
        assert len(state.relations) == 3
        with pytest.raises(ContractViolation, match="RCA_REPORT_NOT_CITED_OR_DELIVERED"):
            finish(tx, [ref], topology_basis=lambda _: basis)


def test_claim_refutation_requires_applicable_source_at_finish(authority):
    store, evidence = authority
    with store.transaction() as tx:
        support = assess(tx, evidence)
        pin = independent_capture(tx)
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        subject = BoundRef(ref="claim:counter", version=1)
        source = BoundRef(ref=pin, version=pin)
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
                  refs=[pin],raw_spans=[pin])
        commit = CognitionCommit(
            case_id=CASE, producer=producer, invocation="root-turn", tool_call_id="counter",
            request_digest="counter",
            claims=(Claim(ref=subject.ref, statement="Counterexample", version=1, producer=producer),),
            relations=(
                Relation(source=source, citation_receipt_ids=("root-turn",), target=subject, relation="GROUNDS", producer=producer),
                Relation(source=subject, target=BoundRef(ref="hyp:one", version=1),
                         relation="REFUTES", reason="Opposing state", producer=producer),
            ),
        )
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        with pytest.raises(ContractViolation, match="RCA_CONTESTED_MECHANISM"):
            finish(tx, [support])
        damage_independent_capture(store,tx)
        assert finish(tx, [support]).evidence_ids == (FACT,)


def test_recovery_distinguishes_invalidated_and_missing_evidence(authority):
    from anthill.reasoning.tools import recover_cognition

    store, evidence = authority
    with store.transaction() as tx:
        from anthill.reasoning.graph import EpistemicState
        commit_before = EpistemicState.from_events(CASE, tx.diagnosis_events(CASE), task_id="T0")
        tx.save_reply(CASE, "root-turn", {"tool_calls": [{"id": "original"}, {"id": "corrupt"}]})
        tx.end_turn(CASE, "root-turn")
        tx.claim_turn(CASE, ROOT, "turn")
        tx.save_reply(CASE, "turn", {"tool_calls": [{"id": "commit-1-hyp:one"}]})
        tx.end_turn(CASE, "turn")
        producer = Producer(role="diagnosis.general", instance_handle=ROOT)
        edge = Relation(source=BoundRef(ref=FACT, version=evidence), citation_receipt_ids=("root-turn",),
                        target=BoundRef(ref="hyp:one", version=1), relation="GROUNDS", producer=producer)
        commit = CognitionCommit(case_id=CASE, producer=producer, invocation="root-turn",
                                 tool_call_id="original", request_digest="fixture", relations=(edge,))
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        tx.record(CASE, kind="runtime_epochs",config_epoch="changed",state_epoch="state")
        assert recover_cognition(tx, CASE)["T0"].relations == (*commit_before.relations, edge,)
        damaged = commit.model_dump(mode="json")
        damaged["tool_call_id"] = "corrupt"
        damaged["relations"][0]["source"] = {"ref":"E999", "version":"E999"}
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn",
                  refs=["E999"],raw_spans=["E999"])
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=damaged)
        with pytest.raises(ContractViolation, match="COGNITION_SOURCE_CORRUPT"):
            recover_cognition(tx, CASE)


def test_explicit_request_binds_only_its_delivered_target(authority):
    store, evidence = authority
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:two", 1, "Another investigation.")
        second = open_parallel_request(tx, target="hyp:two@1", delivered=True)
        first_ref = assess(tx, evidence)
        second_ref = assess(tx, evidence, actor=tx.message(CASE, second)["receiver"],
                            target="hyp:two@1", request=second)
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
        with pytest.raises(ContractViolation, match="COVERAGE_REQUIRED"):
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


def test_open_request_accepts_only_its_original_version_after_revision(authority):
    store, evidence = authority
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:one", 2, "A new explanation replaces the original.")
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=["hyp:one@2"])
        ref = assess(tx, evidence)
        assert tx.message(CASE, ref)["hypothesis"] == TARGET
        assert REQUEST not in tx.relations(CASE)
        with pytest.raises(ContractViolation, match="RCA_REPORT_TARGET_MISMATCH"):
            finish(tx, [ref], target="hyp:one@2")
        implicit = single_proposal("hyp:one@2", [])
        del implicit["reports"]
        with pytest.raises(ContractViolation, match="RCA_INDEPENDENT_HVA_REPORT_REQUIRED"):
            propose_result(tx, CASE, ROOT, implicit)


def test_finish_rechecks_saved_version_after_revision(authority):
    store, evidence = authority
    with store.transaction() as tx:
        saved = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [assess(tx, evidence)]))
        submit_hypothesis(tx, "hyp:one", 2, "The mechanism changed after saving.")
        with pytest.raises(ContractViolation, match="HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED"):
            admit_finish(tx, CASE, ROOT, [saved])
        assert tx.saved_result(CASE, saved)["proposal"]["hypothesis"] == TARGET


@pytest.mark.parametrize("issue", ["closed", "different_case", "wrong_role", "inactive"])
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
            add_agents(tx, case)
            request = "r:foreign"
            tx.add_message(case, request, "REQUEST", ROOT, HVA, {"hypothesis": TARGET, "targets": []})
            tx.open_request(case, request, ROOT, HVA)
        elif issue == "wrong_role":
            actor = ROOT
        elif issue == "inactive":
            assert tx.change_status(CASE, HVA, "RUNNING", "DONE")
        before = tx.changes
        with pytest.raises(ContractViolation, match=error):
            assess(tx, evidence, actor=actor, request=request, target=target)
        assert tx.changes == before
        if issue == "closed":
            assert tuple(ref for row in finish(tx, [ref]).results for refs in row.reports.values() for ref in refs) == (ref,)


def test_ordinary_report_cannot_adopt_another_request_report(authority):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        ordinary = open_parallel_request(tx, target=evidence, delivered=True)
        before = tx.changes
        with pytest.raises(ContractViolation, match="REPORT_REQUIRES_FORMAL_REQUEST"):
            validate_report(tx, CASE, HVA, ordinary, tx.message(CASE, ref), resolve=None)
        assert tx.changes == before and set(tx.relations(CASE)) == {ordinary}


def open_parallel_request(tx, *, target, delivered, visible=True, delivered_by=None):
    worker = HVA
    if target.startswith("hyp:") and target != TARGET:
        worker = tx.add_instance(CASE, "diagnosis.verifier", task_id="T0", fingerprint="fixture",
                                 hypothesis_id=target.partition("@")[0])
    if worker != HVA and delivered:
        show_windows(tx, worker, "worker-read", tx.span(CASE, FACT))
    request_id = "r:parallel"
    tx.add_message(CASE, request_id, "REQUEST", ROOT, worker,
                   {"hypothesis": target if target.startswith("hyp:") else None, "targets": []})
    tx.open_request(CASE, request_id, ROOT, worker)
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
    tx.enqueue(CASE, worker, sequence)
    if delivered:
        tx.end_turn(CASE, "root-turn")
        tx.claim_turn(CASE, worker, "hva-parallel")
        tx.confirm(CASE, worker, "hva-parallel", [sequence])
        tx.record(
            CASE,
            kind="delivery",
            actor=delivered_by or worker,
            turn="hva-parallel",
            confirmed=[sequence],
            references={str(sequence): [target] if visible else []},
        )
        if worker != HVA:
            tx.record(CASE, kind="material_delivered", actor=worker, turn="hva-parallel",
                      refs=["claim:sourceE1@1", FACT], raw_spans=[FACT])
        tx.record(CASE, kind="no_action", actor=worker, turn="hva-parallel")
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
        roles=AgentRoleRegistry.from_package(), read_gateway=None,
        epochs=ContextEpochs(config_epoch=EPOCH), store=store,
    )
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:preview", 1, "A separate investigation.")
        pin = "hyp:preview@1"
        open_parallel_request(tx, target=pin, delivered=status != "pending", visible=status != "withheld")
        worker = tx.message(CASE, "r:parallel")["receiver"]
        assert hooks["resolve"](tx, CASE, worker, pin) == (None if status == "withheld" else pin)
        assert hooks["authorize"](tx, CASE, worker, "disclose", (ROOT, pin)) is (status == "confirmed")
        delivered_pins = material_delivered(tx, CASE, worker)
        assert (pin in delivered_pins) is (status == "confirmed")


@pytest.mark.parametrize("delivered_to_producer", [False, True])
def test_shared_claim_in_result_uses_producer_delivery(authority, delivered_to_producer):
    store, evidence = authority
    with store.transaction() as tx:
        ref = assess(tx, evidence)
        pin = independent_capture(tx)
        if delivered_to_producer:
            show_windows(tx, HVA, "producer-read", tx.span(CASE, pin))
            tx.record(CASE, kind="material_delivered", actor=HVA, turn="hva-turn", refs=[pin],raw_spans=[pin])
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        claim = Claim(ref="claim:shared", statement="Independent observation.", version=1, producer=producer)
        edge = Relation(source=BoundRef(ref=pin, version=pin), citation_receipt_ids=("hva-turn",),
                        target=BoundRef(ref=claim.ref, version=1), relation="SUPPORTS",
                        reason="Independent observation.", producer=producer)
        commit = CognitionCommit(case_id=CASE, producer=producer, invocation="hva-turn",
                                 tool_call_id="shared", request_digest="shared", claims=(claim,), relations=(edge,))
        tx.record(CASE, kind="cognition_committed", task_id="T0", payload=commit.model_dump(mode="json"))
        tx.record(CASE, kind="material_delivered", actor=ROOT, turn="root-turn", refs=["claim:shared@1"])
        action = single_proposal(TARGET, [ref]) | {"basis": ["claim:shared@1"]}
        if delivered_to_producer:
            saved = propose_result(tx, CASE, ROOT, action)
            result = admit_finish(tx, CASE, ROOT, [saved])
            assert pin in result.evidence_ids
        else:
            with pytest.raises(ContractViolation, match="CLAIM_SOURCE_NOT_DELIVERED"):
                propose_result(tx, CASE, ROOT, action)
            assert not any(row["kind"] == "result_proposed" for row in tx.diagnosis_events(CASE))
        assert pin not in material_delivered(tx, CASE, ROOT)


def test_result_allocation_is_serialized_case_local_and_durable(authority):
    from concurrent.futures import ThreadPoolExecutor

    store, _ = authority

    def save(reason):
        with store.transaction() as tx:
            return propose_result(tx, CASE, ROOT, {"kind": "ABSTAIN", "reason": reason})

    with ThreadPoolExecutor(max_workers=4) as workers:
        ids = list(workers.map(save, ["no data", "no data", "no review", "no source"]))
    assert ids[0] == ids[1] and set(ids) == {"R1", "R2", "R3"}
    with SQLiteDomainStore(store.path).transaction() as tx:
        assert propose_result(tx, CASE, ROOT, {"kind": "ABSTAIN", "reason": "no capture"}) == "R4"
        other = CaseRecord(case_id="other", task=tx.get(CASE).task)
        tx.create(other)
        tx.replace(other.advance(CaseStatus.RUNNING), 0)
        add_agents(tx, "other")
        tx.initialize_execution("other", ROOT, {})
        assert tx.saved_result("other", "R1") is None
        with pytest.raises(ContractViolation, match="FINISH_PROPOSAL_REQUIRED"):
            admit_finish(tx, "other", ROOT, ["R1"])
        assert propose_result(tx, "other", ROOT, {"kind": "ABSTAIN", "reason": "different"}) == "R1"
        assert tx.saved_result("other", "R1")["proposal"] != tx.saved_result(CASE, "R1")["proposal"]
        with pytest.raises(ContractViolation, match="FINISH_INCOMPATIBLE_RESULTS"):
            admit_finish(tx, CASE, ROOT, ["R1", "R2"])


def test_unrelated_span_does_not_change_saved_result_or_historical_export(authority, monkeypatch):
    from anthill.entrypoints import application, presentation

    store, evidence = authority
    with store.transaction() as tx:
        for actor, turn in ((HVA, "hva-turn"), (ROOT, "root-turn")):
            tx.record(CASE, kind="invoked", actor=actor, turn=turn)
        review = assess(tx, evidence)
        action = single_proposal(TARGET, [review])
        ref = propose_result(tx, CASE, ROOT, action)
        raw, = tx.observation(CASE, "O1").raw_output_refs
        assert register_span(tx, CASE, "O1", raw, 0, b"observed").span_id == "E2"
        assert propose_result(tx, CASE, ROOT, action) == ref == "R1"
        result = admit_finish(tx, CASE, ROOT, [ref])
        assert result.evidence_ids == ("E1",)
        commit_finish(tx, result)
        with pytest.raises(ContractViolation, match="CASE_NOT_RUNNING"):
            propose_result(tx, CASE, ROOT, action)

    def fail_render(*args):
        raise ValueError("unrenderable")

    monkeypatch.setattr(presentation, "render_diagnosis_result", fail_render)
    rendered = application.finalize_diagnosis(store, CASE)
    recovered = application.recover_diagnosis_trace(store, CASE)
    assert recovered["presentation_error"] == "unrenderable"
    assert recovered["diagnosis_result"] == result.model_dump(mode="json")
    assert rendered.presentation_error == "unrenderable"
    assert rendered.diagnosis_result == result
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).diagnosis_result == result


@pytest.mark.parametrize("authority", [OutputSpec(
    format="LINE_RECORDS", fields=("fault-node", "fault-port", "fault-reason"),
    adapter_options={"fault-port": ("port",)},
)], indirect=True)
def test_output_validation_runs_at_both_boundaries(authority):
    from anthill.ctbench.output import validate_outputs

    store, evidence = authority
    with store.transaction() as tx:
        review = assess(tx, evidence)
        args = single_proposal(TARGET, [review])
        with pytest.raises(ContractViolation, match="CTBENCH_ANSWER_FIELDS"):
            propose_result(tx, CASE, ROOT, args, check_output=validate_outputs)
        args["output_selections"] = [{"fault_port": "GE0/1", "fault_reason": "port"}]
        ref = propose_result(tx, CASE, ROOT, args, check_output=validate_outputs)
        with pytest.raises(ContractViolation, match="OUTPUT_ADAPTER_REQUIRED"):
            admit_finish(tx, CASE, ROOT, [ref])
        result = admit_finish(tx, CASE, ROOT, [ref],
                              check_output=validate_outputs)
        assert result.results[0].output_selections[0].fault_port == "GE0/1"


def test_tampered_saved_location_is_not_a_new_rca(authority):
    import sqlite3
    from contextlib import closing

    store, evidence = authority
    with store.transaction() as tx:
        report = assess(tx, evidence)
        ref = propose_result(tx, CASE, ROOT, single_proposal(TARGET, [report]))
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("""UPDATE diagnosis_events
                      SET payload=json_set(payload, '$.proposal.locations[0].object', 'different')
                      WHERE case_id=? AND json_extract(payload, '$.ref')=?""", (CASE, ref))
    with store.transaction() as tx:
        with pytest.raises(ContractViolation, match="RESULT_SOURCE_IDENTITY_CHANGED"):
            admit_finish(tx, CASE, ROOT, [ref])
        assert tx.get(CASE).diagnosis_result is None


def test_result_reference_precedes_support_and_basis(authority):
    store, _ = authority
    with store.transaction() as tx:
        submit_hypothesis(tx, "hyp:private", 1, "Undisclosed mechanism.")
        for target, code in (
            ("claim:one@1", "HYPOTHESIS_WRONG_TYPE"),
            ("hyp:missing@1", "HYPOTHESIS_NOT_FOUND"),
            ("hyp:invented mechanism description", "HYPOTHESIS_NOT_FOUND"),
            ("hyp:private@1", "HYPOTHESIS_NOT_FOUND"),
            (TARGET, "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"),
        ):
            action = single_proposal(target, [])
            del action["reports"]
            action["basis"] = ["E999"]
            with pytest.raises(ContractViolation, match=code) as rejected:
                propose_result(tx, CASE, ROOT, action)
            if target != TARGET:
                assert rejected.value.field == "hypothesis"
                assert "record_hypotheses" in rejected.value.guidance
                assert target not in str(rejected.value)
        submit_hypothesis(tx, "hyp:one", 2, "Revised mechanism.")
        with pytest.raises(ContractViolation, match="HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED"):
            propose_result(tx, CASE, ROOT, action)
        assert not tx.saved_result(CASE, "R1")
        assert sum(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE)) == 4


def test_shared_parallel_edges_freeze_and_withdraw_independently(authority):
    from anthill.host.report_authority import current_reports
    from anthill.reasoning.graph import load_task_graph

    store, _ = authority
    with store.transaction() as tx:
        pin = independent_capture(tx)
        show_windows(tx, HVA, "read-second", tx.span(CASE, pin))
        producer = Producer(role="diagnosis.verifier", instance_handle=HVA)
        c = BoundRef(ref="claim:parallel", version=1)
        ref = c.ref + "@1"
        g = Relation(source=BoundRef(ref=pin, version=pin), target=c,
                     producer=producer, relation="GROUNDS")
        support = g.model_copy(update={"relation": "SUPPORTS", "reason": "Observed."})

        def add(name, *edges, claims=()):
            batch = CognitionCommit(case_id=CASE, producer=producer, invocation="read-second",
                                    tool_call_id=name, request_digest=name,
                                    claims=claims, relations=edges)
            tx.record(CASE, kind="cognition_committed", task_id="T0",
                      payload=batch.model_dump(mode="json"))

        claim = Claim(ref=c.ref, statement="Observed.", version=1, producer=producer)
        add("parallel", support, g, claims=[claim])
        for actor in (ROOT, HVA):
            tx.record(CASE, kind="material_delivered", actor=actor, turn="claims", refs=[ref])
        assert pin not in material_delivered(tx, CASE, ROOT)
        action = dict(kind="PARTIAL", summary="Link.", unresolved=["Peer."], basis=[ref])
        saved = propose_result(tx, CASE, ROOT, action)
        assert admit_finish(tx, CASE, ROOT, [saved]).evidence_ids == (pin,)
        mid = assess(tx, ref)
        add("append", g.model_copy(update={"source": BoundRef(ref=FACT, version=FACT)}))
        state = load_task_graph(tx, CASE, ROOT)
        assert current_reports(tx, CASE, ROOT, state)[mid, TARGET]["source_pins"] == (pin,)
        tx.record(CASE, kind="relation_retracted", task_id="T0", actor=HVA,
                  relation_ref=g.ref, reason="Wrong basis.")
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        state = load_task_graph(tx, CASE, ROOT)
        assert state is not None
        assert support in state.active_relations and g not in state.active_relations
        assert not current_reports(tx, CASE, ROOT, state)


@pytest.mark.parametrize("cycle", [False, True])
def test_unsubstantiated_claim_cannot_hide_behind_valid_report_source(authority, cycle):
    from anthill.evidence.sources import evidence_source
    from anthill.reasoning.proposals import RecordClaims
    from anthill.reasoning.tools import commit_cognition

    store, _ = authority
    with store.transaction() as tx:
        raw = tx.observation(CASE, "O1").raw_output_refs[0]
        pin = register_span(tx, CASE, "O1", raw, 0, b"observed").span_id
        claims = [dict(name="fact", statement="Fact.", sources=[pin]),
                  dict(name="a", statement="Candidate.", sources=["local:b"] if cycle else [],
                       supports=[dict(target=TARGET, reason="Possible link.")])]
        if cycle:
            claims.append(dict(name="b", statement="Other.", sources=["local:a"]))
        tx.save_reply(CASE, "root-turn", dict(tool_calls=[dict(id="write")]))
        result = commit_cognition(
            tx, CASE, ROOT, RecordClaims.model_validate(dict(claims=claims)),
            material=lambda tx, case, ref: evidence_source(tx, case, ref)[1].span_id,
            topology_basis=dict,
        )
        fact, empty = result["claims"][:2]
        assert pin not in material_delivered(tx, CASE, ROOT)
        for actor in (HVA, ROOT):
            tx.record(CASE, kind="material_delivered", actor=actor, turn="claims",
                      refs=[fact, empty])
        args = dict(coverage="PARTIAL", verdict="SUPPORTED", reason="Check.",
                    references=[fact, empty])
        with pytest.raises(ContractViolation, match="REPORT_EVIDENCE_DENIED"):
            validate_report(tx, CASE, HVA, REQUEST, args, resolve=lambda *a: a[-1])
        with pytest.raises(ContractViolation, match="CLAIM_NO_EVIDENCE_BASIS"):
            propose_result(tx, CASE, ROOT, dict(kind="PARTIAL", summary="Link.",
                                                unresolved=["Peer."], basis=[empty]))
        assert assess(tx, fact)
