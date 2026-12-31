"""The model sees a device index. Capture identity and delivery remain independent."""

from copy import deepcopy

import pytest

from anthill.context.projection import model_input


def project(rows):
    original = deepcopy(rows)
    view = model_input({"projection": {"observation_summary": rows}, "events": []})
    assert rows == original
    return view["projection"]["observation_summary"]


STAMP = {"origin": "CLI", "collected_at": "2026-12-30T00:00:00Z"}
ROW = {"observation_id": "O1", "command": "show route", "total_lines": 10}
STATIC = {**ROW, **STAMP, "device": "A", "_static": True, "status": "SUCCEEDED",
          "truncated": False, "visible_ranges": [], "delivered_ranges": []}


def test_summary_groups_by_device_and_preserves_live_metadata():
    assert project([]) == {}
    live = {**STATIC, "device": "B", "observation_id": "O2", "_static": False}
    assert project([STATIC, live]) == {
        "A": [ROW], "B": [{**ROW, **STAMP, "observation_id": "O2"}],
    }


@pytest.mark.parametrize("changes", [
    {"truncated": True}, {"total_lines": 0}, {"status": "FAILED", "error": "timeout"},
])
def test_exceptional_capture_retains_metadata(changes):
    row = STATIC | changes
    expected = ROW | STAMP | changes
    if "error" in changes:
        del row["total_lines"], expected["total_lines"]
    assert project([row]) == {"A": [expected]}


def test_light_checkpoint_restores_identity_without_copying_ranges():
    first = {**STATIC, "delivered_ranges": [[1, 4]]}
    second = {**STATIC, "observation_id": "O3", "visible_ranges": [[5, 8]]}
    light = {**second, "source_in": "O1"}
    del light["device"], light["command"]
    assert project([first, light]) == project([first, second]) == {"A": [
        {**ROW, **STAMP, "delivered_ranges": [[1, 4]]},
        {**ROW, **STAMP, "observation_id": "O3", "visible_ranges": [[5, 8]]},
    ]}
