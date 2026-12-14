"""Independent-evaluation delivery and applicability in one SQLite snapshot."""

from secrets import token_urlsafe
from typing import Literal

from pydantic import Field, model_validator

from anthill.case.records import CaseStatus
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation, DomainError
from anthill.evidence.references import evidence_pin
from anthill.host.decision_sources import (
    current_epochs,
    evidence_source,
    response_sources,
    source_is_current,
)
from anthill.host.history import delivered_messages, material_delivered
from anthill.reasoning.graph import EpistemicState
from anthill.evidence.references import ReferenceIssue, canonical_ref
from anthill.reasoning.records import Ref, Text

VERIFIER = "diagnosis.verifier"
GENERAL = "diagnosis.general"


def evaluations(tx, case_id):
    return tuple(
        event for event in tx.diagnosis_events(case_id) if event["kind"] == "independent_evaluation"
    )


def evaluation_for(tx, case_id, ref):
    return next((event for event in evaluations(tx, case_id) if event["ref"] == ref), None)


def resolve_target(tx, case_id, ref):
    """Match an exact existing Hypothesis/Claim snapshot. Bare references never bind."""
    identity, mark, version = ref.rpartition("@")
    if mark != "@" or not version.isascii() or not version.isdecimal():
        return None
    number = int(version)
    if number < 1 or str(number) != version:
        return None
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    if state.hypothesis_at(identity, number) is not None:
        return ref
    if state.claim_at(identity, number) is not None:
        return ref
    return None


def formal_request(tx, case_id, inbound):
    """Use original immutable parties and versioned targets, not free text."""
    if inbound is None:
        return None
    message = tx.message(case_id, inbound)
    parties = tx.instances(case_id)
    targets = tuple(ref for ref in message["references"] if resolve_target(tx, case_id, ref))
    if (
        message["primitive"] != "REQUEST"
        or not targets
        or parties[message["sender"]]["capability"] != GENERAL
        or parties[message["receiver"]]["capability"] != VERIFIER
    ):
        return None
    if not any(
        event["kind"] == "action"
        and event["name"] == "request"
        and event["outcome"] == "ACCEPTED"
        and event["actor"] == message["sender"]
        and event.get("request_id") == inbound
        for event in tx.diagnosis_events(case_id)
    ):
        raise ContractViolation("EVALUATION_REQUEST_PROVENANCE")
    return message, targets


def authentic_evaluation(tx, case_id, row, request, targets):
    """Confirm immutable execution provenance independently of caller-supplied references."""
    if row is None or row["request_id"] != request["message_id"]:
        return False
    evidence = IndependentEvaluation.model_validate(row["evaluation"])
    actor = row["actor"]
    producer = tx.instances(case_id).get(actor)
    return (
        producer is not None
        and producer["capability"] == VERIFIER
        and actor == request["receiver"]
        and actor != request["sender"]
        and evidence.target_ref in targets
        and any(
            event["kind"] == "action"
            and event["name"] == "evaluate_independently"
            and event["outcome"] == "EXECUTED"
            and event["actor"] == actor
            and event.get("result", {}).get("evaluation_ref") == row["ref"]
            for event in tx.diagnosis_events(case_id)
        )
    )


