from pydantic import Field, JsonValue, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.network.reads import ReadScope
from anthill.reasoning.records import Text


_READ_PURPOSE = (
    "State what you intend to learn or clarify through this action and why it matters "
    "to the current investigation. Do not merely describe the operation being performed."
)


class DiagnosisReadProposal(StrictModel):
    """Model-facing query and purpose. The Host supplies ReadRequest identity."""

    device: Text
    operation: Text
    scope: ReadScope = ReadScope()
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: Text | None = None
    hypothesis_refs: tuple[Text, ...] = Field(default=(), max_length=4)
    evidence_refs: tuple[Text, ...] = Field(default=(), max_length=12)


class ListCommands(StrictModel):
    """Inspect the authorized static replay commands for one device without issuing a read."""

    device: Text


class CliReadProposal(StrictModel):
    """Model-facing general CLI read proposal. The Host supplies ReadRequest identity."""

    device: Text
    command: Text
    purpose: Text = Field(description=_READ_PURPOSE)
    refresh_reason: Text | None = None
    hypothesis_refs: tuple[Text, ...] = Field(default=(), max_length=4)


class SkillLoadProposal(StrictModel):
    """Model-facing Skill discovery or loading proposal (Stage K1-K3)."""

    skill_id: Text | None = None
    section: Text | None = None
    query: Text | None = None
    purpose: Text | None = None

    @model_validator(mode="after")
    def _require_target(self) -> "SkillLoadProposal":
        if self.skill_id is None and self.query is None:
            raise PydanticCustomError(
                "diagnosis_skill_target_required", "SkillLoadProposal requires skill_id or query",
            )
        return self
