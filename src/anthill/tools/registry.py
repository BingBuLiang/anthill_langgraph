"""Register tools and their input-derived wire schemas in one place."""

from collections.abc import Callable

from pydantic import BaseModel, TypeAdapter

from anthill.host.validation import compact_schema

FEEDBACK_CONTRACT = "feedback"
EXTERNAL_CONTRACT = "external"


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


def register_feedback_tool(tool, context_factory: Callable) -> tuple:
    """Register a Tool object whose execute returns ToolFeedback directly."""
    schema = tool_wire(tool.name, tool.input_model, tool.description)

    def bind(tx, case_id, actor, arguments):
        feedback = tool.execute(arguments, context_factory(tx, case_id, actor))
        return feedback.wire() if hasattr(feedback, "wire") else feedback

    return tool.name, (schema, bind, FEEDBACK_CONTRACT)


def is_feedback_entry(entry) -> bool:
    return len(entry) > 2 and entry[2] == FEEDBACK_CONTRACT
