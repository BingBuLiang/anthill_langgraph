from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.observations import VersionAnchor
from anthill.evidence.pool import EvidenceSpan
from anthill.reasoning.records import BoundRef, Text

HypothesisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^hyp:"})]
FaultKind = Literal["MISSING", "INCORRECT", "EXTRANEOUS", "OPERATIONAL"]
DiagnosisRef = Annotated[
    Text, Field(pattern=r"^(?:E[1-9][0-9]*$|claim:.+@[1-9][0-9]*$)")
]


class DiagnosisDecision(StrEnum):
    """诊断提议，须经 Host 校验才能提交。"""

    CONCLUDE = "CONCLUDE"
    """提议结案（需经过 Host Gate 审核确认，不能等同于 CaseStatus.COMPLETED）。"""

    ABSTAIN = "ABSTAIN"

    PARTIAL = "PARTIAL"


class FaultLocation(StrictModel):
    """Agent-selected location grounded in lawful sources, not a CLI descriptor."""

    device: Text | None = Field(default=None, description="Omit only if the cited sources identify one device.")
    object: Text = Field(description="Name the affected object, config property or operational state in your words.")
    fault_kind: FaultKind
    references: tuple[DiagnosisRef, ...] = Field(
        min_length=1, max_length=64,
        description="Cite delivered evidence, exact stdout spans, or exact-version grounded Claims.",
    )


class TaskOutputSelection(StrictModel):
    """Agent-chosen task scoring fields for one Result location."""

    location_index: int = Field(
        default=0, ge=0, strict=True, description="Zero-based. Required for multiple locations."
    )
    destination: Text | None = None
    fault_port: Text | None = None
    fault_reason: Text | None = None


class SourceBinding(StrictModel):
    """Authenticated source identity used by the Result's location, basis, or reports."""

    operation: str
    version: VersionAnchor
    span: EvidenceSpan
    citation_receipt_ids: tuple[str, ...] = ()
    citation_actors: tuple[str, ...] = ()
    claims: tuple[BoundRef, ...] = ()


class ResultBasisBinding(StrictModel):
    """Index an adopted reference into the Result's unique source bindings."""

    reference: str
    claims: tuple[BoundRef, ...] = ()
    source_refs: tuple[str, ...]


class SymptomContribution(StrictModel):
    symptom: Text = Field(description="Exact symptom_id from the Task.")
    explanation: Text


ResultID = Annotated[str, Field(pattern=r"^R[1-9][0-9]*$")]


class RCAResult(StrictModel):
    """One saved judgment. Mechanisms and reports use exact target@version keys."""

    result_id: ResultID
    decision: DiagnosisDecision
    summary: Text
    mechanisms: dict[str, str] = Field(default_factory=dict)
    reports: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    locations: tuple[FaultLocation, ...] = ()
    output_selections: tuple[TaskOutputSelection, ...] = ()
    contributions: tuple[SymptomContribution, ...] = ()
    topology_dependencies: tuple[BoundRef, ...] = ()
    relation_refs: tuple[str, ...] = ()
    basis_bindings: tuple[ResultBasisBinding, ...] = ()
    limitations: tuple[Text, ...] = ()
    unresolved: tuple[Text, ...] = ()
    follow_up: Text | None = None


class DiagnosisResult(StrictModel):
    """An ordered selection with one immutable archive binding per cited span."""

    case_id: str
    case_revision: int = Field(ge=1)
    results: tuple[RCAResult, ...] = Field(min_length=1)
    source_bindings: dict[str, SourceBinding] = Field(default_factory=dict)
    config_epoch: str | None = None

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.source_bindings))

    @property
    def decision(self) -> DiagnosisDecision:
        if any(row.decision == DiagnosisDecision.PARTIAL for row in self.results):
            return DiagnosisDecision.PARTIAL
        return self.results[0].decision

    @property
    def diagnostic_decision(self) -> Literal["complete", "partial", "abstain"]:
        return {DiagnosisDecision.CONCLUDE: "complete", DiagnosisDecision.PARTIAL: "partial",
                DiagnosisDecision.ABSTAIN: "abstain"}[self.decision]


@dataclass(frozen=True)
class Citation:
    reference: str
    sources: tuple[SourceBinding, ...]
    claims: tuple[BoundRef, ...] = ()


def merge_source(previous, source):
    if previous is None:
        return source
    return source.model_copy(update={
        field: tuple(dict.fromkeys((*getattr(previous, field), *getattr(source, field))))
        for field in ("citation_receipt_ids", "citation_actors", "claims")
    })


def freeze_result_sources(bindings: list[Citation]):
    """Freeze each exact source once and index Claim/basis citations into it."""
    sources: dict[str, SourceBinding] = {}
    indexes: dict[str, ResultBasisBinding] = {}
    for binding in bindings:
        keys = []
        for source in binding.sources:
            key = source.span.span_id
            keys.append(key)
            sources[key] = merge_source(sources.get(key), source)
        prior = indexes.get(binding.reference)
        indexes[binding.reference] = ResultBasisBinding(
            reference=binding.reference,
            claims=tuple(dict.fromkeys((*(prior.claims if prior else ()), *binding.claims))),
            source_refs=tuple(dict.fromkeys((*(prior.source_refs if prior else ()), *keys))),
        )
    for reference, index in indexes.items():
        if reference.startswith("E"):
            claims = tuple(dict.fromkeys(
                pin for key in index.source_refs for pin in sources[key].claims
            ))
            if claims:
                indexes[reference] = index.model_copy(update={"claims": claims})
    return sources, tuple(indexes.values())


def check_selection(results, task):
    def conflict(message):
        raise ReferenceIssue("FINISH", "INCOMPATIBLE_RESULTS", "references", "", guidance=message)

    abstentions = [row.result_id for row in results if row.decision == DiagnosisDecision.ABSTAIN]
    if len(results) > 1 and abstentions:
        conflict(f"ABSTAIN Results {', '.join(abstentions)} cannot be combined. "
                 "Select one alone or omit all ABSTAIN Results.")
    chosen = {}
    for row in results:
        if row.decision == DiagnosisDecision.CONCLUDE:
            for pin in row.mechanisms:
                chosen.setdefault(canonical_ref(pin), []).append(f"{row.result_id} ({pin})")
    duplicates = [", ".join(group) for group in chosen.values() if len(group) > 1]
    if duplicates:
        conflict("Select only one Result per RCA. Overlapping Results: " + " / ".join(duplicates))
    if all(row.decision == DiagnosisDecision.CONCLUDE for row in results):
        covered = {item.symptom for row in results for item in row.contributions}
        missing = {s.symptom_id for s in task.goal.symptoms} - covered
        if missing:
            raise ReferenceIssue(
                "RCA", "UNEXPLAINED_SYMPTOMS", "references", "",
                guidance="Investigate remaining symptoms, select another Result or save an explicit partial diagnosis.",
                details={"unexplained_symptoms": sorted(missing)},
            )
