"""Bind an SDK cognition transaction against the Case's existing authorities."""

from __future__ import annotations

from typing import TYPE_CHECKING

from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from hashlib import sha256
from re import fullmatch
from uuid import NAMESPACE_URL, uuid5


from anthill.reasoning.epistemic_state import EpistemicState
from anthill.case.orchestration.session import DiagnosisSession
from anthill.reasoning.fault_targets import ensure_hypothesis_fault_targets
from anthill.evidence.references import ReferenceIssue
from anthill.topology.versions import topology_version
from anthill.reasoning.versions import canonical_ref
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.case import TaskContract
from anthill.contracts.cognition import (
    BoundRef,
    Claim,
    ClaimEvaluation,
    CognitionCommit,
    Hypothesis,
    Producer,
    ProposeHypotheses,
    Relation,
    ReviseHypothesis,
    SubmitClaims,
)
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.evidence import EvidenceRecord

GRAPH_UPDATE_TYPES = (ProposeHypotheses, ReviseHypothesis, SubmitClaims)
type CognitionUpdate = ProposeHypotheses | ReviseHypothesis | SubmitClaims
type Material = Callable[[str, str], str]
type HypothesisReport = Callable[[str, BoundRef, bool], str]

DIRECTIONAL = frozenset({"SUPPORTED", "REFUTED", "PROVISIONAL"})


if TYPE_CHECKING:
    from anthill.case.evidence_access import EvidenceAccess


def _project_relations(relations: tuple[Relation, ...]) -> tuple[Relation, ...]:
    recent = sorted(reversed(range(len(relations))),
                    key=lambda index: relations[index].relation != "REFUTES")[:48]
    return tuple(relations[index] for index in sorted(recent))


def _allocate_ref(case_id: str, tool_call: tuple[str, str], kind: str, alias: str) -> str:
    identity = uuid5(NAMESPACE_URL, repr((case_id, *tool_call, kind, alias)))
    return f"{kind}:{identity.hex}"


def topology_ref(ref: str) -> bool:
    return ref.startswith(("topology:node:", "topology:edge:"))


def evidence_pin(row: EvidenceRecord) -> str:
    return topology_version(row.version.model_dump(mode="json"))


def note_cognition_delivery(
    versions: dict[str, set[int | str]], graph: object, hypotheses: Collection[dict] = (),
) -> None:
    for row in (*hypotheses, *(graph.get("nodes", ()) if isinstance(graph, dict) else ())):
        if "statement" in row:
            version = row["version"]
        elif "mechanism" in row and "version_ref" in row:
            version = row["snapshot_version"]
        else:
            continue
        versions.setdefault(row["ref"], set()).add(version)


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


def _current(state: EpistemicState, pin: BoundRef, material: Material) -> bool:
    return _versions(state, pin.ref, material) == pin.version


def _grounded(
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
        and _current(state, row.subject, material)
        and all(_current(state, basis, material) for basis in row.basis)
        for basis in row.basis
    ]
    roots = {
        source for source, _ in links if source not in state.claims and not topology_ref(source)
    }
    while advance := {target for source, target in links if source in roots} - roots:
        roots.update(advance)
    return roots


def _valid_relations(state: EpistemicState, material: Material) -> tuple[Relation, ...]:
    return tuple(
        row
        for row in state.relations.values()
        if _current(state, row.source, material) and _current(state, row.target, material)
    )


def _with_evaluation_grounds(
    relations: tuple[Relation, ...], evaluations: Collection[ClaimEvaluation],
) -> tuple[Relation, ...]:
    """Show one neutral edge per source and subject, retaining evaluation provenance."""
    grounds = {}
    for evaluation in evaluations:
        for source in evaluation.basis:
            if source.ref.startswith(("ev:", "span:", "receipt:")):
                grounds.setdefault((source, evaluation.subject), []).append(evaluation)
    result = []
    for relation in relations:
        matches = grounds.pop((relation.source, relation.target), ()) if relation.relation == "GROUNDS" else ()
        result.append(relation.model_copy(update={
            "evaluation_producers": tuple(dict.fromkeys(row.producer for row in matches)),
        }) if matches else relation)
    for (source, target), matches in grounds.items():
        producers = tuple(dict.fromkeys(row.producer for row in matches))
        result.append(Relation(
            source=source, target=target, relation="GROUNDS", producer=producers[0],
            evaluation_producers=producers,
        ))
    return tuple(result)


