"""Agent proposals and operator inputs for the advisory repair loop."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints

from anthill.contracts.base import StrictModel
from anthill.contracts.network import ReadScope

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]


class RepairTask(StrictModel):
    case_id: Text
    goal: Text
    change_devices: frozenset[Text] = Field(min_length=1)
    known_requirements: tuple[Text, ...] = Field(default=(), max_length=16)


class EvidenceQuery(StrictModel):
    evidence_ref: Text
    byte_offset: int | None = Field(default=None, ge=0)


class DeviceReadRequest(StrictModel):
    device: Text
    command: Text


class ReadDevice(StrictModel):
    kind: Literal["READ_CLI"]
    request: DeviceReadRequest


class StructuredDeviceRead(StrictModel):
    device: Text
    operation: Text
    scope: ReadScope = ReadScope()
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)


class ReadNetworkDevice(StrictModel):
    kind: Literal["READ_NETWORK"]
    request: StructuredDeviceRead


class ConfigChange(StrictModel):
    device: Text
    context: Text
    commands: tuple[Text, ...] = Field(min_length=1, max_length=24)
    description: Text


class Candidate(StrictModel):
    kind: Literal["CANDIDATE"] = "CANDIDATE"
    summary: Text
    changes: tuple[ConfigChange, ...] = Field(min_length=1, max_length=8)
    expected_effects: tuple[Text, ...] = Field(min_length=1, max_length=10)
    rationale: Text
    evidence_refs: tuple[Text, ...] = Field(default=(), max_length=16)
    assumptions: tuple[Text, ...] = Field(default=(), max_length=10)


class InspectEvidence(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"]
    query: EvidenceQuery


class NoCandidate(StrictModel):
    kind: Literal["UNRESOLVED"]
    reason: Text


class SynthesisProposal(StrictModel):
    action: Annotated[
        Candidate | InspectEvidence | ReadDevice | ReadNetworkDevice | NoCandidate,
        Field(discriminator="kind"),
    ]


class Assessment(StrEnum):
    ACCEPTABLE = "ACCEPTABLE"
    NEEDS_REVISION = "NEEDS_REVISION"
    NEEDS_INVESTIGATION = "NEEDS_INVESTIGATION"
    UNRESOLVED = "UNRESOLVED"
    REDIAGNOSE = "REDIAGNOSE"


class AnalysisStatement(StrictModel):
    description: Text
    evidence_refs: tuple[Text, ...] = Field(default=(), max_length=12)


class AnalysisIssue(AnalysisStatement):
    severity: Literal["MATERIAL", "RISK"]


class Analysis(StrictModel):
    assessment: Assessment
    summary: Text
    effects: tuple[AnalysisStatement, ...] = Field(default=(), max_length=12)
    issues: tuple[AnalysisIssue, ...] = Field(default=(), max_length=12)
    additional_requirements: tuple[AnalysisStatement, ...] = Field(default=(), max_length=12)
    unresolved_questions: tuple[Text, ...] = Field(default=(), max_length=12)
    evidence_query: EvidenceQuery | None = None
    read_request: DeviceReadRequest | StructuredDeviceRead | None = None
