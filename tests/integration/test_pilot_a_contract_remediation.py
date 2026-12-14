"""An ordinary rationale revision can use direct observed evidence without forced verification."""

from collections import Counter

from test_p4_a_2_vertical_slices import RecordEnvironment, read
from test_runtime_evaluation import CASE, GDA, diagnose

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import EpistemicState


async def test_vertical_ordinary_revision_uses_direct_observation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "revision.db")
    env = RecordEnvironment()
    calls = Counter()

    def respond(ctx):
        assert ctx["capability"] == GDA
        calls[GDA] += 1
        n = calls[GDA]
        feedback = ctx["workbench"]["feedback"]
        if n == 1:
            return [read()]
        if n == 2:
            assert feedback[0]["outcome"] == "EXECUTED"
            [source] = [ref for ref in ctx["workbench"]["material_refs"] if ref.startswith("ev:")]
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A local condition explains the observed state.",
                                "rationale": "The local record supplies a distinct candidate.",
                                "basis_refs": [source],
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                )
            ]
        if n == 3:
            return [
                (
                    "revise_hypothesis",
                    {
                        "ref": feedback[0]["result"]["hypotheses"][0],
                        "rationale": "The upstream cause needs investigation.",
                    },
                )
            ]
        if n == 4:
            assert feedback[0]["outcome"] == "EXECUTED"
            return [("propose_result", {"kind": "ABSTAIN", "reason": "More evidence is needed."})]
        return [
            (
                "finish",
                {"content": "No established mechanism.", "references": [feedback[0]["result"]]},
            )
        ]

    result, wires = await diagnose(store, monkeypatch, respond, environment=env)
    assert result.status == CaseStatus.ABSTAINED
    assert calls[GDA] == len(wires) == 5 and len(env.adapter.calls) == 1
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        state = EpistemicState.from_events(CASE, log)
        [ref] = state.hypothesis_refs
        hypothesis = state.hypothesis(ref)
        assert state.explanation(ref,hypothesis.version) == "The upstream cause needs investigation."
        assert hypothesis.version == 1
        assert tx.evidence(CASE)
        assert not any(e.get("outcome") == "REPORTED" and "reviews" in tx.message(CASE, e["message_id"]) for e in log)
