"""Native cognition inputs. Only stage_cognition binds IDs, versions and delivered material."""

from itertools import count
from re import fullmatch
from typing import Annotated, Literal, Self

from pydantic import Field, TypeAdapter, field_validator, model_validator
from pydantic.json_schema import WithJsonSchema
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.reasoning.records import Ref, RelationKind, Text

_BASIS = "Valid shared Evidence IDs (E1) or delivered Claim versions (C1@1) or topology IDs."
_DEVICES = "Allowed fault devices only. Describe interfaces in the mechanism."
_HYPOTHESIS_REF = (
    "Copy the exact current delivered ref (H1@1) returned by update_hypothesis. "
    "Never derive it from prose."
)
_TARGET = (
    "Claim, local:name or exact hypothesis version_ref (H1@1) from an open verification request."
)
_MAX_RELATIONS = 16
FaultTargets = Annotated[tuple[Ref, ...], Field(max_length=10)]


class RetractRelation(StrictModel):
    """Retract your own incorrect relation. Preserve valid counterevidence even if it
    blocks diagnosis. Returns inactive status. Both endpoints and evidence remain."""

    relation_ref: Ref = Field(pattern=r"^rel:[1-9][0-9]*$", description="Delivered relation ID.")
    reason: Text = Field(description="Explain the error in this relation.")


class Direction(StrictModel):
    target: Ref = Field(description=_TARGET)
    reason: Text = Field(description="Explain how this finding bears on the target.")


class ClaimProposal(StrictModel):
    statement: Text = Field(description="One finding grounded in cited material. For observations with unknown currentness, describe what was observed at collection time; do not assert it remains current.")
    sources: tuple[Ref, ...] = Field(
        default=(), max_length=12,
        description=_BASIS + " Use local:name for claims named in this batch.",
    )
    supports: tuple[Direction, ...] = Field(
        default=(), max_length=_MAX_RELATIONS,
        description="Targets supported by this claim and why.",
    )
    refutes: tuple[Direction, ...] = Field(
        default=(), max_length=_MAX_RELATIONS,
        description="Targets contradicted by this claim and why.",
    )
    revise: Ref | None = Field(default=None, pattern=r"^claim:", description="Your current delivered claim version to edit.")
    name: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}$",
        description="Optional name for local:name references within this batch. Omit on edits.",
    )

    @model_validator(mode="after")
    def one_identity(self) -> Self:
        if self.name is not None and self.revise is not None:
            raise PydanticCustomError(
                "diagnosis_name_revision_conflict",
                "Use name for a new claim or revise for an existing claim, not both.",
                {"field": "name"},
            )
        return self


_EditText = Annotated[Text | None, WithJsonSchema(TypeAdapter(Text).json_schema())]


class ClaimRelation(StrictModel):
    target: Ref = Field(description="Exact delivered Claim, local:name in this call, or assigned Hypothesis version.")
    relation: Literal["SUPPORTS", "REFUTES"] = Field(description="Whether this Claim supports or contradicts the target.")
    reason: Text = Field(description="Explain how this finding supports or contradicts the target.")


class ClaimUpdate(StrictModel):
    name: Annotated[str | None, WithJsonSchema({
        "type": "string", "pattern": r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}$",
    })] = Field(
        default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}$",
        description="Optional unique name for a new finding. Use local:name only in this call. Omit on edits.",
    )
    ref: Annotated[Ref | None, WithJsonSchema({"type": "string", "pattern": r"^C[1-9][0-9]*@[1-9][0-9]*$"})] = Field(
        default=None, pattern=r"^claim:[^@]+@[1-9][0-9]*$",
        description="Omit to create. To revise, copy the exact current Claim version returned by update_claim (e.g. C1@1).",
    )
    statement: _EditText = Field(
        default=None, description="Required to create. State one finding justified by the sources. Omit if unchanged.",
    )
    sources: tuple[Ref, ...] = Field(
        default=(), max_length=12,
        description="Cite relevant Evidence (E1), delivered Claims (C1@1), topology IDs or local:name. Required for new or changed findings.",
    )
    relations: tuple[ClaimRelation, ...] = Field(
        default=(), max_length=16, description="Claims or assigned hypotheses this finding supports or refutes.",
    )

    @field_validator("name", "ref", "statement", mode="before")
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("Omit fields instead of supplying null.")
        return value

    @model_validator(mode="after")
    def check_create(self) -> Self:
        if self.name and self.ref:
            raise ValueError("Use name only for new Claims. Omit it when editing ref.")
        if self.name and fullmatch(r"[CEHO][0-9]+", self.name):
            raise ValueError("Choose a name distinct from formal IDs.")
        if self.ref is None and (self.statement is None or not self.sources):
            raise ValueError("A new claim requires a statement and factual sources.")
        if self.ref is not None and not (self.statement or self.sources or self.relations):
            raise ValueError("Supply a statement, sources or relations.")
        return self


