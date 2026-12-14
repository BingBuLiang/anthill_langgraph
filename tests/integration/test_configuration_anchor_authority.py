"""Committed-source and epoch authority in the production FINISH path."""

import pytest
import test_runtime_evaluation as runtime
from test_configuration_fault_anchor import RAW, runtime_anchor

from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize(
    ("alter", "reason"),
    [
        ({"evidence": "span:foreign-case"}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"evidence": "receipt:foreign-case"}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"evidence": "receipt:local-record"}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"device": "OTHER"}, "CONFIGURATION_ANCHOR_DEVICE_MISMATCH"),
        (
            {
                "kind": "NON_CONFIGURATION",
                "fault_kind": None,
                "entry": "observed state",
                "expected_spec": None,
            },
            "CONFIGURATION_ANCHOR_WRONG_SOURCE",
        ),
    ],
)
async def test_claimed_anchor_identity_does_not_authorize_its_source(
    tmp_path, monkeypatch, alter, reason
):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    result, [denial], _ = await runtime_anchor(
        store, monkeypatch, alter=alter,
        precheck_error=reason if "evidence" in alter else None,
    )
    assert denial["reason_code"] == reason
    assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None


@pytest.mark.parametrize("transition", ["invalidated", "epoch", "superseded"])
async def test_authority_change_between_proposal_and_finish(tmp_path, monkeypatch, transition):
    store = SQLiteDomainStore(tmp_path / "authority.db")

    def update(tx):
        revision = tx.get(runtime.CASE).revision
        if transition == "epoch":
            tx.record(runtime.CASE, kind="runtime_epochs", config_epoch="updated", state_epoch=None)
        else:
            tx.mark_evidence_invalid(runtime.CASE, RAW, transition)
        assert tx.get(runtime.CASE).revision == revision

    result, [finish], _ = await runtime_anchor(store, monkeypatch, transition=update)
    assert finish["reason_code"] == (
        "EVIDENCE_STALE" if transition == "epoch" else "EVIDENCE_NOT_FOUND"
    )
    assert result.diagnosis_result is None
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.get(runtime.CASE).status == CaseStatus.STOPPED
        assert not any(e["kind"] == "finished" for e in tx.diagnosis_events(runtime.CASE))


async def test_rejected_configuration_citation_can_be_corrected(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    result, [denied, accepted], _ = await runtime_anchor(
        store,
        monkeypatch,
        alter={"object": "interface OTHER"},
        correct={},
    )
    assert denied["reason_code"] == "CONFIGURATION_ANCHOR_SCOPE_NOT_FOUND"
    assert accepted["outcome"] == "ACCEPTED"
    assert denied["actor"] == accepted["actor"]
    assert result.status == CaseStatus.COMPLETED
