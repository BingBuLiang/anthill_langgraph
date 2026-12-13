"""Rejected citations leave all domain truth unchanged, not just the Case status."""

from collections import Counter

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_rejected_span_does_not_commit_domain_delta(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "atomic.db")
    counts = Counter()
    snapshots = []

    def snapshot():
        with store.transaction(write=False) as tx:
            return (
                tx.get(CASE),
                tx.scope(CASE),
                tx.topology(CASE),
                tx.observations(CASE),
                tx.evidence(CASE),
                tx.spans(CASE),
                tx.budget(CASE, "execution")[1].reservations,
                tuple(e for e in tx.diagnosis_events(CASE) if e["kind"] == "cognition_committed"),
            )

    def respond(ctx):
        assert ctx["capability"] == GDA
        counts[GDA] += 1
        if counts[GDA] == 1:
            snapshots.append(snapshot())
            ordinary = {
                "mechanism": "The fixture has an unknown state.",
                "rationale": "Check the state.",
                "fault_targets": ["EXAMPLE"],
            }
            return [
                (
                    "propose_hypotheses",
                    {
                        "hypotheses": [
                            ordinary,
                            ordinary | {"basis_refs": ["span:synthetic-not-committed"]},
                        ]
                    },
                )
            ]
        if counts[GDA] == 2:
            snapshots.append(snapshot())
            [feedback] = ctx["workbench"]["feedback"]
            assert feedback["outcome"] == "REJECTED", feedback
            assert not any(n["kind"]=="hypothesis" for n in ctx["workbench"]["cognition"]["nodes"])
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    # The current call reservation is a separate real execution fact.
    assert [snap[:6] + snap[7:] for snap in snapshots][0] == [
        snap[:6] + snap[7:] for snap in snapshots
    ][1]
    assert result.diagnosis_result is None
