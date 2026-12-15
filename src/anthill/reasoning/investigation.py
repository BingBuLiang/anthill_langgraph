"""Bind CLI reads to delivered, current hypotheses without asserting support."""

from collections.abc import Callable, Collection

from anthill.communication.messages import VERIFIER, assigned_targets
from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.host.history import material_delivered
from anthill.reasoning.graph import EpistemicState


def bind_read_hypotheses(
    refs: tuple[str, ...],
    authorized: Collection[str],
    bind_version: Callable[[str, str], str] | None,
) -> tuple[str, ...]:
    """Validate each association without changing the native proposal."""
    accepted = []
    for i, ref in enumerate(refs):
        field = f"hypothesis_refs[{i}]"
        identity = canonical_ref(ref)
        if identity not in authorized:
            raise ReferenceIssue(
                "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                guidance="Use a hypothesis available to this role or omit the association.",
            )
        if ref != identity:
            stamp = ref.rpartition("@")[2]
            if not stamp.isascii() or not stamp.isdecimal() or stamp.startswith("0"):
                raise ReferenceIssue(
                    "HYPOTHESIS", "WRONG_TYPE", field, "",
                    guidance="Use the exact delivered version_ref with a positive snapshot version.",
                )
            if bind_version is None:
                raise ReferenceIssue(
                    "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                    guidance="This read has no authority to associate a versioned hypothesis.",
                )
            identity = bind_version(ref, field)
        accepted.append(identity)
    return tuple(dict.fromkeys(accepted))


def associate_read(tx, case_id, actor, proposal, capability, binding):
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    delivered = material_delivered(tx, case_id, actor)
    assigned = assigned_targets(tx, case_id, actor)
    hypotheses = {
        ref: f"{ref}@{hyp.version}" for ref in state.hypothesis_refs
        if (hyp := state.hypothesis(ref)) is not None
    }
    current_refs = {key: pin for key, pin in hypotheses.items()
                    if pin in delivered and (actor != VERIFIER or pin in assigned)}

    def bind(ref, _field):
        if ref not in current_refs.values():
            raise ContractViolation("READ_HYPOTHESIS_VERSION_UNAVAILABLE")
        return ref

    bound = bind_read_hypotheses(proposal.hypothesis_refs, current_refs, bind)
    bound = tuple(current_refs.get(ref, ref) for ref in bound)
    if capability == VERIFIER and not bound and binding:
        targets = tx.message(case_id, binding).get("targets", ())
        if len(targets) == 1 and targets[0] in current_refs.values():
            bound = (targets[0],)  # Association only; this creates no support or verification.

    def attribute(fresh, observation_id):
        latest = EpistemicState.from_events(case_id, fresh.diagnosis_events(case_id))
        current = all(
            (hyp := latest.hypothesis(ref.partition("@")[0])) is not None
            and hyp.version == int(ref.rpartition("@")[2])
            for ref in bound
        )
        if bound:
            fresh.record(case_id, kind="read_attribution", actor=actor,
                         observation_id=observation_id,
                         hypothesis_refs=list(bound) if current else [],
                         source_context_changed=not current)
        return current
    return attribute