def cognition_view(
    state: EpistemicState,
    material: Material,
    *,
    hypothesis_refs: Collection[str] | None = None,
    focus_refs: Collection[str] = (),
    assignment_ref: str | None = None,
    bounded: bool = True,
    resolve_report: HypothesisReport | None = None,
    page_focus: bool = False,
    recall_index: bool = False,
) -> dict:
    hypotheses = tuple(
        ref for ref in state.hypothesis_refs if hypothesis_refs is None or ref in hypothesis_refs
    )
    relations = _valid_relations(state, material)
    grounded = _grounded(state, relations, material)
    claims = set(state.claims)
    if assignment_ref:
        selected = {
            ref
            for ref, claim in state.claims.items()
            if claim.producer.assignment_ref == assignment_ref
        } | set(hypotheses)
        while (
            upstream := {
                row.source.ref
                for row in relations
                if row.target.ref in selected and row.source.ref in claims
            }
            - selected
        ):
            selected.update(upstream)
        claims.intersection_update(selected)
    allowed_claims = frozenset(claims)
    if bounded:
        # Keep authoritative counterevidence and divergent current evaluations ahead
        # of recent, unrelated claims when the existing projection fills up.
        assessed: dict[str, set[str]] = {}
        for row in state.claim_evaluations.values():
            if (
                row.subject.ref in claims and row.status is not None
                and _current(state, row.subject, material)
                and all(_current(state, pin, material) for pin in row.basis)
            ):
                assessed.setdefault(row.subject.ref, set()).add(row.status)
        disagreements = {ref for ref, statuses in assessed.items() if len(statuses) > 1}
        counter = tuple(row for row in relations if row.relation == "REFUTES")
        connected = {pin.ref for row in counter for pin in (row.source, row.target)}
        important = disagreements | connected
        recent_claims = [ref for ref in reversed(state.claims) if ref in claims]
        selected_claims = sorted(recent_claims, key=lambda ref: ref not in important)[:24]
        claims = set(selected_claims)
        recent_hypotheses = tuple(reversed(hypotheses))
        selected_hypotheses = set(sorted(recent_hypotheses, key=lambda ref: ref not in connected)[:24])
        hypotheses = tuple(ref for ref in hypotheses if ref in selected_hypotheses)
    visible = claims | set(hypotheses)
    recall_targets = sorted({
        row.target.ref for row in relations
        if row.target.ref not in visible or row.source.ref in allowed_claims - claims
    }) if recall_index else []
    evaluations = [
        row
        for row in state.claim_evaluations.values()
        if row.subject.ref in claims
        and row.status is not None
        and _current(state, row.subject, material)
        and all(
            _current(state, basis, material)
            and (basis.ref not in state.claims or basis.ref in allowed_claims)
            for basis in row.basis
        )
        and (
            row.status not in DIRECTIONAL
            or any(
                basis.ref in grounded
                or (basis.ref not in state.claims and not topology_ref(basis.ref))
                for basis in row.basis
            )
        )
    ]
    relations = tuple(
        row
        for row in relations
        if row.target.ref in visible
        and (row.source.ref not in state.claims or row.source.ref in claims)
    )
    relations = _with_evaluation_grounds(relations, evaluations)
    if bounded:
        selected = _project_relations(relations)
        if recall_index:
            recall_targets = sorted({
                *recall_targets, *(row.target.ref for row in relations if row not in selected),
            })
        relations = selected
    by_claim = {}
    for row in evaluations:
        by_claim.setdefault(row.subject.ref, []).append(
            row.model_dump(mode="json", exclude={"basis_receipts"} if bounded or page_focus else None)
        )
    evidence = {
        pin.ref
        for pin in (
            *(row.source for row in relations),
            *(basis for row in evaluations for basis in row.basis),
        )
        if pin.ref not in state.claims and not topology_ref(pin.ref)
    }
    nodes = [{"kind": "evidence", "ref": ref} for ref in sorted(evidence)]
    for ref in sorted(claims):
        claim = state.claims[ref]
        current = by_claim.get(ref, [])
        nodes.append(
            {
                "kind": "claim",
                **claim.model_dump(mode="json"),
                "version_ref": f"{ref}@{claim.version}",
                "evaluations": current,
                **({"status": "UNASSESSED"} if not current else {}),
            }
        )
    for ref in hypotheses:
        hyp = state.hypothesis(ref)
        assert hyp is not None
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
                elif not _current(state, basis, material):
                    evaluation = None
                    break
            if directional and not any(
                basis.ref in grounded
                or (basis.ref not in state.claims and not topology_ref(basis.ref))
                for basis in binding[1]
            ):
                evaluation = None
        nodes.append(
            {
                "kind": "hypothesis",
                "ref": ref,
                "mechanism": hyp.mechanism,
                "rationale": hyp.rationale,
                "fault_targets": list(hyp.fault_targets),
                "version": hyp.mechanism_version,
                "snapshot_version": hyp.snapshot_version,
                "version_ref": f"{ref}@{hyp.snapshot_version}",
                "status": evaluation or "UNASSESSED",
            }
        )
    if focus_refs:
        known = {node["ref"] for node in nodes}
        focus = set(focus_refs) & known
        if not focus:
            return {"nodes": [], "relations": []}
        focused = tuple(
            row for row in relations if row.source.ref in focus or row.target.ref in focus
        )
        if not page_focus:
            focused = _project_relations(focused)
        neighbors = focus | {pin.ref for row in focused for pin in (row.source, row.target)}
        nodes = [node for node in nodes if node["ref"] in neighbors]
        relations = focused
    return {
        "nodes": nodes,
        "relations": [
            row.model_dump(mode="json", exclude={"citation_receipt_ids"} if (bounded or page_focus) else None)
            for row in relations
        ],
        **({"recall_targets": recall_targets} if recall_targets else {}),
    }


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
        request_digest=_request_digest(action),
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
    ground = _grounded(committed, _valid_relations(committed, current_material), current_material)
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


