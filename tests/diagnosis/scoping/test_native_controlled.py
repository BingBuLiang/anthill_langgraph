"""Scoping Workbench projection remains read-only and source-bound."""

from datetime import UTC, datetime

from anthill.case.records import DiagnosisGoal
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.workbench.views import (
    ContextPack,
    EvidenceSummary,
    PackScope,
    PackTaskConstraints,
    PackTopology,
)
from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
)
from anthill.evidence.records import Coverage, VersionAnchor
from anthill.host.scopes import ScopeReadiness
from anthill.workbench.scoping import scoping_model_input

OP = "READ_BGP_PEER_STATUS"

def context(*, evidence=False, operations=None):
    summary = ()
    if evidence:
        summary = (EvidenceSummary(
            evidence_id="ev:existing", observation_id="obs:existing", subject_key="CE:bgp",
            origin=EvidenceOrigin.OBSERVED_STATE,
            coverage=Coverage(domain="CE:bgp", completeness=CoverageCompleteness.PARTIAL,
                              negative_proof=NegativeProofStatus.UNKNOWN),
            version=VersionAnchor(
                config_epoch="config:1", state_epoch="state:1",
                observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            epoch_match=EpochMatch.MATCH, active=True,
            parser_version="test", semantic_model_version="test",
            fact={"peers": [{"peer": "192.0.2.2", "state": "Established"}]},
        ),)
    return ContextPack(
        case_id="case:controlled", diagnosis_goal=DiagnosisGoal.single_symptom("route unavailable"),
        task_constraints=PackTaskConstraints(
            revision=0, readable_devices=("CE",), denied_read_devices=("ISP",),
            excluded_fault_targets=(), allowed_operations=(OP,), denied_operations=()),
        investigation_scope=PackScope(
            scope_id="scope:1", revision=0, readiness=ScopeReadiness.READY,
            readiness_detail="", observation_targets=("CE",), fault_search_targets=("CE",),
            frontier_targets=(), protocol_domains=()),
        evidence_summary=summary,
        target_epochs=ContextEpochs(config_epoch="config:1", state_epoch="state:1"),
        topology=PackTopology(),
        available_capabilities=(), budget_stage="VERIFICATION", remaining_budget={},
        authorized_investigation={"network_read_operations_by_device": (
            operations if operations is not None else {"CE": [OP]}
        )},
    )


def test_scoping_view_retains_evidence_and_authorization_without_mutating_host_context():
    pack = context(evidence=True)
    original = pack.model_dump(mode="json", exclude_defaults=True)
    view = scoping_model_input(pack)
    assert view["diagnosis_goal"] == original["diagnosis_goal"]
    assert view["task_constraints"] == {
        key: value for key, value in original["task_constraints"].items()
        if key not in {"revision", "readable_devices", "allowed_operations"}
    }
    assert view["authorized_investigation"] == original["authorized_investigation"]
    assert view["evidence_summary"] == original["evidence_summary"]
    assert "budget_stage" not in view
    assert pack.model_dump(mode="json", exclude_defaults=True) == original


def test_scoping_view_uses_capture_locators_for_edges_with_multiple_sources():
    from anthill.topology.details import TopologyEdgeDetail, TopologySupport

    left, right = (ObjectRef(object_type="INTERFACE", identity={"device": dev, "name": "eth0"})
                   for dev in ("CE", "ISP"))
    edge = TopologyEdgeDetail(
        id="topology:edge:fixture", relation_type="PHYSICAL_LINK",
        source_object=left, target_object=right,
        sources=tuple(TopologySupport(
            edge_ref="topology:edge:fixture", origin=origin, applicability="CURRENT",
            material_refs=(ref,), observation_refs=(f"obs:{ref}",),
        ) for origin, ref in (("AGENT_PROPOSED", "receipt:a"), ("OBSERVATION_DERIVED", "ev:b"))),
    )
    pack = context().model_copy(update={"topology": PackTopology(edges=(edge,))})
    [visible] = scoping_model_input(pack)["topology"]["edges"]
    assert visible == edge.model_dump(mode="json", exclude_defaults=True, exclude={"sources"}) | {
        "source_captures": ["obs:ev:b", "obs:receipt:a"],
        "source_origins": ["AGENT_PROPOSED", "OBSERVATION_DERIVED"],
    }
    assert pack.topology.edges[0].sources == edge.sources
