"""Legal E–C–H conclusions survive an interrupted verification without a fake report."""

from collections import Counter

from test_runtime_evaluation import (
    CASE,
    FACT,
    GDA,
    HVA,
    INSPECT,
    WAIT,
    append_observation,
    diagnose,
)

from anthill.host.report_authority import evaluation_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_interrupted_hva_preserves_claim_before_honest_failure(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "interrupted.db")
    counts = Counter()
    identity = []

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
                                    "ref": "local:proof",
                                    "statement": "The recorded state was closed.",
                                    "status": "SUPPORTED",
                                    "rationale": "The independent viewer saw the source.",
                                    "basis_refs": [FACT],
                                }
                            ]
                        },
                    )
                ]
            assert n == 3 and feedback[0]["outcome"] == "EXECUTED"
            # A real SDK response without a complete native action batch cannot
            # contribute a formal Report or a fabricated negative finding.
            return []
        assert cap == GDA
        if n == 1:
            append_observation(store)
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            {
                                "mechanism": "A closed state explains the task.",
                                "rationale": "Check the state.",
                                "fault_targets": ["EXAMPLE"],
                            }
                        ]
                    },
                )
            ]
        if n == 2:
            hypothesis = feedback[0]["result"]["hypotheses"][0]
            return [
                (
                    "request",
                    {
                        "receiver": HVA,
                        "content": "Review the proposed mechanism.",
                        "references": [hypothesis],
                    },
                ),
                WAIT,
            ]
        if n == 3:
            [event] = ctx["events"]
            identity.append(event["system"]["request_id"])
            assert event["system"]["reason_code"] == "INVALID_MODEL_OUTPUT"
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert result.diagnosis_result is None
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert len(identity) == 1 and not tx.relations(CASE)
        claim = next(
            e["payload"]["claims"][0]
            for e in log
            if e["kind"] == "cognition_committed" and e["payload"]["claims"]
        )
        assert claim["statement"] == "The recorded state was closed."
        assert not any(e["kind"] == "independent_evaluation" for e in log)
        assert not any(e.get("name") == "report" for e in log)
        owner = tx.execution(CASE)[0]
        assert not evaluation_delivered(tx, CASE, owner, "v:invented")
