"""KP-01 through KP-05: the real pool and typed journal, no provider or network."""

import json
from datetime import UTC, datetime

import pytest

from anthill.agents.general_diagnosis.terminal import ConcludeAction
from anthill.context.knowledge import project_knowledge
from anthill.contracts.errors import ContractViolation
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.evidence.references import evidence_pin
from anthill.evidence.status import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
    RelationKind,
)
from anthill.topology.pool import AddEdge, TopologyPool, UpsertNode
from anthill.topology.versions import topology_version

CASE = "case:view"
GDA, HVA = "diagnosis.general", "diagnosis.verifier"
OWNER = Producer(role=GDA, instance_handle="gda")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def source(key, *, raw=False):
    obs = ObservationRecord(
        case_id=CASE, observation_id=f"obs:{key}", request_id=key,
        device="fixture", operation="READ_CLI" if raw else "LOOKUP",
        status=ObservationStatus.SUCCEEDED, collected_at=NOW,
        payload={"output": "PRIVATE RAW BODY"},
        raw_archive_status="AVAILABLE",
        raw_output_refs=(RawOutputRef(stream="stdout", digest="a" * 64,
                                      captured_bytes=100, capture_complete=True),),
    )
    record = EvidenceRecord(
        case_id=CASE, observation_id=obs.observation_id, evidence_id=f"ev:{key}",
        subject_key="table/record", origin=EvidenceOrigin.OBSERVED_STATE, parser_version="fixture",
        fact={"kind": "raw_cli"} if raw else {"present": False},
        version=VersionAnchor(observed_at=NOW, state_epoch="before"),
        coverage=Coverage(
            domain="table/record",
            completeness=CoverageCompleteness.PARTIAL if raw else CoverageCompleteness.COMPLETE,
            negative_proof=(NegativeProofStatus.OPEN_WORLD if raw
                            else NegativeProofStatus.CLOSED_WORLD),
        ),
    )
    if not raw:
        return record, obs, None
    span = EvidenceSpan(
        span_id=f"span:{key}", observation_id=obs.observation_id, stream="stdout",
        start_byte=6, end_byte=12, blob_digest="a" * 64, slice_digest="b" * 64,
        retained_by="private-reader", receipt_id="private-receipt",
    )
    return record, obs, span


def link(src, dst, relation: RelationKind = "GROUNDS", version: str | int = 1):
    return Relation(
        producer=OWNER, source=BoundRef(ref=src, version=version),
        target=BoundRef(ref=dst, version=1), relation=relation,
        reason=None if relation == "GROUNDS" else "An explicit judgment.",
    )


def commit(state, call, **items):
    state.record_cognition(CognitionCommit(
        case_id=CASE, producer=OWNER, invocation=call, tool_call_id=call,
        request_digest=call, **items,
    ))


@pytest.fixture
def snapshot():
    pool = TopologyPool(case_id=CASE)
    for key in ("a", "b", "c", "restricted"):
        pool.apply(UpsertNode(id=key, type="object", basis="observed",
                              sources=["span:secret" if key == "restricted" else "span:known"]))
    pool.apply(AddEdge(source="a", target="b", relation="possible", basis="unresolved",
                       note="Unverified endpoint", sources=["task:question"]))
    pool.apply(AddEdge(source="b", target="c", relation="possible", basis="inferred",
                       sources=["span:known"]))
    topo = "topology:edge:e1"
    fact = source("negative")
    version = evidence_pin(fact[0])
    pin = f"ev:negative@{version}"
    sources = {pin: fact, "span:one": source("one", raw=True), "span:two": source("two", raw=True)}
    state = EpistemicState(case_id=CASE)
    commit(state, "create",
           hypotheses=[Hypothesis(ref=f"hyp:{n}", version=1, mechanism=f"Candidate {n}",
                                  producer=OWNER) for n in (1, 2, 3)],
           claims=[Claim(ref=f"claim:{n}", version=1, statement=f"Premise {n}",
                         producer=OWNER) for n in (1, 2, 3, 4)],
           explanations={"hyp:1": "Working explanation."},
           relations=[
               link("claim:1", "hyp:1", "SUPPORTS"), link("claim:2", "hyp:1", "REFUTES"),
               link("claim:1", "hyp:2"), link("claim:3", "claim:1"), link("claim:1", "claim:3"),
               link("ev:negative", "claim:3", version=version),
               link("span:one", "claim:2", version="span:one"),
               link("span:two", "claim:4", version="span:two"),
               link(topo, "claim:2", version=topology_version(pool.citation_basis()[topo])),
           ])
    reviews, results = {}, {}
    for n in (1, 2):
        target = f"hyp:{n}@1"
        reviews[f"m:{n}", target] = {
            "target_ref": target, "verdict": "SUPPORTED", "coverage": "FULL_MECHANISM",
            "reason": "Agent assessment.", "references": ["claim:1@1"], "source_pins": (pin,),
        }
        results[f"result:{n}"] = ConcludeAction.model_validate({
            "summary": f"Saved diagnosis {n}.", "hypothesis": target, "reports": [f"m:{n}"],
            "locations": [{"device": "fixture", "object": "record", "fault_kind": "OPERATIONAL",
                           "references": ["claim:1@1"]}],
            "explained_symptoms": [{"symptom": "s", "explanation": "Observed consequence."}],
        })
    return dict(topology=pool, state=state, can_view=lambda _: True,
                source_allowed=lambda ref, basis: ref != "span:secret",
                evidence_index=sources.get, evaluations=reviews, results=results)


