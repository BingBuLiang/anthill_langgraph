from dataclasses import replace

import pytest

from anthill.context.material_ranges import Ranges, Source, Span, segments


def test_partitions_holes_and_original_references():
    source = Source("case", "O1", "v1", "stdout")
    refs = {name: Span(source, a, b) for name, a, b in (
        ("E1", 10, 30), ("E2", 20, 40), ("E3", 50, 60),
    )}
    shown = Ranges(refs.values())
    assert shown.spans == (Span(source, 10, 40), refs["E3"])
    required = Ranges([Span(source, 10, 60)])
    hole = Ranges([Span(source, 40, 50)])
    for change in (dict(case_id="other"), dict(observation_id="O2"),
                   dict(blob_digest="v2"), dict(stream="stderr")):
        other = Ranges([Span(replace(source, **change), 40, 50)])
        assert required - (shown | other) == hole
        assert not (shown | other).covers(required)
    assert (shown | hole).covers(required)
    assert (required & shown) == shown
    assert list(segments((s, pin) for pin, s in refs.items())) == [
        (Span(source, 10, 20), {"E1"}), (Span(source, 20, 30), {"E1", "E2"}),
        (Span(source, 30, 40), {"E2"}), (refs["E3"], {"E3"}),
    ]


def test_character_boundary_blocks_without_extending():
    source = Source("case", "O1", "v1", "stdout")
    raw = "甲\r\n乙".encode()
    assert Span(source, 0, 5).verified_text(raw[:5]) == "甲\r\n"
    with pytest.raises(UnicodeDecodeError):
        Span(source, 1, 5).verified_text(raw[1:5])
    with pytest.raises(ValueError):
        Span(source, 0, 5).verified_text(raw[:4])
    with pytest.raises(ValueError):
        Span(source, 2, 2)
