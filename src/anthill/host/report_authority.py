"""Bind formal replies to the original request and verify their current sources."""


from typing import get_args

from anthill.case.provenance import response_sources
from anthill.case.records import CaseStatus
from anthill.communication.messages import VERIFICATION_FIELDS, Coverage, Verdict
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.sources import validation_sources
from anthill.host.grounding import received_content
from anthill.host.history import (
    VERIFIER,
    delivered_messages,
    formal_reports,
    formal_request,
    request_execution,
    material_delivered,
)
from anthill.host.policy import ReportReferencesDenied, message_pin_resolver, require_current_basis
from anthill.reasoning.graph import load_task_graph
from anthill.reasoning.provenance import active_refutations, trace
from anthill.reasoning.records import BoundRef
from anthill.topology.versions import topology_ref, topology_version


def _basis_relations(state, pin):
    ref, version = pin.rsplit("@", 1)
    root = BoundRef(ref=ref, version=int(version))
    return trace(state, root, historical=True, include_refutations=False).relations


def _self_refutations(state, target, actor, events, delivered, lookup, structure_version):
    """Only the submitting instance must reconcile its own objections before full support."""
    def material(ref):
        if topology_ref(ref):
            return structure_version(ref)
        try:
            return lookup(ref)[1].span_id if ref.startswith("E") else None
        except DomainError:
            return None

    conflicts = []
    ids = {ref: name for name, ref in state.relation_ids().items()}
    for edge in active_refutations(state, target, material, events):
        if edge.producer.instance_handle != actor:
            continue
        # The creator can receive its own relation ID in this rejection.
        row = {"relation": "REFUTES", "relation_ref": ids[edge.ref], "target": target}
        source = edge.source.ref
        if not source.startswith("E"):
            source += f"@{edge.source.version}"
        if source in delivered:
            row["source"] = source
        else:
            row["withheld"] = True
        conflicts.append(row)
    return conflicts


