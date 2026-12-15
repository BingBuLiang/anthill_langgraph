"""Synthetic L5 component tests for policy scope and presentation."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from anthill.case.records import CaseRecord, DiagnosisGoal, OutputSpec, TaskContract
from anthill.reasoning.records import Hypothesis, Producer, CognitionCommit
from anthill.host.epochs import ContextEpochs
from anthill.case.diagnosis import DiagnosisResult
from anthill.case.result_contract import FaultLocation
from anthill.case.decision_basis import freeze_result_sources
from anthill.evidence.pool import register_span
from anthill.network.reads import ReadRequest
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.ctbench.output import scoring_line
from anthill.entrypoints.presentation import render_diagnosis_result

from anthill.host.decision_sources import response_sources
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

    route = BgpRouteScope(device=DEVICE,vrf="default",afi_safi="ipv4",table=view,prefix=PREFIX,peer=peer)
    lines = [CONFIG_LINE, f"neighbor {PEER} route-map IMPORT-UPLINK in", route.domain]
    if history in {"processed","omitted"}:
        lines.append(f"{PEER} Established")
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
        for index, text in enumerate(lines):
            config = index < 2
            command = "show running-config" if config else "show ip bgp"
            request = ReadRequest(request_id=f"request:{index}",case_id=case.case_id,device=DEVICE,
                                  operation="READ_CLI",args={"command":command})
            header = f"hostname {DEVICE}\n".encode() if config else b""
            line = (text+"\n").encode()
            data = header + line + (b"end\n" if config else b"")
            raw=RawOutputRef(stream="stdout",digest=store.raw_outputs(case.case_id).put(data),
                            captured_bytes=len(data),capture_complete=True)
            row=tx.register_observation(ObservationRecord(
                observation_id=request.request_id, request_id=request.request_id,case_id=case.case_id,
                device=DEVICE, operation=request.operation,status="SUCCEEDED",collected_at=datetime.now(UTC),
                request=request, raw_archive_status="AVAILABLE",raw_output_refs=(raw,),
                payload={"source":"CTBENCH_STATIC_REPLAY","executed_command":command,**EPOCHS.model_dump()}))
            span=register_span(tx,case.case_id,row.observation_id,raw,len(header),line)
            spans[span.span_id]=span
        tx.record(case.case_id,kind="material_delivered",actor=actor,turn="wire",
                  refs=list(spans),raw_spans=list(spans))

    location = FaultLocation(
        device=DEVICE, object="IMPORT-UPLINK", fault_kind="INCORRECT",
        references=(spans["E1"].span_id,),
    )
    selection = {"location_index": 0, "destination": DESTINATION, "fault_reason": "import-policy"}
    payload = {
        "kind": "CONCLUDE",
        "summary": "The entry rejects the peer's prefix.",
        "hypothesis": "hyp:test@1",
        "locations": [location.model_dump()],
        "output_selections": [selection],
        "reports": ["m:independent"],
        "explained_symptoms": [
            dict(
                symptom=case.task.goal.symptoms[0].symptom_id,
                explanation="Filtering accounts for the missing route.",
            )
        ],
        "basis": ["E1"] + (["E4"] if history == "processed" else []),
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
    first = spans["E1"]
    assert result.source_bindings[first.span_id].span == first
    assert result.source_bindings["E1"].observation_id == "O1"
    expected_basis = {"E1", *({"E4"} if history == "processed" else set())}
    assert set(result.evidence_ids) == expected_basis | {"E1"}
    assert result.config_epoch == EPOCHS.config_epoch
    assert render_diagnosis_result(result, case.task.output_spec) == f"{DEVICE};{DESTINATION};import-policy"
    assert result.proposal.locations[0].references == (first.span_id,)
    with pytest.raises(ValidationError) as duplicate:
        admit(payload | {"selected": [payload, payload]})
    assert duplicate.value.errors()[0]["loc"] == ("selected",)

    second = spans["E2"]
    different_source = location.model_copy(update={"references": (second.span_id,)})
    selected = payload | {"locations": [different_source.model_dump()]}
    rebound, issue = admit(selected)
    assert issue is None
    assert rebound.proposal.locations[0].references == (second.span_id,)
    assert set(rebound.evidence_ids) == expected_basis | {"E2"}
    assert rebound.source_bindings[second.span_id].observation_id == second.observation_id
    assert rebound.source_bindings[second.span_id].span == second
    assert rebound.source_bindings[second.span_id].span.blob_digest != result.source_bindings[first.span_id].span.blob_digest

    _, missing = admit(selected | {"locations": [different_source.model_dump() | {"references": ["E999"]}]})
    assert missing["code"] == "DIAGNOSIS_BASIS_NOT_DELIVERED"
    _, issue = admit(selected | {"locations": [location.model_dump() | {"device": "unrelated"}]})
    assert any(row["code"] == "FAULT_LOCATION_DEVICE_MISMATCH" for row in issue["errors"])


    with store.transaction() as tx:
        tx.record(case.case_id, kind="runtime_epochs",config_epoch="new",state_epoch=EPOCHS.state_epoch)
    _, invalid = admit(selected)
    assert invalid["code"] == "EVIDENCE_VERSION_MISMATCH"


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
