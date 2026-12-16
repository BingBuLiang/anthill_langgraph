"""An anchor identifies one byte interval of one original capture."""

import pytest
from pydantic import ValidationError

from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.coverage import range_gaps


@pytest.mark.parametrize(
    "defect",
    [
        {"start_byte": -1},
        {"captured_bytes": 9},
        {"truncated": True},
        {"end_byte": 1},
        {"end_byte": 0},
        {"blob_digest": "md5:abc"},
        {"slice_digest": "a" * 63},
        {"slice_digest": "A" * 64},
        {"span_id": "O1"},
        {"span_id": "E0"},
    ],
)
def test_invalid_anchor(defect):
    fields = dict(
        device="fixture", command="display", origin="UNKNOWN",
        captured_bytes=10, capture_complete=True, truncated=False,
        coverage={"domain": "fixture"}, version={"observed_at": "2026-01-01T00:00:00Z"},
        initiator=None, executor=None,
        span_id="E1",
        observation_id="O1",
        stream="stdout",
        start_byte=1,
        end_byte=10,
        blob_digest="0" * 64,
        slice_digest="f" * 64,
    )
    EvidenceSpan(**fields)
    with pytest.raises(ValidationError):
        EvidenceSpan(**(fields | defect))


def test_overlapping_reads_do_not_cover_unread_bytes():
    assert range_gaps((0, 20), [(9, 15, "a"), (2, 10, "b"), (9, 15, "a"), (16, 20, "c")]) == [
        (0, 2),
        (15, 16),
    ]
