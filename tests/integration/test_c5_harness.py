"""C5 regressions on actual SDK requests, Host delivery and SQLite commits."""

from anthill.contracts.cognition import (
    BoundRef,
    Claim,
    ClaimEvaluation,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
)
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.workbench.cognition import cognition_view


def test_projection_retains_older_counterevidence_and_independent_disagreement():
    state = EpistemicState(case_id="case:projection")
    gda = Producer(role="diagnosis.general", instance_handle="i:general")
    hva = Producer(role="diagnosis.verifier", instance_handle="i:review")
    h = BoundRef(ref="hyp:target", version=1)
    c = BoundRef(ref="claim:disputed", version=1)
    source = BoundRef(ref="evidence:counter", version="capture-v1")
    newer_claims = tuple(
        Claim(ref=f"claim:other-{i}", statement=f"Unrelated claim {i}", version=1, producer=gda)
        for i in range(26)
    )
    recent_supports = tuple(
        Relation(
            source=BoundRef(ref=f"evidence:{i}", version="capture-v1"),
            target=h,
            relation="SUPPORTS",
            producer=gda,
        )
        for i in range(50)
    )
    base = dict(case_id=state.case_id, invocation="test", request_digest="test")
    state.record_cognition(
        CognitionCommit(
            **base,
            tool_call_id="gda",
            revision=1,
            producer=gda,
            hypotheses=(
                Hypothesis(ref=h.ref, mechanism="Possible mechanism", rationale="Investigate"),
            ),
            claims=(
                Claim(ref=c.ref, statement="Disputed condition", version=1, producer=gda),
                *newer_claims,
            ),
            evaluations=(
                ClaimEvaluation(subject=c, status="PROVISIONAL", basis=(source,), producer=gda),
            ),
            relations=(
                Relation(source=source, target=h, relation="REFUTES", producer=gda),
                *recent_supports,
            ),
        )
    )
    state.record_cognition(
        CognitionCommit(
            **base,
            tool_call_id="hva",
            revision=2,
            producer=hva,
            evaluations=(
                ClaimEvaluation(subject=c, status="REFUTED", basis=(source,), producer=hva),
            ),
        )
    )

    def material(_ref, _field):
        return "capture-v1"

    overview = cognition_view(state, material)
    claims = [row for row in overview["nodes"] if row["kind"] == "claim"]
    assert len(claims) == 24
    [disputed] = [row for row in claims if row["ref"] == c.ref]
    assert {row["status"] for row in disputed["evaluations"]} == {"PROVISIONAL", "REFUTED"}
    for view in (overview, cognition_view(state, material, focus_refs=(h.ref,), bounded=False)):
        assert len(view["relations"]) == 48
        assert view["relations"][0]["relation"] == "REFUTES"
        assert view["relations"][0]["source"]["ref"] == source.ref
    assert len(cognition_view(state, material, bounded=False)["relations"]) == 51
