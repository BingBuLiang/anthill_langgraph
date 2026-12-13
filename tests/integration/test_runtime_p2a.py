"""An explicit unresolved condition survives both FINISH and reopening the Case."""

from test_runtime_evaluation import CASE, diagnose

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

PROPOSE = (
    "propose_hypotheses",
    {
        "hypotheses": [
            {
                "mechanism": "The local state blocks this operation.",
                "rationale": "Check the observed status.",
                "fault_targets": ["EXAMPLE"],
            }
        ]
    },
)
ABSTAIN = (
    "propose_result",
    {
        "kind": "ABSTAIN",
        "reason": "Independent support is unavailable.",
    },
)


def finish(feedback):
    return "finish", {"content": "No complete diagnosis.", "references": [feedback[0]["result"]]}


async def test_terminal_abstain_preserves_explicit_unresolved_condition(tmp_path, monkeypatch):
    unresolved = "The local interface state remains unknown."
    store = SQLiteDomainStore(tmp_path / "limited.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        items = ctx["workbench"]["feedback"]
        if turns == 1:
            return [PROPOSE]
        assert items[0]["outcome"] == "EXECUTED", items
        if turns == 2:
            return [
                (
                    "propose_result",
                    {
                        "kind": "ABSTAIN",
                        "reason": "A material condition is unknown.",
                        "unresolved": [unresolved],
                        "limitations": [unresolved],
                    },
                )
            ]
        return [finish(items)]

    result, _ = await diagnose(store, monkeypatch, respond, quotas={BudgetResource.LLM_CALL: 3})
    assert result.status is CaseStatus.ABSTAINED and turns == 3
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        saved = tx.get(CASE).diagnosis_result
        assert saved == result.diagnosis_result
        assert saved.proposal.limitations == saved.proposal.unresolved == (unresolved,)
        assert len([e for e in tx.diagnosis_events(CASE) if e["kind"] == "finished"]) == 1
