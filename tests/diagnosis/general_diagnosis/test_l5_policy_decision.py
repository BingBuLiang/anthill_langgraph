"""Synthetic L5 component tests for policy scope and presentation."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from anthill.case.records import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.reasoning.records import Hypothesis, Producer, CognitionCommit
from anthill.evidence.epochs import ContextEpochs
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import ResponseAnchor
from anthill.evidence.status import EvidenceOrigin, ObservationStatus
from anthill.evidence.records import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord
from anthill.ctbench.output import scoring_line
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import response_sources
from anthill.host.scope import initialize_scope
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import BgpRouteScope
from anthill.case.decision import TERMINAL_PROPOSAL, evaluate_response
from anthill.reasoning.graph import EpistemicState

DEVICE = "edge-a"
PREFIX = "198.51.100.0/24"
DESTINATION = "198.51.100.10"
PEER = "192.0.2.18"
POLICY = {
    "device": DEVICE,
    "vrf": "default",
    "afi_safi": "ipv4",
    "stage": "bgp_import",
    "policy_name": "IMPORT-UPLINK",
}
EPOCHS = ContextEpochs(config_epoch="cfg:test", state_epoch="state:test")
VERSION = VersionAnchor(**EPOCHS.model_dump(), observed_at=datetime.now(UTC))


@pytest.mark.parametrize(
    ("view", "peer", "history"),
    [
        ("adj_rib_in_pre_policy", PEER, None),
        ("adj_rib_in_pre_policy", PEER, "split-binding"),
        ("adj_rib_in_pre_policy", PEER, "stale-binding"),
        ("loc_rib", None, None),
        ("adj_rib_in_pre_policy", "192.0.2.19", None),
        ("adj_rib_in_post_policy", PEER, None),
        ("adj_rib_in_pre_policy", PEER, "processed"),
        ("adj_rib_in_pre_policy", PEER, "omitted"),
    ],
)
def test_policy_conclusion_uses_structural_evidence_checks(view, peer, history, tmp_path):
    case = CaseRecord(
        case_id="case:synthetic-policy",
        task=TaskContract(
            question="Destination unreachable at edge-a.",
            goal=DiagnosisGoal.single_symptom("Destination unreachable at edge-a."),
            readable_devices=frozenset({DEVICE}),
            allowed_operations=frozenset({"READ_CLI"}),
            output_spec=OutputSpec(
                format="LINE_RECORDS",
                delimiter=";",
                fields=("fault-node", "destination-IP", "fault-reason"),
                allowed_fault_reasons=("import-policy",),
            ),
        ),
    )

    def evidence(ref, subject, fact, *, config=False):
        return EvidenceRecord(
            evidence_id=ref,
            observation_id=f"obs:{ref}",
            case_id=case.case_id,
            subject_key=subject,
            fact=fact,
            version=VERSION,
            parser_version="fixture",
            coverage=Coverage(domain=subject, completeness="COMPLETE", negative_proof="OPEN_WORLD"),
            origin=EvidenceOrigin.EXPLICIT_CONFIG if config else EvidenceOrigin.OBSERVED_STATE,
            source_span=ConfigPath(
                blocks=("route-map IMPORT-UPLINK deny 5",),
                section="bgp",
                view="running",
                line_start=3,
                line_end=4,
                raw_line_start=3,
                raw_line_end=4,
            )
            if config
            else None,
            source_config_digest="sha256:" + "1" * 64 if config else None,
        )

    entry = evidence(
        "ev:seq5",
        "routing-policy:edge-a/import",
        {
            **POLICY,
            "kind": "route_map_sequence",
            "route_map": POLICY["policy_name"],
            "sequence": 5,
        },
        config=True,
    )
    binding = evidence(
        "ev:binding",
        "peer-policy-binding:edge-a",
        {
            "kind": "peer_policy_binding",
            "device": DEVICE,
            "peer": PEER,
            "direction": "in",
            "policy": POLICY["policy_name"],
        },
        config=True,
    )
    route = BgpRouteScope(
        device=DEVICE,
        vrf="default",
        afi_safi="ipv4",
        table=view,
        prefix=PREFIX,
        peer=peer,
    )
    observed = evidence(
        "ev:route",
        route.domain,
        {"present": True, "prefix": PREFIX, "observed_prefixes": [PREFIX]},
    )
    records = {row.evidence_id: row for row in (entry, binding, observed)}
    if history in {"processed", "omitted"}:
        records["ev:peer"] = evidence(
            "ev:peer",
            "bgp-peer:edge-a",
            {
                "peer": PEER,
                "session_state": "Established",
            },
        )
    request = ReadRequest(
        request_id="request:fixture", case_id=case.case_id, device=DEVICE, operation="READ_CLI"
    )
    scope = initialize_scope(task=case.task, case_id=case.case_id, known_topology=(DEVICE,))
    state = EpistemicState(case_id=case.case_id)
    producer = Producer(role="diagnosis.general", instance_handle="i:gda")
    state.record_cognition(
        CognitionCommit(
            case_id=case.case_id,
            producer=producer,
            invocation="t",
            tool_call_id="c",
            request_digest="d",
            hypotheses=(
                Hypothesis(
                    ref="hyp:test",
                    version=1,
                    producer=producer,
                    mechanism="Import policy rejects the received prefix.",
                    fault_targets=(DEVICE,),
                ),
            ),
        )
    )
    store = SQLiteDomainStore(tmp_path / "policy.db")
    actor = "i:gda"
    with store.transaction() as tx:
        tx.create(case)
        tx.create_scope(scope)
        tx.record(case.case_id, kind="initialized", **EPOCHS.model_dump())
        for row in records.values():
            tx.append_observation(
                ObservationRecord(
                    observation_id=row.observation_id,
                    request_id=request.request_id,
                    case_id=row.case_id,
                    device=DEVICE,
                    operation=request.operation,
                    status=ObservationStatus.SUCCEEDED,
                    collected_at=row.version.observed_at,
                    request=request,
                )
            )
            tx.append_evidence(row)
        tx.record(
            case.case_id,
            kind="material_delivered",
            actor=actor,
            turn="wire",
            refs=[f"{row.evidence_id}@{evidence_pin(row)}" for row in records.values()],
        )
    anchor = ResponseAnchor(
        device=DEVICE,
        object="IMPORT-UPLINK",
        entry="route-map IMPORT-UPLINK deny 5",
        fault_kind="INCORRECT",
        evidence=entry.evidence_id,
        destination=DESTINATION,
        fault_reason="import-policy",
    )
    payload = {
        "kind": "CONCLUDE",
        "summary": "The entry rejects the peer's prefix.",
        "selected": [
            {
                "hypothesis": "hyp:test@1",
                "anchors": [anchor.model_dump()],
                "evaluations": ["v:independent"],
            }
        ],
        "explained_symptoms": [
            dict(
                symptom=case.task.goal.symptoms[0].symptom_id,
                explanation="Filtering accounts for the missing route.",
                hypotheses=["hyp:test@1"],
            )
        ],
        "basis": [entry.evidence_id] + (["ev:peer"] if history == "processed" else []),
        "limitations": ["Session established. Filtering remains possible."]
        if history == "processed"
        else [],
    }

    def admit(action):
        # Actual independent evaluation and receipt are tested separately through SDK.
        with store.transaction(write=False) as tx:

            def assemble(proposal, chosen, anchors, bindings, basis):
                versions = {
                    row.evidence_id: row.version
                    for row in (
                        *bindings,
                        *(item for binding in basis for item in binding.sources),
                    )
                }
                return DiagnosisResult(
                    case_id=case.case_id,
                    case_revision=case.revision + 1,
                    proposal=proposal,
                    mechanisms={ref: item.mechanism for ref, item in chosen.items()},
                    anchor_bindings=bindings,
                    evidence_versions=versions,
                    evidence_ids=tuple(versions),
                    config_epoch=EPOCHS.config_epoch,
                )

            return evaluate_response(
                TERMINAL_PROPOSAL.validate_python(action),
                case=case,
                state=state,
                scope_revision=scope.revision,
                evidence_version="policy",
                bind_version=lambda ref, *_: ref.rsplit("@", 1)[0],
                sources=lambda: response_sources(
                    tx, case.case_id, actor, EPOCHS, state, lambda *_: None
                ),
                require_evaluations=lambda *_: None,
                bind_evaluation=lambda *_: None,
                check_output=scoring_line,
                assemble=assemble,
            )

    result, issue = admit(payload)
    assert issue is None
    assert result.anchor_bindings[0].config_path == entry.source_span
    expected_evidence = {entry.evidence_id, *({"ev:peer"} if history == "processed" else set())}
    assert set(result.evidence_ids) == expected_evidence
    assert result.config_epoch == EPOCHS.config_epoch
    assert (
        render_diagnosis_result(result, case.task.output_spec)
        == f"{DEVICE};{DESTINATION};import-policy"
    )
    assert result.proposal.anchors[0].evidence_ref == entry.evidence_id
    _, duplicate = admit(payload | {"selected": payload["selected"] * 2})
    assert any(row["code"] == "DUPLICATE_SELECTED_HYPOTHESIS" for row in duplicate["errors"])

    different_source = anchor.model_copy(update={"evidence": binding.evidence_id})
    selected = {
        "hypothesis": "hyp:test@1",
        "evaluations": ["v:independent"],
        "anchors": [different_source.model_dump()],
    }
    anchored, issue = admit(payload | {"selected": [selected]})
    assert issue is None
    assert anchored.proposal.anchors[0].evidence_ref == binding.evidence_id
    assert set(anchored.evidence_ids) == expected_evidence | {binding.evidence_id}
    assert anchored.anchor_bindings[0].subject_key == binding.subject_key
    assert anchored.anchor_bindings[0].config_path == binding.source_span

    _, missing = admit(
        payload
        | {
            "selected": [
                selected
                | {"anchors": [different_source.model_dump() | {"evidence": "ev:foreign"}]},
            ]
        }
    )
    assert missing["code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
    with store.transaction() as tx:
        tx.mark_evidence_invalid(case.case_id, binding.evidence_id, "Withdrawn.")
    _, invalid = admit(payload | {"selected": [selected]})
    assert invalid["code"] == "EVIDENCE_NOT_FOUND"
    _, issue = admit(
        payload
        | {
            "selected": [
                selected | {"anchors": [anchor.model_dump() | {"device": "unrelated"}]},
            ]
        }
    )
    assert any(row["code"] == "CONFIGURATION_ANCHOR_DEVICE_MISMATCH" for row in issue["errors"])


def test_conclude_cannot_delegate_or_omit_causal_basis() -> None:
    with pytest.raises(ValidationError, match="Field required"):
        TERMINAL_PROPOSAL.validate_python({"kind": "CONCLUDE"})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        TERMINAL_PROPOSAL.validate_python(
            {
                "kind": "ABSTAIN",
                "reason": "No defensible diagnosis.",
                "delegate": {"receiver": "diagnosis.verifier", "content": "Mixed actions."},
            }
        )
