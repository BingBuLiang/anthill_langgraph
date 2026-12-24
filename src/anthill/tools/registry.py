"""Register tools and their input-derived wire schemas in one place."""

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, TypeAdapter

from anthill.host.validation import compact_schema

FEEDBACK_CONTRACT = "feedback"
EXTERNAL_CONTRACT = "external"


class ToolRegistry(dict):
    """One name-to-registration table shared by menu discovery and execution."""

    def __init__(self, entries=()):
        super().__init__()
        pairs = entries.items() if isinstance(entries, Mapping) else entries
        for name, entry in pairs:
            self.register(name, entry)

    def register(self, name: str, entry: tuple) -> None:
        if name in self:
            raise ValueError(f"DUPLICATE_TOOL_REGISTRATION: {name}")
        super().__setitem__(name, entry)

    def copy(self) -> "ToolRegistry":
        return ToolRegistry(self.items())


def tool_wire(name: str, model: type[BaseModel], description: str | None = None) -> dict:
    parser = TypeAdapter(model)
    schema = parser.json_schema()
    schema_description = schema.pop("description", "")
    wire_description = description or schema_description
    return {"type": "function", "function": {
        "name": name,
        "description": wire_description,
        "parameters": compact_schema(schema),
    }}


def register_tool(
    name: str, model: type[BaseModel], callback: Callable, *, external: bool = False,
) -> tuple:
    """Build one registration from the same model used to parse calls."""
    parser = TypeAdapter(model)

    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))

    entry = (tool_wire(name, model), bind)
    if external:
        entry += (EXTERNAL_CONTRACT,)
    return name, entry


def register_feedback_tool(tool, context_factory: Callable) -> tuple:
    """Register a Tool object whose execute returns ToolFeedback directly."""
    schema = tool_wire(tool.name, tool.input_model, tool.description)

    def bind(tx, case_id, actor, arguments):
        feedback = tool.execute(arguments, context_factory(tx, case_id, actor))
        return feedback.wire() if hasattr(feedback, "wire") else feedback

    return tool.name, (schema, bind, FEEDBACK_CONTRACT, _feedback_metadata(tool))


def _feedback_metadata(tool) -> dict[str, Any]:
    fields = tuple(getattr(tool, "resident_fields", ()))
    return {"resident_fields": fields} if fields else {}


def is_feedback_entry(entry) -> bool:
    return len(entry) > 2 and entry[2] == FEEDBACK_CONTRACT


def feedback_metadata(entry) -> dict[str, Any]:
    if not is_feedback_entry(entry) or len(entry) < 4 or not isinstance(entry[3], dict):
        return {}
    return entry[3]
