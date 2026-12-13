"""Synthetic L5 component tests for policy scope and presentation."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from anthill.case.orchestration import decision_admission
from anthill.case.orchestration.cognition import evidence_pin
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.evidence.references import resolve_evidence
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.host.scope import initialize_scope
from anthill.contracts.case import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.contracts.cognition import Hypothesis
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import ResponseAnchor
from anthill.contracts.enums import EvidenceOrigin, ObservationStatus
from anthill.contracts.evidence import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.observations import ObservationRecord
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
from anthill.network.capabilities import BgpRouteScope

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
VERSION = VersionAnchor(**EPOCHS.model_dump(), observed_at=datetime(2026, 11, 26, tzinfo=UTC))


@pytest.mark.parametrize(
    ("view", "peer" , "history"),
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
def test_policy_conclusion_uses_structural_evidence_checks(view, peer, history, monkeypatch):
    case = CaseRecord(
        case_id="case:synthetic-policy",
        task=TaskContract(
            question="Destination unreachable at edge-a.",
            goal=DiagnosisGoal.single_symptom("Destination unreachable at edge-a."),
            readable_devices=frozenset({DEVICE}),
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
        device=DEVICE, vrf="default", afi_safi="ipv4", table=view, prefix=PREFIX, peer=peer,
    )
    observed = evidence(
        "ev:route", route.domain,
        {"present": True, "prefix": PREFIX, "observed_prefixes": [PREFIX]},
    )
    records = {row.evidence_id: row for row in (entry, binding, observed)}
    if history in {"processed", "omitted"}:
        records["ev:peer"] = evidence("ev:peer", "bgp-peer:edge-a", {
            "peer": PEER, "session_state": "Established",
        })
    observations = {row.observation_id: ObservationRecord(
        observation_id=row.observation_id, request_id="request:fixture", case_id=row.case_id,
        device=DEVICE, operation="READ_CLI", status="SUCCEEDED", collected_at=row.version.observed_at,
    ) for row in records.values()}
    scope = initialize_scope(task=case.task, case_id=case.case_id, known_topology=(DEVICE,))
    state = EpistemicState(case_id=case.case_id)
    state.record_hypothesis(Hypothesis(
        ref="hyp:test", mechanism="Import policy rejects the received prefix.",
        rationale="Policy runs on the route received from the bound peer.", fault_targets=(DEVICE,),
    ), 1)
    permit = lambda _: True
    retained = set(records)
    active = set(records)

    def resolve(ref, field, *, strict_epochs=False, require_delivery=True):
        row = records.get(ref)
        return resolve_evidence(
            case.case_id, field, ref, row, observations.get(row.observation_id) if row else None,
            epochs=EPOCHS, strict_epochs=strict_epochs, delivered=not require_delivery or ref in retained,
            active=ref in active, permitted=permit,
        )[0]

    session = SimpleNamespace(
        case=case, scope=scope, epochs=EPOCHS, epistemic=state, access=None,
        completed_reports={}, committed_observations=list(observations.values()),
        resolve_general_evidence=resolve, bind_cognition_version=lambda *_: None,
    )
    projector = SimpleNamespace(
        session=session, model_snapshot=(case.revision, scope.revision, "test"),
        cognition_material=lambda ref, field, delivered=False: evidence_pin(
            resolve(ref, field, require_delivery=delivered),
        ),
    )
    # Independent report production and verification are covered by the SDK tests.
    monkeypatch.setattr(decision_admission, "require_independent_reports", lambda *args, **kw: None)
    anchor = ResponseAnchor(
        device=DEVICE, object="IMPORT-UPLINK", entry="route-map IMPORT-UPLINK deny 5",
        fault_kind="INCORRECT",
        evidence=entry.evidence_id, destination=DESTINATION, fault_reason="import-policy",
    )
    payload = {
        "kind": "CONCLUDE", "summary": "The entry rejects the peer's prefix.",
        "selected": [{"hypothesis": "hyp:test", "anchor": anchor.model_dump(), "reports": []}],
        "explained_symptoms": ["Filtering accounts for the missing route."],
        "basis": [entry.evidence_id],
        "contradictions": [{
            "disposition": "SUPERSEDED_BY_REVISION", "evidence_refs": ["ev:peer"],
            "rationale": "The session is established. The revised mechanism is filtering.",
        }] if history == "processed" else [],
    }

    def admit(action):
        return decision_admission.admit_response(
            projector, DiagnosisTurn.model_validate({"action": action}),
            action_identity=("test", "test-call"), action_digest="test",
        )

    result, issue = admit(payload)
    assert issue is None
    assert result.configuration_sources["hyp:test"] == entry.source_span
    expected_evidence = {entry.evidence_id, *({"ev:peer"} if history == "processed" else set())}
    assert set(result.evidence_ids) == expected_evidence
    assert result.config_epoch == EPOCHS.config_epoch
    assert render_diagnosis_result(result, case.task.output_spec) == f"{DEVICE};{DESTINATION};import-policy"
    assert result.proposal.anchors[0].evidence_ref == entry.evidence_id
    _, duplicate = admit(payload | {"selected": payload["selected"] * 2})
    assert any(row["code"] == "DUPLICATE_SELECTED_HYPOTHESIS" for row in duplicate["errors"])

    different_source = anchor.model_copy(update={"evidence": binding.evidence_id})
    selected = {"hypothesis": "hyp:test", "reports": [], "anchor": different_source.model_dump()}
    anchored, issue = admit(payload | {"selected": [selected]})
    assert issue is None
    assert anchored.proposal.anchors[0].evidence_ref == binding.evidence_id
    assert set(anchored.evidence_ids) == expected_evidence | {binding.evidence_id}
    assert anchored.anchor_bindings["hyp:test"].subject_key == binding.subject_key
    assert anchored.anchor_bindings["hyp:test"].config_path == binding.source_span

    for code in ("EVIDENCE_NOT_DELIVERED", "EVIDENCE_STALE", "EVIDENCE_OUTSIDE_SCOPE",
                 "EVIDENCE_NOT_FOUND", "EVIDENCE_SOURCE_UNAVAILABLE"):
        if code == "EVIDENCE_NOT_DELIVERED":
            retained.remove(binding.evidence_id)
        elif code == "EVIDENCE_STALE":
            active.remove(binding.evidence_id)
        elif code == "EVIDENCE_OUTSIDE_SCOPE":
            permit = lambda row: row.observation_id != binding.observation_id
        elif code == "EVIDENCE_NOT_FOUND":
            del records[binding.evidence_id]
        else:
            original = observations[binding.observation_id]
            observations[binding.observation_id] = original.model_copy(update={"status": ObservationStatus.FAILED})
        _, issue = admit(payload | {"selected": [selected]})
        assert issue["code"] == code and issue["field_path"] == "selected[0].anchor.evidence"
        retained.add(binding.evidence_id)
        active.add(binding.evidence_id)
        permit = lambda _: True
        records[binding.evidence_id] = binding
        if code == "EVIDENCE_SOURCE_UNAVAILABLE":
            observations[binding.observation_id] = original

    _, issue = admit(payload | {"selected": [
        selected | {"anchor": different_source.model_dump() | {"device": "unrelated"}},
    ]})
    assert any(row["code"] == "CONFIGURATION_ANCHOR_DEVICE_MISMATCH" for row in issue["errors"])


def test_conclude_cannot_delegate_or_omit_causal_basis() -> None:
    payload = {
        "action": {
            "kind": "CONCLUDE",
            "case_revision": 0,
            "scope_revision": 0,
            "evidence_version": "test",
        },
    }
    with pytest.raises(ValidationError, match="Field required"):
        DiagnosisTurn.model_validate(payload)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(
            {
                        "action": {**payload["action"], "reason": "Mixed actions"},
            }
        )
