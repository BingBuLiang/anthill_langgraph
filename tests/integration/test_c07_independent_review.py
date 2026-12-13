"""A later support cannot silently erase earlier, still applicable adverse evidence."""

import pytest
from test_rca_hva_admission import run_pair
from test_runtime_evaluation import GDA


@pytest.mark.parametrize(
    "review",
    [
        "attempt_override",
        "forged_producer",
        "unknown_then_corrected",
        "omitted",
    ],
)
async def test_current_refutation_requires_review_on_real_sdk_wire(tmp_path, monkeypatch, review):
    result, finish, wires, reviews = await run_pair(
        tmp_path,
        monkeypatch,
        mode=review,
        conflict=True,
    )
    assert finish["outcome"] == "REJECTED" and result.diagnosis_result is None
    assert finish["reason_code"] == "RCA_CONTESTED_MECHANISM"
    assert reviews[0]["evaluation"]["target_ref"] == reviews[1]["evaluation"]["target_ref"]
    root = [ctx for ctx in wires if ctx["capability"] == GDA]
    assert {r["ref"] for r in root[3]["workbench"]["evaluations"]} == {r["ref"] for r in reviews}
    if review != "omitted":
        assert any(
            f["outcome"] == "REJECTED"
            for ctx in wires
            if ctx["capability"] != GDA
            for f in ctx["workbench"]["feedback"]
        )
