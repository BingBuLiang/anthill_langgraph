"""Refutation authority is not the receiver's Workbench projection."""

import json

import pytest
from test_rca_hva_admission import PRIVATE_COUNTER, run_pair
from test_runtime_evaluation import GDA

from anthill.case.records import CaseStatus


@pytest.mark.parametrize(
    "condition",
    [
        "recipient_allowed",
        "recipient_denied",
        "source_invalidated",
        "late_recipient_denial",
    ],
)
async def test_c07_refutation_authority_is_not_the_recipient_view(tmp_path, monkeypatch, condition):
    result, finish, wires, reviews = await run_pair(
        tmp_path,
        monkeypatch,
        mode=condition,
        conflict=True,
    )
    assert [row["reviews"][0]["verdict"] for row in reviews] == ["REFUTED", "SUPPORTED"]
    if condition == "source_invalidated":
        assert result.status == CaseStatus.COMPLETED
        assert result.diagnosis_result.proposal.report_refs == (reviews[1]["message_id"],)
        return
    assert result.status == CaseStatus.STOPPED and result.diagnosis_result is None
    assert finish["outcome"] == "REJECTED"
    if condition != "late_recipient_denial":
        assert finish["reason_code"] == "RCA_CONTESTED_MECHANISM"
    if condition == "recipient_denied":
        for ctx in wires:
            if ctx["capability"] == GDA:
                assert PRIVATE_COUNTER not in json.dumps(ctx)
                assert reviews[0]["message_id"] not in json.dumps(ctx)
