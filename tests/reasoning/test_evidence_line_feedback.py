"""Evidence line recovery must never read or charge an archive."""
import json
from types import SimpleNamespace

import pytest

from anthill.evidence.tools import _line_bounds
from anthill.reasoning.tools import _evidence_lines


class Receipts:
    def __init__(self, ranges, refs, *, observation="O1"):
        self.ranges, self.refs, self.observation = ranges, refs, observation

    def diagnosis_events(self, case):
        return [{"kind": "action", "name": "record_evidence", "outcome": "EXECUTED",
                 "turn": "turn", "ordinal": 0,
                 "result": {"observation_id": self.observation, "evidence_refs": self.refs}}]

    def turn(self, case, turn):
        args = {"observation_id": self.observation, "line_ranges": self.ranges}
        return "actor", {"tool_calls": [{"function": {"arguments": json.dumps(args)}}]}, True

    def raw_outputs(self, case):
        raise AssertionError("feedback must not scan the archive")

    def budget(self, case):
        raise AssertionError("feedback must not consume budget")


@pytest.mark.parametrize("data, selection", [
    ("一行\n二行\n三行".encode(), (2, 2)),
    (b"first\r\nsecond\r\nthird\r\n", (2, 3)),
    (b"first\nsecond\n", (1, 1)),
    (b"first\nsecond", (2, 2)),
])
def test_line_selection_receipt_is_reused_without_scanning(data, selection):
    start, end = _line_bounds(data, [selection])[0]
    assert data.count(b"\n", 0, start) + 1 == selection[0]
    assert data.count(b"\n", 0, end - 1) + 1 == selection[1]
    span = SimpleNamespace(span_id="E1", observation_id="O1", start_byte=start, end_byte=end)
    tx = Receipts([list(selection)], ["E1"])
    for _ in range(3):
        assert _evidence_lines(tx, "case", span) == [list(selection)]


def test_missing_or_inconsistent_mapping_never_fabricates_lines():
    span = SimpleNamespace(span_id="E1", observation_id="O1")
    assert _evidence_lines(Receipts([[2, 3]], ["E2"]), "case", span) is None
    assert _evidence_lines(Receipts([[2, 3], [4, 4]], ["E1"]), "case", span) is None
    assert _evidence_lines(Receipts([[2, 3]], ["E1"], observation="O2"), "case", span) is None