class DirectEvidenceRelation(StrictModel):
    source: Ref = Field(pattern=r"^E[1-9][0-9]*$", description="Evidence ID with fully delivered text.")
    target: Ref = Field(description="Exact delivered Claim or assigned Hypothesis version.")
    relation: Literal["SUPPORTS", "REFUTES"] = Field(description="Whether the Evidence supports or contradicts the target.")
    reason: Text = Field(description="Explain how the observed facts support or contradict the target.")


class UpdateClaim(StrictModel):
    """Record independent findings and links. Retry only failed or blocked items."""

    claims: tuple[ClaimUpdate, ...] = Field(
        default=(), max_length=8, description="Up to eight new or revised findings. Forward local:name references are allowed.",
    )
    relations: tuple[DirectEvidenceRelation, ...] = Field(
        default=(), max_length=16, description="Links from Evidence itself, not from the Claim. Limit: 16 links across both levels.",
    )

    @model_validator(mode="after")
    def check_batch(self) -> Self:
        if not self.claims and not self.relations:
            raise ValueError("Supply at least one claim or direct Evidence relation.")
        if len(self.relations) + sum(len(row.relations) for row in self.claims) > 16:
            raise ValueError("Supply at most 16 relations in total.")
        return self


class RelationProposal(StrictModel):
    source: Ref = Field(
        description=_BASIS + " Topology only for GROUNDS. Use local:x for a claim named x in this batch."
    )
    target: Ref = Field(description=_TARGET)
    relation: RelationKind = Field(description="How the source bears on the target.")
    reason: Text | None = Field(default=None, description="Required for SUPPORTS and REFUTES.")

    @model_validator(mode="after")
    def require_reason(self) -> Self:
        if self.relation != "GROUNDS" and not self.reason:
            raise PydanticCustomError(
                "diagnosis_relation_reason_required",
                "Explain why this source supports or refutes the target.",
                {"field": "reason"},
            )
        return self


class RecordClaims(StrictModel):
    """Record grounded findings before the complete fault mechanism is known.
    Relevant discoveries outside the hypothesis need no link to it. Revise only your own
    claims. This does not replace a report. Links are optional. SUPPORTS backs the target.
    REFUTES contradicts it. Ruling out a competitor does not refute the target.
    When linking Evidence to a Claim or using it to support or refute a hypothesis,
    you must have received the complete excerpt. Original observation text counts.
    Success returns claim versions and link count. A rejected batch saves nothing."""

    claims: tuple[ClaimProposal, ...] = Field(
        default=(), max_length=8,
        description="New or revised findings. Supply claims or relations.",
    )
    relations: tuple[RelationProposal, ...] = Field(
        default=(), max_length=_MAX_RELATIONS,
        description="Explicit links. At most 16 links including inline supports and refutes.",
    )

    @model_validator(mode="after")
    def check_batch(self) -> Self:
        if not (self.claims or self.relations):
            raise PydanticCustomError(
                "diagnosis_empty_cognition", "Supply a claim or a relation.", {"field": "claims"}
            )
        total = len(self.relations) + sum(len(c.supports) + len(c.refutes) for c in self.claims)
        if total > _MAX_RELATIONS:
            raise PydanticCustomError(
                "diagnosis_too_many_relations",
                "Supply at most 16 relations including inline supports and refutes.",
                {"field": "relations"},
            )
        return self


class HypothesisProposal(StrictModel):
    mechanism: Text = Field(
        description="How the fault could cause the symptoms. The exact faulty configuration may still be unknown."
    )
    rationale: Text | None = Field(
        None, description="Why this mechanism is plausible and what remains uncertain.",
    )
    fault_targets: FaultTargets = Field(default=(), description=_DEVICES)
    sources: tuple[Ref, ...] = Field(
        default=(), max_length=8,
        description=_BASIS + " Cite authorized sources if available. Omit if none yet.",
    )


