"""An anchor identifies one byte interval of one original capture."""

import pytest
from pydantic import ValidationError

from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.coverage import range_gaps


@pytest.mark.parametrize(
    "defect",
    [
        {"start_byte": -1},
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
        span_id="E1",
        observation_id="O1",
        stream="stdout",
        start_byte=1,
        end_byte=10,
        blob_digest="0" * 64,
        slice_digest="f" * 64,
    )
    with pytest.raises(ValidationError):
        EvidenceSpan(**(fields | defect))


def test_overlapping_reads_do_not_cover_unread_bytes():
    assert range_gaps((0, 20), [(9, 15, "a"), (2, 10, "b"), (9, 15, "a"), (16, 20, "c")]) == [
        (0, 2),
        (15, 16),
    ]