def validate_report(tx, case_id, actor, request_id, args, *, resolve, topology_basis=dict):
    if request_id not in tx.relations(case_id):
        raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
    target = formal_request(tx, case_id, request_id)
    if not target:
        raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
    for field in VERIFICATION_FIELDS:
        if not args.get(field):
            raise ContractViolation(field.upper() + "_REQUIRED")
    if args["coverage"] not in get_args(Coverage) or args["verdict"] not in get_args(Verdict):
        raise ContractViolation("INVALID_ACTION")
    delivered_material = material_delivered(tx, case_id, actor)

    def bind_version(ref, field, version, kind):
        if ref != f"{canonical_ref(ref)}@{version}" or ref not in delivered_material:
            raise ContractViolation("REPORT_EVIDENCE_DENIED")

    def structure_version(ref):
        return topology_version(basis[ref]) if ref in basis else None

    def freeze_basis(refs):
        closure = {}
        if not refs:
            return closure
        resolve_claim = message_pin_resolver(tx, case_id, actor, resolve, kind="claim")
        first = {}
        bind, _ = response_sources(
            tx, case_id, actor, state, bind_version,
            topology_version=structure_version, validation=lookup,
        )
        for i, ref in enumerate(refs):
            try:
                pin = resolve_claim(i, ref)
            except ReferenceIssue as error:
                issues.append(error)
                continue
            if pin in first:
                issues.append(ReferenceIssue(
                    "REPORT", "EVIDENCE_DENIED", f"references[{i}]", ref,
                    guidance=f"This Claim repeats references[{first[pin]}]. Remove the duplicate.",
                ))
                continue
            first[pin] = i
            try:
                decision = bind(pin, "references")
                sources = [source.span.span_id for source in decision.sources]
            except DomainError:
                issues.append(ReferenceIssue(
                    "REPORT", "EVIDENCE_DENIED", f"references[{i}]", ref,
                    guidance="The Claim's sources could not be validated. Check its current "
                             "evidence and dependencies or select a different grounded Claim.",
                ))
                continue
            edges = _basis_relations(state, pin)
            dependencies = {edge.source for edge in edges if topology_ref(edge.source.ref)}
            closure[pin] = {
                **({"structure": {p.ref: p.version for p in dependencies}} if dependencies else {}),
                "claims": [f"{claim.ref}@{claim.version}" for claim in decision.claims],
                "evidence": sources,
                "relations": [edge.ref for edge in edges],
            }
        if not issues and args["verdict"] in {"SUPPORTED", "REFUTED"}:
            received = received_content(tx, case_id, actor)
            refs = dict.fromkeys(ref for row in closure.values() for ref in row["evidence"])
            if not any(received(ref) for ref in refs):
                issues.append(ReferenceIssue(
                    "REPORT", "INDEPENDENT_EVIDENCE_REQUIRED", "references", "",
                    guidance=(
                        "Request remains open. SUPPORTED or REFUTED requires you to receive "
                        "at least one full span from this report. Use read_evidence or "
                        "read_observation before retrying. Do not re-register. Choose from "
                        + ", ".join(refs)
                    ),
                ))
        return closure

    original = tx.message(case_id, request_id)
    role = tx.instances(case_id).get(actor)
    if (
        not role or role["capability"] != VERIFIER or role["status"] != "RUNNING"
        or tx.relations(case_id).get(request_id) != (original["sender"], actor)
        or request_execution(tx, case_id, request_id).executor() != actor
        or tx.active_request(case_id, actor) != request_id
        or tx.instances(case_id)[original["sender"]]["task_id"] != role["task_id"]
        or tx.get(case_id).status != CaseStatus.RUNNING
    ):
        raise ContractViolation("REPORT_REQUIRES_FORMAL_REQUEST")
    if target not in dict(delivered_messages(tx, case_id, actor)).get(request_id, ()):
        raise ContractViolation("REPORT_REQUEST_NOT_DELIVERED")
    events = tx.cognition_events(case_id, role["task_id"])
    state = load_task_graph(tx, case_id, actor, events=events)
    if not state.pinned_hypothesis(target) or resolve(tx, case_id, actor, target) != target:
        raise ContractViolation("REPORT_TARGET_MISMATCH")
    refs = args.get("references", ())
    issues = []
    lookup = validation_sources(tx, case_id)
    supporting = args["coverage"] == "FULL_MECHANISM" and args["verdict"] == "SUPPORTED"
    has_structure = (refs or supporting) and any(
        topology_ref(e.source.ref) for e in state.relations
    )
    basis = topology_basis() if has_structure else {}
    if not refs and args["verdict"] != "UNDETERMINED":
        issues.append(ReferenceIssue(
            "REPORT", "EVIDENCE_DENIED", "references", "",
            guidance="Include a grounded Claim supporting this verdict.",
        ))
    closure = freeze_basis(refs)
    if supporting:
        conflicts = _self_refutations(
            state, target, actor, events, delivered_material, lookup, structure_version,
        )
        if conflicts:
            issues.insert(0, ReferenceIssue(
                "REPORT", "SELF_REFUTATION_CONFLICT", "verdict", target,
                guidance="Request remains open. FULL_MECHANISM + SUPPORTED conflicts with your "
                         "active REFUTES. Check cognition/graph.json. Use retract_relation "
                         "only for incorrect links. Preserve valid counterevidence and reassess "
                         "coverage and verdict.",
                details={"conflicts": conflicts},
            ))
    if issues:
        if len(issues) == 1 and issues[0].field == "references":
            raise issues[0]
        raise ReportReferencesDenied(issues)
    return {"hypothesis": target, "references": list(closure), "claim_basis": closure,
            **{k: args[k] for k in ("coverage", "verdict", "reason")}}


def admit_report(tx, case_id, actor, request, args, *, resolve, snapshot):
    require_current_basis(tx, case_id, actor, topology=False)
    return validate_report(tx, case_id, actor, request, args, resolve=resolve,
                           topology_basis=lambda: snapshot(tx, case_id)[1].citation_basis())


def current_reports(
    tx, case_id, actor, state, *, topology_version=lambda ref: None, source_current=None,
):
    """Keep every applicable reply, including counterevidence pending delivery."""
    active = {}
    lookup = validation_sources(tx, case_id)
    if state.case_id != case_id or state.task_id != tx.instances(case_id)[actor]["task_id"]:
        raise ContractViolation("REPORT_TASK_MISMATCH")
    for msg in formal_reports(tx, case_id, receiver=actor):
        closure = msg["claim_basis"]
        proofs = [closure.get(pin) for pin in msg["references"]]
        if any(
            not proof or state.retracted.intersection(proof.get("relations", ()))
            or any(topology_version(ref) != v for ref, v in proof.get("structure", {}).items())
            or any((obj := state.claims.get(canonical_ref(pin))) is None or f"{obj.ref}@{obj.version}" != pin
                   for pin in proof["claims"])
            for proof in proofs
        ):
            continue
        # Pre-correction REPORTs lack edge pins. Resolve only their original ancestry.
        if state.retracted and any("relations" not in proof for proof in proofs):
            events = tx.diagnosis_events(case_id)
            end = next(i for i, e in enumerate(events)
                       if e["kind"] == "closed" and e.get("message_id") == msg["message_id"])
            original = load_task_graph(tx, case_id, actor, events=events[:end])
            if any(edge.ref in state.retracted for pin in msg["references"]
                   for edge in _basis_relations(original, pin)):
                continue
        sources = tuple(dict.fromkeys(ref for proof in proofs for ref in proof["evidence"]))
        try:
            for pin in sources:
                lookup(pin)
        except DomainError:
            continue
        active[msg["message_id"], msg["hypothesis"]] = {
            **msg, "source_pins": sources,
            "claim_pins": tuple(dict.fromkeys(pin for proof in proofs for pin in proof["claims"])),
        }
    return active


