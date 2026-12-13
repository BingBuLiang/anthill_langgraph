"""Check either an explicitly delivered version or an unambiguous current binding."""

from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from anthill.contracts.cognition import BoundRef, ClaimEvaluation, Relation
from anthill.evidence.references import ReferenceIssue

if TYPE_CHECKING:
    from anthill.communication.messages import VerificationTargetBinding
    from anthill.reasoning.epistemic_state import EpistemicState, HypothesisSnapshot


def bind_delivered_version(
    ref: str, field: str, *, current: int | str,
    delivered: dict[str, set[int | str]], request: dict[str, set[int | str]],
    kind: str,
) -> str:
    """Resolve a current object without replacing the Agent's delivered version."""
    canonical, marker, _ = ref.rpartition("@")
    if not marker:
        canonical = ref
    known = delivered.get(canonical, set())
    shown = request.get(canonical, set())
    guidance = (
        "Use the version_ref from the current Workbench or retrieve the canonical ref "
        "with look before retrying."
    )
    if marker:
        binding = {version for version in known if ref == f"{canonical}@{version}"}
    else:
        binding = shown or known
    if len(binding) > 1:
        raise ReferenceIssue(kind, "AMBIGUOUS", field, ref, guidance=guidance)
    if not binding:
        raise ReferenceIssue(kind, "NOT_DELIVERED", field, ref, guidance=guidance)
    if binding != {current}:
        raise ReferenceIssue(kind, "STALE", field, ref, guidance=guidance)
    return canonical


def canonical_ref(ref: str) -> str:
    return ref.rsplit("@", 1)[0]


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


def bind_hypothesis(
    ref: str, field: str, *, state: "EpistemicState",
    bind_version: Callable[[str, str, int, str], str],
) -> "HypothesisSnapshot":
    """Return the same snapshot that was checked against actual delivery."""
    row = state.hypothesis(canonical_ref(ref))
    if row is None:
        raise ReferenceIssue(
            "UNKNOWN_VERIFICATION" if field.startswith("target_hypotheses") else "UNKNOWN",
            "HYPOTHESIS", field, ref,
            guidance="Use a committed hypothesis from the current Workbench.",
        )
    bind_version(ref, field, row.snapshot_version, "HYPOTHESIS")
    return row


def note_claim_delivery(
    graph: dict, versions: dict[str, set[int | str]],
    bases: dict[tuple[str, int], list[tuple[BoundRef, ...]]],
) -> None:
    note_cognition_delivery(versions, graph)
    for node in graph.get("nodes", ()):
        if node.get("kind") != "claim":
            continue
        basis = bases.setdefault((node["ref"], node["version"]), [])
        for row in node.get("evaluations", ()):
            evidence = ClaimEvaluation.model_validate(row).basis
            if evidence not in basis:
                basis.append(evidence)
    for row in graph.get("relations", ()):
        relation = Relation.model_validate(row)
        key = (relation.target.ref, relation.target.version)
        if relation.target.version in versions.get(relation.target.ref, ()):
            basis = bases.setdefault(key, [])
            if (relation.source,) not in basis:
                basis.append((relation.source,))


def bind_assignment_hypothesis(
    ref: str, field: str, *, state: "EpistemicState", targets: tuple["VerificationTargetBinding", ...],
    bind_version: Callable[[str, str, int, str], str],
) -> str:
    """A new note does not supersede the specific mechanism delegated to the verifier."""
    identity = canonical_ref(ref)
    binding = next(
        (target for target in targets if target.hypothesis.ref == identity), None,
    )
    row = state.hypothesis(identity)
    guidance = (
        "Use the exact version_ref delivered to this assignment, or omit the association."
    )
    if binding is None or ref != f"{identity}@{binding.hypothesis.version}":
        raise ReferenceIssue("HYPOTHESIS", "OUTSIDE_SCOPE", field, "", guidance=guidance)
    if row is None or (
        row.mechanism_version != binding.mechanism_version
        or row.mechanism != binding.mechanism
        or set(row.fault_targets) != set(binding.fault_targets)
    ):
        raise ReferenceIssue(
            "HYPOTHESIS", "STALE", field, "",
            guidance="This assignment's bound mechanism is no longer applicable.",
        )
    return bind_version(ref, field, binding.hypothesis.version, "HYPOTHESIS")
