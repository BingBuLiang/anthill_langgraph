"""Uniform ToolFeedback contract shared by Host admission and every tool."""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict

from anthill.contracts.base import StrictModel


class FeedbackError(StrictModel):
    """One concrete failed input or submitted item with actionable correction."""

    path: str | None = None
    message: str


class ToolFeedback(BaseModel):
    """Agent-facing execution result; tools extend it with their own business fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str
    message: str | None = None
    errors: list[FeedbackError] | None = None

    def wire(self) -> dict:
        """Serialize for the model wire, omitting fields with no content."""
        return self.model_dump(mode="json", exclude_none=True)


def action_feedback(action: Mapping) -> dict | None:
    """Return the raw ToolFeedback held by a feedback-contract action record."""
    feedback = action.get("feedback")
    return feedback if isinstance(feedback, dict) else None


def action_result(action: Mapping):
    """Return the business result of either a legacy action or a feedback action."""
    feedback = action_feedback(action)
    return feedback if feedback is not None else action.get("result")