def test_scoping_current_authorized_topology_only(snapshot):
    snapshot["evidence_index"] = lambda _: pytest.fail("Scoping must not expand E–C–H")
    view = project_knowledge("diagnosis.scoping", **snapshot)
    assert set(view) == {"topology"}
    graph = view["topology"]
    assert [node["id"] for node in graph["nodes"]] == ["a", "b", "c"]
    assert [edge["id"] for edge in graph["edges"]] == ["e1", "e2"]
    assert graph["edges"][0]["supports"] == [
        {"basis": "unresolved", "sources": ["task:question"], "note": "Unverified endpoint"},
    ]
    assert graph["edges"][0]["version_ref"].startswith("topology:edge:e1@")
    assert "secret" not in json.dumps(view)


def test_gda_no_display_caps_no_loss_of_existing_results(snapshot):
    extra = [Claim(ref=f"claim:x{i}", version=1, statement="A finding.", producer=OWNER)
             for i in range(65)]
    commit(snapshot["state"], "more", claims=extra,
           relations=[link(c.ref, "hyp:3") for c in extra])
    view = project_knowledge(GDA, **snapshot)
    assert len(view["cognition"]["nodes"]) == 72
    assert len(view["cognition"]["relations"]) == 74
    assert [e["target_ref"] for e in view["cognition"]["evaluations"]] == ["hyp:1@1", "hyp:2@1"]
    assert [r["result_ref"] for r in view["results"]] == ["result:1", "result:2"]
    assert [r["summary"] for r in view["results"]] == ["Saved diagnosis 1.", "Saved diagnosis 2."]
    assert not view["cognition"]["unavailable_dependencies_of"]
    assert json.dumps(view) == json.dumps(project_knowledge(GDA, **snapshot))


def test_hva_exact_closure_keeps_conflicts_cycles_but_not_other_uses(snapshot):
    snapshot["can_view"] = lambda pin: not pin.startswith("topology:node:c@")
    view = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)
    assert "results" not in view and view["topology"]["scope"] == "assignment_authorized"
    assert [edge["id"] for edge in view["topology"]["edges"]] == ["e1"]
    graph = view["cognition"]
    assert [n["ref"] for n in graph["nodes"]] == ["claim:1", "claim:2", "claim:3", "hyp:1"]
    assert graph["nodes"][-1]["rationale"] == "Working explanation."
    assert len(graph["relations"]) == 7
    assert {"SUPPORTS", "REFUTES", "GROUNDS"} == {e["relation"] for e in graph["relations"]}
    assert [e["message_id"] for e in graph["evaluations"]] == ["m:1"]
    assert {r["observation_id"] for r in view["evidence_index"]} == {"obs:negative", "obs:one"}
    assert "hyp:2" not in json.dumps(view) and "span:two" not in json.dumps(view)


