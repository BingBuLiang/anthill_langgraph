"""Synthetic L5 component tests for policy scope and presentation."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from pydantic import ValidationError

from anthill.case.records import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.reasoning.records import Hypothesis, Producer, CognitionCommit
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.excerpts import EvidenceSpan
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import FaultLocation
from anthill.case.decision_basis import freeze_result_sources
from anthill.evidence.status import EvidenceOrigin, ObservationStatus
from anthill.evidence.records import ConfigPath, Coverage, EvidenceRecord, VersionAnchor
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.ctbench.output import scoring_line
from anthill.entrypoints.presentation import render_diagnosis_result
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import response_sources
from anthill.host.history import confirm_delivery
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import BgpRouteScope
from anthill.case.decision import TERMINAL_PROPOSAL, evaluate_response
from anthill.reasoning.graph import EpistemicState

DEVICE = "edge-a"
PREFIX = "198.51.100.0/24"
DESTINATION = "198.51.100.10"
CONFIG_LINE = "route-map IMPORT-UPLINK deny 5"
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
                blocks=(CONFIG_LINE,),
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
        tx.record(case.case_id, kind="initialized", **EPOCHS.model_dump())
        spans = {}
        captured = {}
        for row in records.values():
            config = row.origin == EvidenceOrigin.EXPLICIT_CONFIG
            command = "show running-config" if config else "show ip bgp"
            request = ReadRequest(
                request_id=f"request:{row.evidence_id}", case_id=case.case_id, device=DEVICE,
                operation="READ_CLI", args={"command": command},
            )
            raw = ()
            if config:
                header = f"hostname {DEVICE}\n! {row.evidence_id}\n".encode()
                line = (CONFIG_LINE + "\n").encode()
                data = header + line + b"!\nend\n"
                digest = store.raw_outputs(case.case_id).put(data)
                raw = (RawOutputRef(
                    stream="stdout", digest=digest, captured_bytes=len(data), capture_complete=True,
                ),)
                span = EvidenceSpan(
                    span_id=f"span:{row.evidence_id}",
                    observation_id=row.observation_id,
                    stream="stdout",
                    start_byte=len(header),
                    end_byte=len(header) + len(line),
                    blob_digest=digest,
                    slice_digest=sha256(line).hexdigest(),
                    retained_by=actor,
                    receipt_id=f"receipt:{row.evidence_id}",
                )
                spans[row.evidence_id] = span
                captured[row.evidence_id] = f"ev:{row.observation_id}:raw-cli"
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
                    raw_archive_status="AVAILABLE" if config else None,
                    raw_output_refs=raw,
                    payload={
                        "source": "CTBENCH_STATIC_REPLAY",
                        "executed_command": command,
                        "config_epoch": EPOCHS.config_epoch,
                    },
                )
            )
            tx.append_evidence(row)
            if config:
                tx.append_evidence(EvidenceRecord(
                    case_id=case.case_id, observation_id=row.observation_id,
                    evidence_id=captured[row.evidence_id], subject_key=row.observation_id,
                    origin=EvidenceOrigin.EXPLICIT_CONFIG, fact={"kind": "raw_cli"},
                    coverage=row.coverage, version=row.version, parser_version="fixture",
                ))
                tx.retain_span(case.case_id, spans[row.evidence_id])
        materials = [f"{row.evidence_id}@{evidence_pin(row)}" for row in records.values()]
        materials.extend(span.span_id for span in spans.values())
        assert confirm_delivery(
            tx, case.case_id, actor, "wire",
            {"events": [], "workbench": {
                "material_refs": materials,
                "evidence_working_set": [
                    {"material_ref": span.span_id, "text": CONFIG_LINE + "\n"}
                    for span in spans.values()
                ],
            }},
            [], materials,
        )
        [receipt] = [row for row in tx.diagnosis_events(case.case_id)
                     if row["kind"] == "material_delivered"]
        assert set(receipt["raw_spans"]) == {span.span_id for span in spans.values()}

    location = FaultLocation(
        device=DEVICE, object="IMPORT-UPLINK", fault_kind="INCORRECT",
        references=(spans[entry.evidence_id].span_id,),
    )
    selection = {"location_index": 0, "destination": DESTINATION, "fault_reason": "import-policy"}
    payload = {
        "kind": "CONCLUDE",
        "summary": "The entry rejects the peer's prefix.",
        "selected": [
            {
                "hypothesis": "hyp:test@1",
                "locations": [location.model_dump()],
                "output_selections": [selection],
                "reports": ["m:independent"],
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
        # Actual independent report and receipt are tested separately through SDK.
        with store.transaction(write=False) as tx:

            def assemble(proposal, chosen, basis):
                sources, index = freeze_result_sources(basis)
                versions = {row.evidence_id: row.version for row in sources.values()}
                return DiagnosisResult(
                    case_id=case.case_id,
                    case_revision=case.revision + 1,
                    proposal=proposal,
                    mechanisms={ref: item.mechanism for ref, item in chosen.items()},
                    source_bindings=sources,
                    basis_bindings=index,
                    evidence_versions=versions,
                    evidence_ids=tuple(versions),
                    config_epoch=EPOCHS.config_epoch,
                )

            return evaluate_response(
                TERMINAL_PROPOSAL.validate_python(action),
                case=case,
                state=state,
                evidence_version="policy",
                bind_version=lambda ref, *_: ref.rsplit("@", 1)[0],
                sources=lambda: response_sources(
                    tx, case.case_id, actor, EPOCHS, state, lambda *_: None
                ),
                require_reports=lambda *_: None,
                bind_report=lambda *_: None,
                check_output=scoring_line,
                assemble=assemble,
            )

    result, issue = admit(payload)
    assert issue is None
    first = spans[entry.evidence_id]
    assert result.source_bindings[first.span_id].span == first
    assert any(source.config_path == entry.source_span for source in result.source_bindings.values())
    expected_basis = {entry.evidence_id, *({"ev:peer"} if history == "processed" else set())}
    assert set(result.evidence_ids) == expected_basis | {captured[entry.evidence_id]}
    assert result.config_epoch == EPOCHS.config_epoch
    assert render_diagnosis_result(result, case.task.output_spec) == f"{DEVICE};{DESTINATION};import-policy"
    assert result.proposal.locations[0].references == (first.span_id,)
    with pytest.raises(ValidationError) as duplicate:
        admit(payload | {"selected": payload["selected"] * 2})
    assert duplicate.value.errors()[0]["loc"] == ("selected",)

    second = spans[binding.evidence_id]
    different_source = location.model_copy(update={"references": (second.span_id,)})
    selected = payload["selected"][0] | {"locations": [different_source.model_dump()]}
    rebound, issue = admit(payload | {"selected": [selected]})
    assert issue is None
    assert rebound.proposal.locations[0].references == (second.span_id,)
    assert set(rebound.evidence_ids) == expected_basis | {captured[binding.evidence_id]}
    assert rebound.source_bindings[second.span_id].observation_id == binding.observation_id
    assert rebound.source_bindings[second.span_id].span == second
    assert rebound.source_bindings[second.span_id].stdout_digest != result.source_bindings[first.span_id].stdout_digest

    # Delivered historic typed evidence remains lawful; it does not require a CLI declaration.
    typed, issue = admit(payload | {"selected": [
        selected | {"locations": [different_source.model_dump() | {"references": [binding.evidence_id]}]},
    ]})
    assert issue is None
    assert any(source.evidence_id == binding.evidence_id for source in typed.source_bindings.values())

    _, missing = admit(payload | {"selected": [
        selected | {"locations": [different_source.model_dump() | {"references": ["ev:foreign"]}]},
    ]})
    assert missing["code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
    with store.transaction() as tx:
        tx.mark_evidence_invalid(case.case_id, captured[binding.evidence_id], "Withdrawn.")
    _, invalid = admit(payload | {"selected": [selected]})
    assert invalid["code"] == "EVIDENCE_NOT_FOUND"
    _, issue = admit(payload | {"selected": [
        selected | {"locations": [location.model_dump() | {"device": "unrelated"}]},
    ]})
    assert any(row["code"] == "FAULT_LOCATION_DEVICE_MISMATCH" for row in issue["errors"])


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
