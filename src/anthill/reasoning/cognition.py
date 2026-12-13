"""Bind and validate cognition changes against the delivered material and versions."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from hashlib import sha256
from re import fullmatch
from uuid import NAMESPACE_URL, uuid5

from anthill.case.records import TaskContract
from anthill.agents.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    ClaimEvaluation,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
)
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.references import ReferenceIssue
from anthill.reasoning.epistemic_state import EpistemicState, HypothesisSnapshot
from anthill.reasoning.fault_targets import ensure_hypothesis_fault_targets
from anthill.reasoning.versions import canonical_ref
from anthill.topology.versions import topology_ref

type CognitionUpdate = ProposeHypotheses | ReviseHypothesis | SubmitClaims
type Material = Callable[[str, str], str]
type HypothesisReport = Callable[[str, BoundRef, bool], str]

DIRECTIONAL = frozenset({"SUPPORTED", "REFUTED", "PROVISIONAL"})


def _allocate_ref(case_id: str, tool_call: tuple[str, str], kind: str, alias: str) -> str:
    identity = uuid5(NAMESPACE_URL, repr((case_id, *tool_call, kind, alias)))
    return f"{kind}:{identity.hex}"


def material_binding(material: Material, ref: str) -> str | None:
    try:
        return material(ref, "source_ref")
    except DomainError:
        return None


def _versions(state: EpistemicState, ref: str, material: Material) -> int | str | None:
    if claim := state.claims.get(ref):
        return claim.version
    if hyp := state.hypothesis(ref):
        return hyp.mechanism_version
    return material_binding(material, ref)


def current_basis(state: EpistemicState, pin: BoundRef, material: Material) -> bool:
    return _versions(state, pin.ref, material) == pin.version


def grounded_claims(
    state: EpistemicState,
    relations: Collection[Relation],
    material: Material,
) -> set[str]:
    """Least fixed point from real Evidence. An ungrounded cycle adds no roots."""
    links = [(row.source.ref, row.target.ref) for row in relations]
    links += [
        (basis.ref, row.subject.ref)
        for row in state.claim_evaluations.values()
        if row.status is not None
        and current_basis(state, row.subject, material)
        and all(current_basis(state, basis, material) for basis in row.basis)
        for basis in row.basis
    ]
    roots = {
        source for source, _ in links if source not in state.claims and not topology_ref(source)
    }
    while advance := {target for source, target in links if source in roots} - roots:
        roots.update(advance)
    return roots


def valid_relations(state: EpistemicState, material: Material) -> tuple[Relation, ...]:
    return tuple(
        row
        for row in state.relations.values()
        if current_basis(state, row.source, material) and current_basis(state, row.target, material)
    )


def current_hypothesis_assessment(
    state: EpistemicState, hyp: HypothesisSnapshot, material: Material,
    grounded: Collection[str], resolve_report: HypothesisReport | None,
) -> str | None:
    """Check the version-bound assessment against the viewer's current evidence and report rights."""
    ref = hyp.ref
    evaluation = hyp.evidence_assessment
    binding = state.hypothesis_evaluation_basis.get(ref)
    if binding and binding[0] == hyp.mechanism_version:
        directional = evaluation in DIRECTIONAL
        subject = BoundRef(ref=ref, version=hyp.mechanism_version)

        for basis in binding[1]:
            if basis.ref.startswith("REPORT:"):
                try:
                    report_version = resolve_report(basis.ref, subject, directional) if resolve_report else None
                except DomainError:
                    report_version = None
                if report_version != basis.version:
                    evaluation = None
                    break
            elif not current_basis(state, basis, material):
                evaluation = None
                break
        if directional and not any(
            basis.ref in grounded
            or (basis.ref not in state.claims and not topology_ref(basis.ref))
            for basis in binding[1]
        ):
            evaluation = None
    return evaluation


