"""Register tools and their input-derived wire schemas in one place."""

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, TypeAdapter

from anthill.host.validation import compact_schema

FEEDBACK_CONTRACT = "feedback"
EXTERNAL_CONTRACT = "external"

# Static capability declarations captured from tool registrations. The
# authoritative declaration stays with each tool; this index only answers
# "is this registered tool allowed to be folded" for Context Management.
_DECLARED_FOLDABLE: set[str] = set()


def declare_metadata(name: str, metadata: Mapping[str, Any]) -> None:
    if metadata.get("foldable"):
        _DECLARED_FOLDABLE.add(name)


def registered_foldable() -> frozenset[str]:
    return frozenset(_DECLARED_FOLDABLE)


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
    foldable: bool = False,
) -> tuple:
    """Build one registration from the same model used to parse calls."""
    parser = TypeAdapter(model)

    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))

    entry = (tool_wire(name, model), bind)
    if external:
        entry += (EXTERNAL_CONTRACT,)
    if foldable:
        metadata = {"foldable": True}
        entry += (metadata,)
        declare_metadata(name, metadata)
    return name, entry


def register_feedback_tool(tool, context_factory: Callable, *, external: bool = False) -> tuple:
    """Register a feedback tool; external tools prepare (perform, commit) callbacks."""
    schema = tool_wire(tool.name, tool.input_model, tool.description)

    def bind(tx, case_id, actor, arguments):
        feedback = tool.execute(arguments, context_factory(tx, case_id, actor))
        if external:
            return feedback
        if isinstance(feedback, tuple) and len(feedback) == 2:
            public, facts = feedback
            return (public.wire() if hasattr(public, "wire") else public), facts
        return feedback.wire() if hasattr(feedback, "wire") else feedback

    metadata = _feedback_metadata(tool)
    if external:
        metadata["external"] = True
    declare_metadata(tool.name, metadata)
    return tool.name, (schema, bind, FEEDBACK_CONTRACT, metadata)


def _feedback_metadata(tool) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    fields = tuple(getattr(tool, "resident_fields", ()))
    if fields:
        metadata["resident_fields"] = fields
    if getattr(tool, "foldable", False):
        metadata["foldable"] = True
    return metadata


def is_feedback_entry(entry) -> bool:
    return len(entry) > 2 and entry[2] == FEEDBACK_CONTRACT


def is_external_entry(entry) -> bool:
    return (len(entry) > 2 and entry[2] == EXTERNAL_CONTRACT) or bool(
        tool_metadata(entry).get("external")
    )


def tool_metadata(entry) -> dict[str, Any]:
    if len(entry) > 2 and isinstance(entry[-1], dict):
        return entry[-1]
    return {}


def feedback_metadata(entry) -> dict[str, Any]:
    if not is_feedback_entry(entry):
        return {}
    return tool_metadata(entry)