def record_evaluation(tx, case_id, actor, request_id, evaluation, *, resolve, topology_basis=dict):
    delivered_material = material_delivered(tx, case_id, actor)

    def bind_version(ref, field, version, kind):
        if ref != f"{canonical_ref(ref)}@{version}" or ref not in delivered_material:
            raise ContractViolation("EVALUATION_EVIDENCE_DENIED")

    from anthill.reasoning.provenance import structural_dependencies
    from anthill.reasoning.records import BoundRef
    from anthill.topology.versions import topology_version

    def freeze_basis(pins):
        closure = {}
        bind = None
        epochs = current_epochs(tx, case_id)
        if any(pin.startswith("claim:") for pin in pins):
            state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
            basis = topology_basis() if any(e.source.ref.startswith("topology:") for e in state.relations) else {}
            bind, _ = response_sources(
                tx, case_id, actor, epochs, state, bind_version,
                topology_version=lambda ref: topology_version(basis[ref]) if ref in basis else None,
            )
        for pin in pins:
            if not pin.startswith("claim:"):
                if not source_is_current(tx, case_id, pin):
                    raise ContractViolation("EVALUATION_EVIDENCE_DENIED")
                continue
            try:
                assert bind is not None
                decision = bind(pin, "references")
                sources = []
                for source in decision.sources:
                    if source.span is not None:
                        sources.append(source.span.span_id)
                    else:
                        row, _, _ = evidence_source(tx, case_id, source.evidence_id, epochs=epochs)
                        sources.append(f"{row.evidence_id}@{evidence_pin(row)}")
            except DomainError:
                raise ContractViolation("EVALUATION_EVIDENCE_DENIED") from None
            ref, version = pin.rsplit("@", 1)
            dependencies = structural_dependencies(state, BoundRef(ref=ref, version=int(version)))
            closure[pin] = {
                **({"structure": {p.ref: p.version for p in dependencies}} if dependencies else {}),
                "claims": [f"{claim.ref}@{claim.version}" for claim in decision.claims],
                "evidence": sources,
            }
        return closure

    role = tx.instances(case_id).get(actor)
    if (
        actor != VERIFIER or not role or role["capability"] != VERIFIER or role["status"] != "RUNNING"
        or tx.relations(case_id).get(request_id) != (GENERAL, actor)
        or tx.get(case_id).status != CaseStatus.RUNNING
        or (context := formal_request(tx, case_id, request_id)) is None
    ):
        raise ContractViolation("EVALUATION_REQUIRES_FORMAL_REQUEST")
    _, targets = context
    target = evaluation.target_ref
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    key = canonical_ref(target)
    subject = state.hypothesis(key) or state.claims.get(key)
    if target not in targets or subject is None or target != f"{key}@{subject.version}":
        raise ContractViolation("EVALUATION_TARGET_MISMATCH")
    if target not in dict(delivered_messages(tx, case_id, actor)).get(request_id, ()):
        raise ContractViolation("EVALUATION_REQUEST_NOT_DELIVERED")
    if resolve(tx, case_id, actor, target) != target:
        raise ContractViolation("EVALUATION_TARGET_MISMATCH")
    pins = [resolve(tx, case_id, actor, ref) for ref in evaluation.references]
    if len(set(pins)) != len(pins) or any(pin not in delivered_material for pin in pins):
        raise ContractViolation("EVALUATION_EVIDENCE_DENIED")
    claim_basis = freeze_basis(pins)
    ref = f"v:{token_urlsafe(9)}"
    tx.record(
        case_id,
        kind="independent_evaluation",
        ref=ref,
        actor=actor,
        request_id=request_id,
        claim_basis=claim_basis,
        evaluation=evaluation.model_copy(update={"references": pins}).model_dump(mode="json"),
    )
    return ref


