from typing import Annotated, Literal

from pydantic import Field, JsonValue, RootModel

from anthill.communication.messages import ScopingHandoffPayload, ScopingReportPayload
from anthill.contracts.base import ProposalText, StrictModel
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.network.reads import ReadScope
from anthill.topology.requests import QueryTopologyAction
from anthill.topology.updates import DirectedRemovals


class InitialScopingHandoff(ScopingHandoffPayload):
    kind: Literal["HANDOFF"]


class DirectedScopingReturn(ScopingReportPayload):
    kind: Literal["REPORT"]


class ScopingRemoval(DirectedRemovals):
    kind: Literal["REMOVE_TOPOLOGY"]


class ScopingReadNetwork(StrictModel):
    kind: Literal["READ_NETWORK"]
    device: ProposalText
    operation: ProposalText
    scope: ReadScope = ReadScope()
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)
    purpose: ProposalText
    refresh_reason: ProposalText | None = None


class ScopingReadCli(StrictModel):
    kind: Literal["READ_CLI"]
    device: ProposalText
    command: ProposalText
    purpose: ProposalText
    refresh_reason: ProposalText | None = None


class ScopingLoadSkill(StrictModel):
    kind: Literal["LOAD_SKILL"]
    skill_id: ProposalText | None = None
    section: ProposalText | None = None
    query: ProposalText | None = None


class ScopingEvidenceRequest(RootModel[Annotated[
    SearchEvidenceAction | ReadEvidenceAction | QueryTopologyAction,
    Field(discriminator="operation"),
]]):
    @property
    def operation(self) -> str:
        return self.root.operation


class ScopingInspectEvidence(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    request: ScopingEvidenceRequest
