"""Bind CLI reads to delivered current or assigned versions without asserting support."""

from collections.abc import Callable, Collection

from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.host.history import VERIFIER, assigned_hypotheses, material_delivered
from anthill.reasoning.graph import load_task_graph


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
                "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, ref,
                guidance="Use a hypothesis available to this role or omit the association.",
            )
        if ref != identity:
            stamp = ref.rpartition("@")[2]
            if not stamp.isascii() or not stamp.isdecimal() or stamp.startswith("0"):
                raise ReferenceIssue(
                    "HYPOTHESIS", "WRONG_TYPE", field, ref,
                    guidance="Use the exact delivered version_ref with a positive snapshot version.",
                )
            if bind_version is None:
                raise ReferenceIssue(
                    "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, ref,
                    guidance="This read has no authority to associate a versioned hypothesis.",
                )
        if bind_version is not None:
            identity = bind_version(ref, field)
        accepted.append(identity)
    return tuple(dict.fromkeys(accepted))


def associate_read(tx, case_id, actor, proposal, capability, binding):
    state = load_task_graph(tx, case_id, actor)
    delivered = material_delivered(tx, case_id, actor)
    if state is None:
        pins = set()
    elif capability == VERIFIER:
        pins = {pin for pin in assigned_hypotheses(tx, case_id, actor)
                if pin in delivered and state.pinned_hypothesis(pin)}
    else:
        pins = {f"{ref}@{state.hypothesis(ref).version}" for ref in state.hypothesis_refs} & delivered
    authorized = {canonical_ref(pin) for pin in pins}

    def bind(ref, field):
        if ref in pins:
            return ref
        matches = [pin for pin in pins if canonical_ref(pin) == canonical_ref(ref)]
        # A bare identity cannot choose between an older assignment and a newer graph head.
        if ("@" in ref or len(matches) != 1
                or matches[0] != f"{ref}@{state.hypothesis(ref).version}"):
            raise ReferenceIssue(
                "READ_HYPOTHESIS", "VERSION_UNAVAILABLE", field, ref,
                guidance="Use the exact delivered hypothesis version or omit hypothesis_refs.",
                details={"current_ref": matches[0]} if len(matches) == 1 else None,
            )
        return matches[0]

    bound = bind_read_hypotheses(proposal.hypothesis_refs, authorized, bind)
    if capability == VERIFIER and not bound and binding:
        hypothesis = tx.message(case_id, binding).get("hypothesis")
        if hypothesis in pins:
            bound = (hypothesis,)

    def attribute(fresh, observation_id):
        if capability == VERIFIER:
            current = assigned_hypotheses(fresh, case_id, actor).issuperset(bound)
        else:
            latest = load_task_graph(fresh, case_id, actor)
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
