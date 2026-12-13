"""Workbench schema compaction must preserve user-visible field constraints."""

from anthill.workbench.projection import compact_schema


def test_schema_compaction_preserves_named_members_and_constraints():
    source = {
        "title": "Root", "examples": [{"title": "example"}],
        "properties": {
            "title": {"title": "Title", "type": "string", "minLength": 1},
            "examples": {"type": "string", "enum": ["example"], "description": "Required meaning"},
            "config": {"default": {"title": "actual value"}, "type": "object"},
        },
        "required": ["title"], "additionalProperties": False,
    }
    compact = compact_schema(source)
    assert compact == {
        "properties": {
            "title": {"type": "string", "minLength": 1},
            "examples": {"type": "string", "enum": ["example"], "description": "Required meaning"},
            "config": {"default": {"title": "actual value"}, "type": "object"},
        },
        "required": ["title"], "additionalProperties": False,
    }
