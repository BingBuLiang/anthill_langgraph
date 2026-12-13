"""Check either an explicitly delivered version or an unambiguous current binding."""

from anthill.evidence.references import ReferenceIssue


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
