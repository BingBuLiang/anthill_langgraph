"""Workbench schema compaction preserves the arguments exposed to a role."""

def test_model_context_compacts_capabilities_without_losing_data():
    from copy import deepcopy

    from anthill.workbench.projection import project_workbench

    schema = {
        "title": "Read", "description": "detail " * 100, "type": "object",
        "properties": {
            "table": {"type": "string", "enum": ["loc-rib"]},
            "title": {"type": "string"},
            "examples": {"type": "array", "default": [{"title": "literal"}]},
        },
        "required": ["table"], "additionalProperties": False,
    }
    original = {"available_capabilities": [{"operation": "READ", "parameters": schema}]}
    context = project_workbench(deepcopy(original))
    parameters = context["available_capabilities"][0]["parameters"]
    assert parameters["required"] == ["table"]
    assert parameters["properties"]["table"]["enum"] == ["loc-rib"]
    assert parameters["properties"]["title"] == {"type": "string"}
    assert parameters["properties"]["examples"]["default"] == [{"title": "literal"}]
    assert parameters["additionalProperties"] is False
    assert "description" not in parameters and "title" not in parameters
    assert original["available_capabilities"][0]["parameters"] == schema