class IndependentEvaluation(StrictModel):
    """An independent judgment. Identity, provenance and delivery are not model inputs."""

    target_ref: Ref = Field(
        description="One exact Hypothesis or Claim version_ref delivered in the verification REQUEST references."
    )
    coverage: Literal["FULL_MECHANISM", "PARTIAL"]
    verdict: Literal["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
    references: list[Ref]
    content: Text = Field(
        description="State the actual judgment, basis, counterevidence and limits. "
        "For PARTIAL, identify the specific proposition evaluated."
    )

    @model_validator(mode="after")
    def require_directional_basis(self):
        if self.verdict in {"SUPPORTED", "REFUTED"} and not self.references:
            raise ValueError("A directional evaluation requires lawful evidence.")
        if len(set(self.references)) != len(self.references):
            raise ValueError("Cite each reference only once.")
        return self


class EvaluateIndependently(StrictModel):
    request_id: Ref = Field(description="Exact open REQUEST ID delivered to you for this evaluation.")
    evaluation: IndependentEvaluation


def evaluation_delivered(tx, case_id, actor, ref):
    """Only a confirmed REPORT containing the exact visible pin can confer delivery."""
    row = evaluation_for(tx, case_id, ref)
    if row is None:
        return False
    for message_id, pins in delivered_messages(tx, case_id, actor):
        if ref not in pins:
            continue
        message = tx.message(case_id, message_id)
        if (
            message["primitive"] == "REPORT"
            and message["receiver"] == actor
            and tx.message(case_id, row["request_id"])["sender"] == actor
            and message["request_id"] == row["request_id"]
            and message["sender"] == row["actor"]
            and ref in message["references"]
        ):
            return True
    return False


def validate_report(tx, case_id, actor, inbound, pins):
    """Ordinary REPORTs need no evaluation; formal validation must provide every assigned target."""
    context = formal_request(tx, case_id, inbound)
    if context is None:
        if any(ref.startswith("v:") for ref in pins):
            raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
        return
    request, targets = context
    if tx.relations(case_id).get(inbound) != (request["sender"], actor):
        raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
    judged = set()
    for ref in pins:
        if not ref.startswith("v:"):
            continue
        row = evaluation_for(tx, case_id, ref)
        if (
            row is None
            or not authentic_evaluation(tx, case_id, row, request, targets)
            or row["actor"] != actor
        ):
            raise ContractViolation("REPORT_EVALUATION_PROVENANCE")
        judged.add(row["evaluation"]["target_ref"])
    if judged != set(targets):
        visible = set(dict(delivered_messages(tx, case_id, actor)).get(inbound, ()))
        # Do not reveal a target that the caller cited but this HVA did not receive.
        required = [target for target in dict.fromkeys(targets) if target in visible]
        missing = [target for target in required if target not in judged]
        withheld = not set(targets).issubset(visible)
        guidance = (
            "For each missing target, call evaluate_independently with this request_id and the exact "
            "target version if not already evaluated. Cite each matching evaluation_ref in REPORT "
            "references. Do not retry the same REPORT unchanged."
        )
        if withheld:
            guidance += " Ask the caller to clarify any target not delivered to you."
        raise ReferenceIssue(
            "REPORT", "EVALUATION_REQUIRED", "references", "", guidance=guidance,
            details={
                "message": "REPORT does not cite a valid independent evaluation for every requested target.",
                "required_targets": required,
                "evaluated_targets": [target for target in required if target in judged],
                "missing_targets": missing,
                **({"targets_withheld": True} if withheld else {}),
            },
        )


def current_evaluations(tx, case_id, actor, state, *, topology_version=lambda ref: None):
    """Classify applicability separately from delivery; a hidden counter can still block RCA."""
    active = {}
    for row in evaluations(tx, case_id):
        context = formal_request(tx, case_id, row["request_id"])
        if context is None or not authentic_evaluation(tx, case_id, row, *context):
            continue
        verdict = row["evaluation"]
        if row["actor"] == actor:
            continue
        closure = row.get("claim_basis", {})
        proofs = [closure.get(pin) for pin in verdict["references"] if pin.startswith("claim:")]
        if any(
            proof is None
            or any(topology_version(ref) != version for ref, version in proof.get("structure", {}).items())
            or any(
                (obj := state.claims.get(canonical_ref(pin))) is None
                or f"{obj.ref}@{obj.version}" != pin
                for pin in proof["claims"]
            )
            for proof in proofs
        ):
            continue
        sources = tuple(
            dict.fromkeys(
                source
                for pin in verdict["references"]
                for source in (closure[pin]["evidence"] if pin.startswith("claim:") else (pin,))
            )
        )
        if any(not source_is_current(tx, case_id, pin) for pin in sources):
            continue
        active[row["ref"]] = {**verdict, "source_pins": sources}
    return active


def require_selected_evaluations(target, refs, field, *, current, delivered):
    for i, ref in enumerate(refs):
        if ref not in delivered:
            raise ReferenceIssue(
                "RCA", "EVALUATION_NOT_CITED_OR_DELIVERED", f"{field}[{i}]", "",
                guidance="Use an applicable independent evaluation delivered through REPORT.",
            )
        if current[ref]["target_ref"] != target:
            raise ReferenceIssue(
                "RCA", "EVALUATION_TARGET_MISMATCH", f"{field}[{i}]", "",
                guidance="Cite an evaluation for the selected exact mechanism version.",
            )
    candidates = [current[ref] for ref in refs]
    if any(
        item["target_ref"] == target and item["verdict"] == "REFUTED" for item in current.values()
    ):
        raise ContractViolation("RCA_CONTESTED_MECHANISM")
    if not candidates or any(
        not item["source_pins"]
        or item["coverage"] != "FULL_MECHANISM"
        or item["verdict"] != "SUPPORTED"
        for item in candidates
    ):
        raise ContractViolation("RCA_INDEPENDENT_HVA_EVALUATION_REQUIRED")