def stage_cognition(
    state: EpistemicState,
    action: CognitionUpdate,
    *,
    producer: Producer,
    tool_call: tuple[str, str],
    revision: int,
    task: TaskContract,
    devices: Collection[str],
    resolve_material: Material,
    current_material: Material,
    bind_version: Callable[[str, str, int, str], str],
    assigned_hypotheses: Mapping[str, int] | None = None,
    resolve_report: HypothesisReport | None = None,
    citation_receipts: Callable[[str, str], tuple[str, ...]] | None = None,
) -> tuple[CognitionCommit, EpistemicState]:
    if producer.assignment_ref and not isinstance(action, SubmitClaims):
        raise ContractViolation("HYPOTHESIS_WRITE_FORBIDDEN")
    aliases: dict[str, str] = {}
    claims: list[Claim] = []
    hypotheses: list[Hypothesis] = []
    evaluations: list[ClaimEvaluation] = []
    hypothesis_basis: dict[str, tuple[BoundRef, ...]] = {}
    relations: list[Relation] = []
    staged = deepcopy(state)
    seen: set[str] = set()

    def allocate(alias: str, kind: str, field: str) -> str:
        if not fullmatch(r"local:[A-Za-z0-9_][A-Za-z0-9_.-]{0,57}", alias) or alias in aliases:
            guidance = (
                "Use the formal hyp: ID issued by the Host. "
                "If you supply an alias, make it unique in this response and use local:<name>."
                if kind == "hyp" else
                "Use a unique local:<name> alias for each new Claim in this submission."
            )
            raise ReferenceIssue("COGNITION_REF", "WRONG_TYPE", field, alias, guidance=guidance)
        aliases[alias] = _allocate_ref(state.case_id, tool_call, kind, alias)
        return aliases[alias]

    def claim_ref(ref: str, field: str) -> Claim:
        actual = aliases.get(ref, canonical_ref(ref))
        original = state.claims.get(actual)
        current = staged.claims.get(actual)
        if current is None:
            raise ReferenceIssue("CLAIM", "NOT_FOUND", field, ref)
        if original:
            bind_version(ref, field, original.version, "CLAIM")
        return current

    def claim_pin(ref: str, field: str) -> BoundRef:
        row = claim_ref(ref, field)
        return BoundRef(ref=row.ref, version=row.version)

    def source(ref: str, field: str, *, neutral: bool = True) -> BoundRef:
        actual = aliases.get(ref, canonical_ref(ref))
        if actual in staged.claims or ref.startswith(("claim:", "local:")):
            return claim_pin(ref, field)
        if staged.hypothesis(actual) or actual.startswith("hyp:"):
            raise ReferenceIssue("COGNITION_SOURCE", "WRONG_TYPE", field, ref)
        if topology_ref(actual) and not neutral:
            raise ReferenceIssue("STRUCTURE", "NO_DIRECTIONAL_BASIS", field, ref)
        return BoundRef(ref=actual, version=resolve_material(ref, field))

    def target(ref: str, field: str) -> BoundRef:
        actual = aliases.get(ref, canonical_ref(ref))
        if hyp := staged.hypothesis(actual):
            if producer.assignment_ref:
                bound = (assigned_hypotheses or {}).get(actual)
                if bound is None:
                    raise ReferenceIssue("HYPOTHESIS", "OUTSIDE_SCOPE", field, ref)
                if bound != hyp.mechanism_version:
                    raise ReferenceIssue("HYPOTHESIS", "STALE", field, ref)
            if (original := state.hypothesis(actual)) is not None:
                bind_version(ref, field, original.snapshot_version, "HYPOTHESIS")
            return BoundRef(ref=actual, version=hyp.mechanism_version)
        if actual in staged.claims or ref.startswith(("claim:", "local:")):
            return claim_pin(ref, field)
        if ref.startswith("hyp:"):
            raise ReferenceIssue("HYPOTHESIS", "NOT_FOUND", field, ref)
        raise ReferenceIssue("COGNITION_TARGET", "WRONG_TYPE", field, ref)

    def grounds(basis: tuple[BoundRef, ...], subject: BoundRef) -> None:
        relations.extend(
            Relation(
                source=row, target=subject, relation="GROUNDS", producer=producer,
                citation_receipt_ids=citation_receipts(row.ref, "basis_refs") if citation_receipts else (),
            )
            for row in basis
        )

    def add_hypothesis(ref: str, payload: dict, field: str, *, creating: bool = False) -> None:
        for index, device in enumerate(payload["fault_targets"]):
            if device not in devices:
                omit = ("Select a permitted candidate attribution target."
                        if creating else "Omit fault_targets to keep the current targets.")
                raise ReferenceIssue(
                    "UNKNOWN_FAULT", "TARGET", f"{field}[{index}]", device,
                    guidance=f"Use an exact permitted device ID from allowed_fault_targets. {omit}",
                    details={
                        "value": device,
                        "allowed_fault_targets": sorted(name for name in devices if task.allows_fault_target(name)),
                    },
                )
        ensure_hypothesis_fault_targets(task, payload["fault_targets"], hypothesis_id=ref)
        row = Hypothesis.model_validate(payload)
        hypotheses.append(row)
        staged.record_hypothesis(row, revision)

    if isinstance(action, ProposeHypotheses):
        for index, item in enumerate(action.hypotheses):
            ref = allocate(item.ref or f"local:h{index + 1}", "hyp", f"hypotheses[{index}].ref")
            add_hypothesis(
                ref,
                {
                    "ref": ref,
                    "mechanism": item.mechanism,
                    "rationale": item.rationale,
                    "fault_targets": item.fault_targets,
                },
                f"hypotheses[{index}].fault_targets", creating=True,
            )
            grounds(
                tuple(
                    source(ref, f"hypotheses[{index}].basis_refs[{i}]")
                    for i, ref in enumerate(item.basis_refs)
                ),
                target(ref, "ref"),
            )
    elif isinstance(action, ReviseHypothesis):
        ref = canonical_ref(action.ref)
        prior = state.hypothesis(ref)
        if prior is None:
            raise ReferenceIssue("HYPOTHESIS", "NOT_FOUND", "ref", action.ref)
        bind_version(action.ref, "ref", prior.snapshot_version, "HYPOTHESIS")
        payload = {
            field: getattr(prior, field)
            for field in Hypothesis.model_fields
            if hasattr(prior, field)
        }
        payload.update(
            action.model_dump(
                include={"mechanism", "rationale", "fault_targets"}, exclude_unset=True
            )
        )
        if " ".join(payload["mechanism"].split()) != " ".join(prior.mechanism.split()) or set(
            payload["fault_targets"]
        ) != set(prior.fault_targets):
            payload["evidence_assessment"] = None
        if "status" in action.model_fields_set:
            payload["evidence_assessment"] = action.status
        add_hypothesis(ref, payload, "fault_targets")
        basis = tuple(source(ref, f"basis_refs[{i}]") for i, ref in enumerate(action.basis_refs))
        subject = target(action.ref, "ref")
        if "status" in action.model_fields_set:
            if action.report_refs and resolve_report is None:
                raise ContractViolation("HYPOTHESIS_REPORT_UNAVAILABLE")
            reports = () if resolve_report is None else tuple(
                BoundRef(ref=ref, version=resolve_report(ref, subject, action.status in DIRECTIONAL))
                for ref in action.report_refs
            )
            hypothesis_basis[canonical_ref(action.ref)] = basis + reports
        grounds(basis, subject)
    else:
        for i, item in enumerate(action.claims):
            field = f"claims[{i}].ref"
            if (canonical := canonical_ref(item.ref)) in seen:
                raise ReferenceIssue("CLAIM", "WRONG_TYPE", field, item.ref)
            seen.add(canonical)
            if item.ref.startswith("local:"):
                ref = allocate(item.ref, "claim", field)
                if item.statement is None:
                    raise ContractViolation(f"CLAIM_STATEMENT_REQUIRED: claims[{i}].statement")
                row = Claim(ref=ref, statement=item.statement, version=1, producer=producer)
            else:
                previous = claim_ref(item.ref, field)
                if item.statement is None or " ".join(item.statement.split()) == " ".join(
                    previous.statement.split()
                ):
                    continue
                if previous.producer != producer:
                    raise ReferenceIssue(
                        "CLAIM", "STATEMENT_EDIT_FORBIDDEN", f"claims[{i}].statement", item.ref,
                        guidance="Omit statement to record your own evaluation of the delivered Claim.",
                    )
                row = previous.model_copy(
                    update={
                        "statement": item.statement,
                        "version": previous.version + 1,
                    }
                )
            claims.append(row)
            staged.claims[row.ref] = row
        for i, item in enumerate(action.claims):
            subject = claim_pin(item.ref, f"claims[{i}].ref")
            basis = tuple(
                source(ref, f"claims[{i}].basis_refs[{j}]") for j, ref in enumerate(item.basis_refs)
            )
            if "status" in item.model_fields_set:
                if item.status is not None and not item.rationale:
                    raise ContractViolation(f"CLAIM_RATIONALE_REQUIRED: claims[{i}].rationale")
                evaluation = ClaimEvaluation(
                    subject=subject, producer=producer, status=item.status,
                    rationale=item.rationale, basis=basis,
                )
                prior = state.claim_evaluations.get((subject.ref, producer.role, producer.assignment_ref))
                if prior is not None and prior.model_copy(update={"basis_receipts": {}}) == evaluation:
                    evaluation = prior
                elif citation_receipts is not None:
                    receipts = {
                        pin.ref: ids for pin in basis
                        if (ids := citation_receipts(pin.ref, f"claims[{i}].basis_refs"))
                    }
                    evaluation = evaluation.model_copy(update={"basis_receipts": receipts})
                evaluations.append(evaluation)
            else:
                grounds(basis, subject)
        for i, row in enumerate(action.relations):
            if row.relation != "GROUNDS" and row.reason is None:
                raise ContractViolation(f"RELATION_REASON_REQUIRED: relations[{i}].reason")
            source_pin = source(
                row.source_ref, f"relations[{i}].source_ref", neutral=row.relation == "GROUNDS",
            )
            relations.append(
                Relation(
                    source=source_pin,
                    target=target(row.target_ref, f"relations[{i}].target_ref"),
                    relation=row.relation,
                    reason=row.reason,
                    producer=producer,
                    citation_receipt_ids=(
                        citation_receipts(source_pin.ref, f"relations[{i}].source_ref")
                        if citation_receipts else ()
                    ),
                )
            )
    for index, relation in enumerate(relations):
        prior = state.relations.get((
            relation.source.ref, relation.target.ref, relation.relation,
            relation.producer.role, relation.producer.assignment_ref,
        ))
        if prior is not None and prior.model_copy(update={"citation_receipt_ids": ()}) == (
            relation.model_copy(update={"citation_receipt_ids": ()})
        ):
            relations[index] = prior
    commit = CognitionCommit(
        case_id=state.case_id,
        producer=producer,
        invocation=tool_call[0],
        tool_call_id=tool_call[1],
        request_digest=cognition_request_digest(action),
        local_refs=aliases,
        revision=revision,
        hypotheses=tuple(hypotheses),
        hypothesis_evaluation_basis=hypothesis_basis,
        claims=tuple(claims),
        evaluations=tuple(evaluations),
        relations=tuple(relations),
    )
    committed = deepcopy(state)
    committed.record_cognition(commit)
    ground = grounded_claims(committed, valid_relations(committed, current_material), current_material)
    directional_basis = [row.basis for row in evaluations if row.status in DIRECTIONAL]
    if isinstance(action, ReviseHypothesis) and action.status in DIRECTIONAL:
        directional_basis.append(hypothesis_basis[canonical_ref(action.ref)])
    for basis in directional_basis:
        if not any(
            pin.ref in ground or (pin.ref not in committed.claims and not topology_ref(pin.ref))
            for pin in basis
        ):
            raise ContractViolation(
                "COGNITION_EVIDENCE_REQUIRED: select a basis grounded in real Evidence"
            )
    return commit, committed


def cognition_request_digest(action: CognitionUpdate) -> str:
    return sha256(action.model_dump_json(exclude_unset=True).encode()).hexdigest()
