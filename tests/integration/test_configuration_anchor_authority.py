"""Committed-source and epoch authority in the production FINISH path."""

import pytest
import test_runtime_evaluation as runtime
from test_configuration_fault_anchor import runtime_anchor

from anthill.case.records import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.evidence.sources import evidence_source
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize(
    ("alter", "reason"),
    [
        ({"sources": ["E990"]}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"sources": ["E991"]}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"sources": ["E992"]}, "DIAGNOSIS_BASIS_NOT_DELIVERED"),
        ({"device": "OTHER"}, "FAULT_LOCATION_DEVICE_MISMATCH"),
        (
            {
                "fault_kind": "OPERATIONAL",
            },
            "FAULT_LOCATION_WRONG_SOURCE",
        ),
    ],
)
async def test_claimed_anchor_identity_does_not_authorize_its_source(
    tmp_path, monkeypatch, alter, reason
):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    result, [denial], _ = await runtime_anchor(
        store, monkeypatch, alter=alter,
        precheck_error=reason if "sources" in alter else None,
    )
    assert denial["reason_code"] == reason
    assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None


@pytest.mark.parametrize("transition", ["unknown", "epoch", "state"])
async def test_authority_change_between_proposal_and_finish(tmp_path, monkeypatch, transition):
    store = SQLiteDomainStore(tmp_path / "authority.db")

    def update(tx):
        revision = tx.get(runtime.CASE).revision
        if transition == "epoch":
            tx.record(runtime.CASE, kind="runtime_epochs", config_epoch="updated", state_epoch=None)
        else:
            tx.record(runtime.CASE, kind="runtime_epochs", config_epoch="cfg", state_epoch="updated" if transition=="state" else None)
        assert tx.get(runtime.CASE).revision == revision

    result, [finish], spans = await runtime_anchor(store, monkeypatch, transition=update)
    # The expired evidence also invalidates the selected review, checked before sources.
    assert finish["reason_code"] == "RCA_REPORT_NOT_CITED_OR_DELIVERED"
    assert finish["detail"][0]["field_path"] == "reports[0]"
    assert result.diagnosis_result is None
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        with pytest.raises(ContractViolation, match="EVIDENCE_VERSION_MISMATCH"):
            evidence_source(tx, runtime.CASE, spans[0])
        assert tx.get(runtime.CASE).status == CaseStatus.STOPPED
        assert not any(e["kind"] == "finished" for e in tx.diagnosis_events(runtime.CASE))


async def test_rejected_configuration_citation_can_be_corrected(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    result, [denied, accepted], _ = await runtime_anchor(
        store,
        monkeypatch,
        alter={"fault_kind": "OPERATIONAL"},
        correct={},
    )
    assert denied["reason_code"] == "FAULT_LOCATION_WRONG_SOURCE"
    assert accepted["outcome"] == "ACCEPTED"
    assert denied["actor"] == accepted["actor"]
    assert result.status == CaseStatus.COMPLETED
