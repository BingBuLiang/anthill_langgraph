"""Incremental hypothesis formation and independent partial investigation through the SDK."""

from collections import Counter
from datetime import UTC, datetime

import pytest
from test_runtime_evaluation import (
    CASE,
    FACT,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
)

from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.reasoning.epistemic_state import EpistemicState


async def test_tentative_hypothesis_guides_follow_up_without_making_a_partial_review_complete(
    tmp_path,
    monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "incremental.db")
    counts = Counter()
    refs = {}

    def respond(ctx):
        cap = ctx["capability"]
        counts[cap] += 1
        n = counts[cap]
        feedback = ctx["workbench"]["feedback"]
        if cap == HVA:
            if n == 1:
                return [INSPECT]
            if n == 2:
                return [
                    (
                        "submit_claims",
                        {
                            "claims": [
                                {
                                    "ref": "local:premise",
                                    "statement": "The state is closed.",
                                    "status": "SUPPORTED",
                                    "rationale": "The source states it.",
                                    "basis_refs": [FACT],
                                }
                            ],
                            "relations": [
                                {
                                    "source_ref": "local:premise",
                                    "target_ref": refs["target"],
                                    "relation": "SUPPORTS",
                                    "reason": "This evidence is local only.",
                                }
                            ],
                        },
                    )
                ]
            if n == 3:
                claim = feedback[0]["result"]["claims"][0]
                return [
                    (
                        "evaluate_independently",
                        {
                            "request_id": ctx["inbound"][0],
                            "evaluation": {
                                "target_ref": refs["target"],
                                "coverage": "PARTIAL",
                                "verdict": "PROVISIONAL",
                                "references": [claim],
                                "content": "The local state was closed; cause unproven.",
                            },
                        },
                    )
                ]
            refs["evaluation"] = feedback[0]["result"]["evaluation_ref"]
            return [
                ("report", {"request_id": ctx["inbound"][0], "content": "Preliminary check.", "references": [refs["evaluation"]]}), WAIT
            ]
        if n == 1:
            append_observation(store)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A local condition might explain the fixture.",
                                "rationale": "First establish the observed state.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                ),
                INSPECT,
            ]
        if n == 2:
            refs["target"] = feedback[0]["result"]["hypotheses"][0]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Check the local condition.",
                        "references": [refs["target"]],
                    },
                ),
                WAIT,
            ]
        if n == 3:
            return [
                (
                    "propose_result",
                    {
                        "kind": "PARTIAL",
                        "summary": "Independent investigation corroborates a local premise.",
                        "hypotheses": [refs["target"]],
                        "evaluations": [refs["evaluation"]],
                        "unresolved": ["Independent evidence of the full mechanism."],
                    },
                )
            ]
        return [
            (
                "finish",
                {
                    "content": "The complete mechanism is not established.",
                    "references": [feedback[0]["result"], refs["evaluation"]],
                },
            )
        ]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.diagnostic_decision == "partial"
    assert result.diagnosis_result.evidence_ids == (FACT,)
    restored = recover_diagnosis_trace(SQLiteDomainStore(store.path, read_only=True), CASE)
    assert restored["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    state = EpistemicState.from_events(CASE, restored["events"])
    assert any(
        edge.relation == "SUPPORTS" and edge.source.ref.startswith("claim:")
        for edge in state.relations.values()
    )


@pytest.mark.parametrize(
    "invalid", ["unknown-target", "excluded-target", "archive-locator", "foreign-span"]
)
async def test_invalid_candidate_target_or_source_does_not_commit(tmp_path, monkeypatch, invalid):
    store = SQLiteDomainStore(tmp_path / "rejected.db")
    n = 0
    foreign_case = "case:foreign-proof"
    if invalid == "foreign-span":
        payload = b"An archived fixture record.\n"
        digest = store.raw_outputs(foreign_case).put(payload)
        with store.transaction() as tx:
            tx.create(
                CaseRecord(
                    case_id=foreign_case,
                    task=TaskContract(
                        question="Review another case.",
                        goal=DiagnosisGoal.single_symptom("Missing entry."),
                        readable_devices=frozenset({"EXAMPLE"}),
                    ),
                )
            )
            tx.append_observation(
                ObservationRecord(
                    case_id=foreign_case,
                    observation_id="obs:foreign",
                    request_id="fixture",
                    device="EXAMPLE",
                    operation="READ_CLI",
                    status="SUCCEEDED",
                    collected_at=datetime.now(UTC),
                    raw_archive_status="AVAILABLE",
                    raw_output_refs=(
                        RawOutputRef(
                            stream="stdout",
                            digest=digest,
                            captured_bytes=len(payload),
                            capture_complete=True,
                        ),
                    ),
                )
            )
            tx.retain_span(
                foreign_case,
                EvidenceSpan(
                    span_id="span:foreign",
                    observation_id="obs:foreign",
                    stream="stdout",
                    start_byte=0,
                    end_byte=len(payload),
                    blob_digest=digest,
                    slice_digest=digest,
                    retained_by="i:other-case",
                    receipt_id="opaque",
                ),
            )

    def respond(ctx):
        nonlocal n
        n += 1
        feedback = ctx["workbench"]["feedback"]
        if n == 1:
            item = {
                "mechanism": "An unknown cause.",
                "rationale": "Needs evidence.",
                "fault_targets": ["EXAMPLE"],
            }
            if invalid == "unknown-target":
                item["fault_targets"] = ["FOREIGN"]
            elif invalid == "archive-locator":
                append_observation(store)
                item["basis_refs"] = ["sample"]
            elif invalid == "foreign-span":
                item["basis_refs"] = ["span:foreign"]
            return [("propose_hypotheses", {"hypotheses": [item]})]
        if n == 2:
            assert feedback[0]["outcome"] == "REJECTED", feedback
            assert not ctx["workbench"]["cognition"].get("hypotheses")
            return [("propose_result", {"kind": "ABSTAIN", "reason": "No authorized candidate."})]
        return [("finish", {"content": "No candidate.", "references": [feedback[0]["result"]]})]

    result, _ = await diagnose(
        store,
        monkeypatch,
        respond,
        host_policy=HostPolicy(
            readable_devices=frozenset({"EXAMPLE"}),
            allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
            excluded_fault_targets=frozenset({"EXAMPLE"})
            if invalid == "excluded-target"
            else frozenset(),
        ),
    )
    assert result.diagnostic_decision == "abstain"
    with store.transaction(write=False) as tx:
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))
        if invalid == "foreign-span":
            assert tx.span(foreign_case, "span:foreign") is not None
            assert tx.span(CASE, "span:foreign") is None
        if invalid == "archive-locator":
            assert tx.observation(CASE, "sample") is not None