_EditTargets = Annotated[
    FaultTargets | None, WithJsonSchema(TypeAdapter(FaultTargets).json_schema())
]


class HypothesisUpdate(StrictModel):
    """One new hypothesis or edits to a current hypothesis version."""

    ref: Annotated[Ref | None, WithJsonSchema({"type": "string", "pattern": r"^H[1-9][0-9]*@[1-9][0-9]*$"})] = Field(
        default=None, pattern=r"^hyp:[^@]+@[1-9][0-9]*$",
        description="Omit to create. To revise, " + _HYPOTHESIS_REF,
    )
    mechanism: _EditText = Field(
        default=None, description="Required to create. Explain how the suspected fault could cause the symptoms.",
    )
    rationale: _EditText = Field(
        default=None, description="Explain why this mechanism is plausible and what remains uncertain.",
    )
    fault_targets: _EditTargets = Field(
        default=None, description="Suspected fault locations. " + _DEVICES,
    )
    sources: tuple[Ref, ...] = Field(
        default=(), max_length=8, description=_BASIS + " Omit if no sources are available yet.",
    )

    @field_validator("ref", "mechanism", "rationale", "fault_targets", mode="before")
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("Omit fields instead of supplying null.")
        return value

    @model_validator(mode="after")
    def validate_update(self) -> Self:
        if self.ref is None and self.mechanism is None:
            raise ValueError("A new hypothesis requires a mechanism.")
        if self.ref is not None and self.model_fields_set == {"ref"}:
            raise ValueError("Supply at least one hypothesis edit.")
        return self


class UpdateHypothesis(StrictModel):
    """Create or revise exactly one fault hypothesis per call."""

    hypotheses: tuple[HypothesisUpdate, ...] = Field(
        min_length=1, max_length=1,
        description="Create with mechanism and no ref, or revise with ref and at least one edit. "
                    "Omit unused fields instead of passing null.",
    )


class RecordHypotheses(StrictModel):
    """Record plausible, testable fault mechanisms for investigation. A hypothesis is a
    working explanation, not a final diagnosis. Symptoms, domain knowledge or existing
    findings can motivate it before direct supporting evidence is available.
    Use returned references for investigation, revision and independent verification.
    A rejected batch saves nothing."""

    hypotheses: tuple[HypothesisProposal, ...] = Field(
        min_length=1, max_length=8,
        description="Distinct candidate mechanisms to record together.",
    )


class ReviseHypothesis(StrictModel):
    """Revise when new findings change the mechanism, scope or grounds. Only changes
    to the mechanism or device set create a new version. Supply at least one edit.
    Omit unchanged fields instead of using null. Use the returned version and
    applicable reports. Reports apply only to their exact version."""

    ref: Ref = Field(pattern=r"^hyp:", description=_HYPOTHESIS_REF)
    mechanism: _EditText = Field(
        None, description="Revised explanation of how the fault causes the symptoms. Omit to preserve.",
    )
    rationale: _EditText = Field(
        None, description="Plausibility and uncertainties. Omission preserves this only within the same version.",
    )
    fault_targets: _EditTargets = Field(
        default=None, description=_DEVICES + " Omit to preserve, [] to clear."
    )
    sources: tuple[Ref, ...] = Field(
        default=(), max_length=8,
        description=_BASIS + " Add grounds to the resulting version. Omission or [] adds nothing. "
        "Existing links stay with their original versions.",
    )

    @field_validator("mechanism", "rationale", "fault_targets")
    @classmethod
    def not_null(cls, value):
        if value is None:
            raise PydanticCustomError(
                "diagnosis_null_revision", "Omit unchanged fields instead of supplying null."
            )
        return value

    @model_validator(mode="after")
    def require_edit(self) -> Self:
        if self.model_fields_set == {"ref"}:
            raise PydanticCustomError(
                "diagnosis_empty_revision", "Supply at least one hypothesis edit."
            )
        return self


Proposal = RecordClaims | RecordHypotheses | ReviseHypothesis