def _request_digest(action: CognitionUpdate) -> str:
    return sha256(action.model_dump_json(exclude_unset=True).encode()).hexdigest()


def commit_cognition(
    session: DiagnosisSession,
    action: CognitionUpdate,
    *,
    producer: Producer,
    tool_call: tuple[str, str],
    revision: int,
    resolve_material: Material,
    current_material: Material,
    bind_version: Callable[[str, str, int, str], str],
    validate_transaction: Callable[[DomainTransaction], None],
    assigned_hypotheses: Mapping[str, int] | None = None,
    resolve_report: HypothesisReport | None = None,
    evidence_access: EvidenceAccess | None = None,
) -> tuple[bool, dict[str, str]]:
    for event in reversed(session.trace.events):
        if event["kind"] != "cognition_committed":
            continue
        payload = event["payload"]
        if (payload["invocation"], payload["tool_call_id"]) == tool_call:
            if payload["request_digest"] != _request_digest(action) or payload[
                "producer"
            ] != producer.model_dump(mode="json"):
                raise ContractViolation("COGNITION_TOOL_CALL_CONFLICT")
            return False, dict(payload["local_refs"])
    commit, staged = stage_cognition(
        session.epistemic,
        action,
        producer=producer,
        tool_call=tool_call,
        revision=revision,
        task=session.case.task,
        devices=session.inventory.devices,
        resolve_material=resolve_material,
        current_material=current_material,
        bind_version=bind_version,
        assigned_hypotheses=assigned_hypotheses,
        resolve_report=resolve_report,
        citation_receipts=evidence_access.citation_receipts if evidence_access else None,
    )
    if (
        all(
            staged.hypothesis(row.ref) == session.epistemic.hypothesis(row.ref)
            for row in commit.hypotheses
        )
        and staged.claims == session.epistemic.claims
        and staged.claim_evaluations == session.epistemic.claim_evaluations
        and staged.relations == session.epistemic.relations
        and staged.hypothesis_evaluation_basis == session.epistemic.hypothesis_evaluation_basis
    ):
        return False, commit.local_refs

    material = {
        pin.ref
        for pin in (
            *(row.source for row in commit.relations),
            *(pin for row in commit.evaluations for pin in row.basis),
            *(pin for basis in commit.hypothesis_evaluation_basis.values() for pin in basis),
        )
    }

    def persist(tx: DomainTransaction) -> None:
        validate_transaction(tx)
        session.require_current_read_context(tx, tuple(sorted(ref for ref in material if ref.startswith("ev:"))))

    session.trace.append("cognition_committed", commit.model_dump(mode="json"), commit=persist)
    session.epistemic = staged
    session.known_hypotheses.update(row.ref for row in commit.hypotheses)
    if evidence_access is not None:
        evidence_access.note_committed_references(material)
    return True, commit.local_refs