def test_restricted_basis_no_disclosure_or_claim_of_closure(snapshot):
    snapshot["can_view"] = lambda pin: not pin.startswith(("span:one", "claim:3", "ev:negative"))
    snapshot["evidence_index"] = lambda _: pytest.fail("No authorized basis left to access")
    view = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)
    graph = view["cognition"]
    assert graph["unavailable_dependencies_of"] == ["claim:1@1", "claim:2@1", "hyp:1@1"]
    assert graph["evaluations"][0]["body_withheld"]
    assert not view["evidence_index"]
    assert not any(s in json.dumps(view) for s in ("span:one", "claim:3", "ev:negative",
                                                  "Agent assessment."))


def test_reprojection_drops_old_reports_and_inapplicable_results(snapshot):
    before = project_knowledge(GDA, **snapshot)
    commit(snapshot["state"], "revise", hypotheses=[
        Hypothesis(ref="hyp:1", version=2, mechanism="Updated mechanism.", producer=OWNER),
    ])
    snapshot["can_view"] = lambda pin: pin != "result:2"
    after = project_knowledge(GDA, **snapshot)
    assert "Candidate 1" not in json.dumps(after) and "Updated mechanism." in json.dumps(after)
    assert [r["message_id"] for r in after["cognition"]["evaluations"]] == ["m:2"]
    assert not after["results"]
    assert len(before["results"]) == 2 and "Candidate 1" in json.dumps(before)
    assert snapshot["state"].hypothesis_at("hyp:1", 1).mechanism == "Candidate 1"
    for forbidden in ("hyp:1@1", "hyp:1", "hyp:missing@1"):
        with pytest.raises(ContractViolation, match="REQUEST_TARGET_UNAVAILABLE"):
            project_knowledge(HVA, targets=[forbidden], **snapshot)


def test_negative_scope_and_span_index_do_not_duplicate_or_infer_body(snapshot):
    view = project_knowledge(GDA, **snapshot)
    absent, one, two = view["evidence_index"]
    assert absent["present"] is False and absent["operation"] == "LOOKUP"
    assert absent["coverage"] == {"domain": "table/record", "completeness": "COMPLETE",
                                  "negative_proof": "CLOSED_WORLD"}
    assert absent["version"]["state_epoch"] == "before"
    for index in (one, two):
        assert index["coverage"]["negative_proof"] == "OPEN_WORLD"
        assert (index["span"]["start_byte"], index["span"]["end_byte"]) == (6, 12)
        assert index["capture"]["captured_bytes"] == 100 and "present" not in index
    assert one["observation_id"] != two["observation_id"]
    assert one["span"]["slice_digest"] == two["span"]["slice_digest"]
    assert not any(t in json.dumps(view) for t in ("PRIVATE RAW BODY", "private-reader",
                                                  "private-receipt"))


def test_fail_closed_on_wrong_case_and_wrong_source(snapshot):
    snapshot["evidence_index"] = lambda _: source("wrong", raw=True)
    view = project_knowledge(GDA, **snapshot)
    assert not view["evidence_index"] and view["cognition"]["unavailable_dependencies_of"]
    snapshot["topology"] = TopologyPool(case_id="cross-case")
    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        project_knowledge(GDA, **snapshot)


def test_assignment_recheck_does_not_reuse_previous_grants_or_reviews(snapshot):
    old = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)
    snapshot["can_view"] = lambda pin: pin not in {"hyp:1@1", "m:1", "m:2"}
    current = project_knowledge(HVA, targets=["hyp:2@1"], **snapshot)
    assert old["cognition"]["evaluations"] and not current["cognition"]["evaluations"]
    assert "hyp:1@1" not in json.dumps(current) and "span:one" not in json.dumps(current)
    with pytest.raises(ContractViolation, match="REQUEST_TARGET_UNAVAILABLE"):
        project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)


def test_evidence_revision_cannot_silently_rebind_an_old_edge(snapshot):
    lookup = snapshot["evidence_index"]
    record, obs, span = source("negative")
    updated = record.model_copy(update={"version": VersionAnchor(observed_at=NOW,
                                                                  state_epoch="after")})
    snapshot["evidence_index"] = lambda p: ((updated, obs, span) if p.startswith("ev:")
                                             else lookup(p))
    view = project_knowledge(GDA, **snapshot)
    assert "claim:3@1" in view["cognition"]["unavailable_dependencies_of"]
    assert not any(row["evidence_id"] == "ev:negative" for row in view["evidence_index"])
    assert not any(r["source"]["ref"] == "ev:negative" for r in view["cognition"]["relations"])