def _inline(proposal: RecordClaims):
    """Explicit relations stay first. Their indices and all nested indices are stable."""
    for i, claim in enumerate(proposal.claims):
        for direction in ("supports", "refutes"):
            for j, link in enumerate(getattr(claim, direction)):
                yield i, direction, j, link


def inline_sources(proposal: Proposal) -> dict[int, int]:
    """Associate each generated relation with its source edit, never a user-selected index."""
    if not isinstance(proposal, RecordClaims):
        return {}
    return {k: row[0] for k, row in enumerate(_inline(proposal), start=len(proposal.relations))}


def _aliases(proposal: RecordClaims):
    # A typo or guessed local: reference must never resolve to a synthesized alias.
    taken = {f"local:{c.name}" for c in proposal.claims if c.name}
    taken.update(ref for c in proposal.claims for ref in c.sources)
    taken.update(ref for r in proposal.relations for ref in (r.source, r.target))
    taken.update(link.target for _, _, _, link in _inline(proposal))
    for number in count():
        alias = f"local:_claim{number}"
        if alias not in taken:
            yield alias


def _edit(item: ClaimProposal | HypothesisProposal | ReviseHypothesis) -> dict:
    row = item.model_dump(
        mode="json", exclude_unset=True, exclude_none=True,
        exclude={"name", "revise", "supports", "refutes"},
    )
    if "sources" in row:
        row["basis_refs"] = row.pop("sources")
    return row


def compile_cognition(proposal: Proposal) -> dict:
    """Translate a validated call without touching the graph or inferring any relations."""
    if not isinstance(proposal, RecordClaims):
        rows = proposal.hypotheses if isinstance(proposal, RecordHypotheses) else (proposal,)
        return {"hypotheses": [_edit(row) for row in rows]}

    claims, relations = [], []
    aliases = _aliases(proposal)
    for item in proposal.claims:
        row = _edit(item)
        if item.revise:
            row["ref"] = item.revise
        elif item.name:
            row["ref"] = f"local:{item.name}"
        elif item.supports or item.refutes:
            row["ref"] = next(aliases)
        claims.append(row)

    for relation in proposal.relations:
        edge = relation.model_dump(exclude_none=True)
        edge["source_ref"] = edge.pop("source")
        edge["target_ref"] = edge.pop("target")
        relations.append(edge)
    for i, direction, _, link in _inline(proposal):
        relations.append({
            "source_ref": claims[i]["ref"], "target_ref": link.target,
            "relation": direction.upper(), "reason": link.reason,
        })
    data = {}
    if "claims" in proposal.model_fields_set:
        data["claims"] = claims
    if relations or "relations" in proposal.model_fields_set:
        data["relations"] = relations
    return data


def proposal_field(proposal: Proposal, field: str, ref: str | None = None) -> str:
    """Translate a stage_cognition issue back to the selector the agent actually supplied."""
    field = field.replace(".basis_refs", ".sources")
    if isinstance(proposal, RecordClaims):
        if match := fullmatch(r"claims\[(\d+)\]\.ref", field):
            claim = proposal.claims[int(match[1])]
            return field.removesuffix("ref") + ("revise" if claim.revise else "name")
        if match := fullmatch(r"relations\[(\d+)\]\.(\w+)", field):
            offset = int(match[1]) - len(proposal.relations)
            if offset < 0:
                return field.removesuffix("_ref")
            i, direction, j, _ = list(_inline(proposal))[offset]
            if match[2] == "source_ref":
                return f"claims[{i}].revise" if proposal.claims[i].revise else f"claims[{i}]"
            return f"claims[{i}].{direction}[{j}].{match[2].removesuffix('_ref')}"
        return field

    if match := fullmatch(r"hypotheses\[(\d+)\]\.fault_targets\[\d+\]", field):
        row = (proposal if isinstance(proposal, ReviseHypothesis)
               else proposal.hypotheses[int(match[1])])
        # The stage checks sorted, distinct device IDs. Report the original list position.
        if ref and row.fault_targets and ref in row.fault_targets:
            field = f"hypotheses[{match[1]}].fault_targets[{row.fault_targets.index(ref)}]"
    if isinstance(proposal, ReviseHypothesis):
        return field.removeprefix("hypotheses[0].")
    return field.replace("].ref", "].mechanism")
