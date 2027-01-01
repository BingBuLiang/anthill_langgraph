"""Read-only IPv4 branch exploration."""

from ipaddress import IPv4Address

from pydantic import Field, StrictInt, field_validator

from anthill.contracts.base import ProposalText, StrictModel
from anthill.tools.feedback import ToolFeedback


class TraceInput(StrictModel):
    vrf: ProposalText = "default"
    source: str
    destination: str
    purpose: ProposalText = Field(max_length=1600)
    limit: StrictInt = Field(default=8, ge=1, le=32)

    @field_validator("source", "destination")
    @classmethod
    def ipv4(cls, value):
        return str(IPv4Address(value))


class TraceFeedback(ToolFeedback):
    derived: dict | None = None