def full_support(review):
    return (review["source_pins"] and review["coverage"] == "FULL_MECHANISM"
            and review["verdict"] == "SUPPORTED")


def require_selected_reports(target, refs, field, *, current, delivered):
    candidates = []
    for i, ref in enumerate(refs):
        if (ref, target) not in current or target not in delivered.get(ref, ()):
            mismatch = (ref, target) not in current and any(
                (ref, other) in current for other in delivered.get(ref, ()) if other != target
            )
            raise ReferenceIssue(
                "RCA", "REPORT_TARGET_MISMATCH" if mismatch else "REPORT_NOT_CITED_OR_DELIVERED",
                f"{field}[{i}]", ref, guidance="Use a delivered, applicable REPORT for this exact mechanism.",
                details={"target": target, "report_targets": [
                    pin for pin in delivered.get(ref, ()) if pin.startswith("hyp:")
                ]},
            )
        candidates.append(current[ref, target])
    _check_report_refutations(target, field, current, delivered)
    if not candidates or not all(full_support(item) for item in candidates):
        raise ContractViolation("RCA_INDEPENDENT_HVA_REPORT_REQUIRED")


def _check_report_refutations(target, field, current, delivered):
    conflicts = [
        {"verdict": "REFUTED", "target": target, **(
            {"report": mid} if target in delivered.get(mid, ()) else {"withheld": True}
        )}
        for (mid, pin), item in current.items()
        if pin == target and item["coverage"] == "FULL_MECHANISM"
        and item["verdict"] == "REFUTED" and item["source_pins"]
    ]
    if conflicts:
        raise ReferenceIssue(
            "RCA", "CONTESTED_MECHANISM", field, target,
            guidance="Review the independent REFUTED REPORT for this version.",
            details={"target": target, "conflicts": conflicts},
        )


def report_guidance(target, current, delivered):
    """Explain a failed save using only applicable sources and disclosed HVA judgments."""
    key = canonical_ref(target)
    visible = [
        review for (mid, pin), review in current.items()
        if pin in delivered.get(mid, ()) and canonical_ref(pin) == key
    ]
    exact = [review for review in visible if review["hypothesis"] == target]
    if not exact:
        if visible:
            return (
                "The delivered REPORT concerns a different version of this hypothesis. "
                "Request fresh HVA review of the current version; old reports cannot transfer."
            )
        return (
            "No applicable independent HVA REPORT has been delivered for this hypothesis. "
            "Request verification of its exact version and wait for the REPORT. "
            "A HANDOFF is not a REPORT."
        )
    if all(review["coverage"] == "PARTIAL" and review["verdict"] != "REFUTED" for review in exact):
        return (
            "The delivered REPORT coverage for this version is only PARTIAL. "
            "Investigate gaps and request reassessment, or save a grounded PARTIAL diagnosis "
            "with unresolved issues. CONCLUDE requires FULL_MECHANISM support."
        )
    return "Select a delivered FULL_MECHANISM, SUPPORTED REPORT for this version or reassess."


def select_support(action, current, delivered, result_ref):
    if action.kind == "CONCLUDE" and not action.reports:
        # Only a new proposal may resolve an omitted selection. FINISH never reselects.
        matches = [
            mid for (mid, target), review in current.items()
            if target == action.hypothesis and target in delivered.get(mid, ())
            and full_support(review)
        ]
        _check_report_refutations(action.hypothesis, "reports", current, delivered)
        if result_ref is not None or not matches:
            raise ContractViolation("RCA_INDEPENDENT_HVA_REPORT_REQUIRED")
        if len(matches) > 1:
            raise ReferenceIssue(
                "RCA", "AMBIGUOUS_REPORT_SELECTION", "reports", "",
                guidance="Multiple delivered reports support this mechanism. Select the reports to use.",
                details={"target": action.hypothesis, "reports": matches},
            )
        action = action.model_copy(update={"reports": tuple(matches)})
    return action


def delivered_review(state, current, delivered, ref, target):
    """Resolve an adopted judgment for either a complete or a partial finding."""
    if target not in delivered.get(ref, ()) or (ref, target) not in current:
        raise ContractViolation("RCA_REPORT_NOT_CITED_OR_DELIVERED")
    key = canonical_ref(target)
    subject = state.hypothesis(key) or state.claims.get(key)
    if subject is None or target != f"{key}@{subject.version}":
        raise ContractViolation("RCA_REPORT_TARGET_MISMATCH")
    return current[ref, target]
