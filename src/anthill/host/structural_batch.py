"""Apply independent components without inferring unsupported structure."""

from collections.abc import Callable

from pydantic import JsonValue

from anthill.contracts.topology_update import StructuralAssertion
from anthill.topology.structural_assertions import independent_assertion_parts


def apply_assertion_parts(
    item: StructuralAssertion, index: int, *, evaluate: Callable[..., dict[str, JsonValue]],
) -> dict[str, JsonValue]:
    """Submit independent components only when the original assertion cannot be accepted."""
    original = evaluate(item, index)
    if original.get("outcome") not in {
        "AMBIGUOUS_SUBJECT", "INSUFFICIENT_BASIS", "INVALID_RELATION",
        "INVALID_ARGUMENTS", "UNSUPPORTED_REPRESENTATION",
    }:
        return original
    if original.get("code") == "STRUCTURAL_SUBJECT_UNRESOLVED" and original.get("field_path") == "subject":
        return original
    recovered = evaluate(item, index, component="ROUTE_PARTS") if (
        item.relation in {"default_route_next_hop", "default_route_via", "route_next_hop", "next_hop_is"}
        and (item.attributes or {}).keys() >= {"prefix", "next_hop"}
    ) else None
    if recovered and recovered.get("outcome") == "PARTIAL":
        # The report and address are preserved as observations. The
        # rejected cross-device ownership claim is not mutated.
        detail = ("Reuse the accepted observations; a RIB report and an interface address "
                  "do not establish a remote next-hop binding. Cite corroborating adjacency "
                  "in the same routing context, or leave ownership unresolved.")
        if any(part.get("fact") == "REMOTE_ADDRESS" and part.get("outcome") == "REJECTED"
               for part in recovered["parts"]):
            detail += " Cite the delivered remote interface address window for that separate fact."
        return {**original, **recovered, "detail": detail}
    parts, refs, changes = [], [], []
    for fact, projected in independent_assertion_parts(item):
        part = evaluate(projected, index, component=fact, interface_owner=(
            item.subject.strip().upper() if item.kind == "relation" else None
        ))
        outcome = part["outcome"]
        if outcome not in ("WRITTEN", "ALREADY_EXISTS"):
            parts.append({"fact": fact, "outcome": "REJECTED", "code": part["code"]})
            continue
        parts.append({"fact": fact, "outcome": outcome, **(
            {"basis_indices": part["basis_indices"]} if "basis_indices" in part else {}
        )})
        refs.extend(part.get("refs") or ())
        changes.extend(part.get("changes") or ())
    if not any(part["outcome"] != "REJECTED" for part in parts):
        return original
    return {**original, "outcome": "PARTIAL", "parts": parts,
            **({"refs": list(dict.fromkeys(refs))[:3]} if refs else {}),
            **({"changes": list(dict.fromkeys(changes))} if changes else {})}
