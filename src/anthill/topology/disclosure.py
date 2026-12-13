"""Pin disclosed structural facts to their original support, never to a later graph view."""

from collections.abc import Callable, Mapping

from anthill.contracts.errors import PermissionDenied
from anthill.topology.query import original_report_proof
from anthill.topology.versions import topology_version


def _contains(new: object, old: object) -> bool:
    # Additive, still-authorized graph members do not revoke old facts.
    if isinstance(old, dict):
        return isinstance(new, dict) and all(
            key in new and _contains(new[key], value) for key, value in old.items()
        )
    if isinstance(old, (list, tuple)):
        return isinstance(new, (list, tuple)) and all(
            any(_contains(candidate, value) for candidate in new) for value in old
        )
    return new == old


def bind_initial_topology(
    topology: Mapping[str, list[dict]], basis: Mapping[str, dict], bind_source: Callable[[str], bool],
) -> tuple[dict[str, dict], set[str]]:
    selected = {}
    report_only = set()
    for key, disclosed_rows in topology.items():
        row = basis.get(key)
        if row is None:
            raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
        # Trust the actual Host version at the disclosure boundary. Do not
        # look up today's version when replaying an older assistant turn.
        for disclosed in disclosed_rows:
            if (
                ("version_ref" in disclosed
                 and disclosed["version_ref"] != f"{key}@{topology_version(row)}")
                or any(name in disclosed and name in row and not _contains(row[name], disclosed[name])
                       for name in (
                           "object", "source_object", "target_object", "reported_target",
                           "binding_refs", "resolves", "attributes", "attribute_sources",
                       ))
            ):
                raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
        # Independently bind each known historical source. Only cells
        # supported by those proofs may differ from today's Workbench.
        # If the provenance cannot be checked independently, retain the
        # exact source/value proof in the live check, not merely the ID.
        if row.get("resolution") == "UNRESOLVED":
            report_only.add(key)
            row = original_report_proof(row)
        for binding in row.get("binding_refs", ()):
            if binding not in basis:
                raise PermissionDenied("SCOPING_HISTORY_SOURCE_UNAUTHORIZED")
        attr_sources = row.get("attribute_sources", {})
        fixed = {}
        versioned = set()
        def bind_support(support: list[dict]) -> bool:
            refs = [
                ref for source in support
                for ref in (*source["refs"], *(source.get("validation") or {}).get("locators", ()))
            ]
            bound = [bind_source(ref) for ref in refs]
            return bool(bound) and all(bound)

        for name, support in attr_sources.items():
            if bind_support(support):
                versioned.add(name)
            else:
                fixed[name] = support

        attributes = {}
        for name, value in row.get("attributes", {}).items():
            if name in versioned:
                continue
            attributes[name] = value
        selected[key] = {
            **{name: value for name, value in row.items() if name not in (
                "attribute_sources", "attributes",
            )},
            **({"attribute_sources": fixed} if fixed else {}),
            **({"attributes": attributes} if "attributes" in row else {}),
        }
    return selected, report_only


def initial_topology_matches(
    selected: Mapping[str, dict], report_only: set[str], live_basis: Mapping[str, dict],
) -> bool:
    return all(
        key in live_basis and _contains(
            original_report_proof(live_basis[key]) if key in report_only else live_basis[key],
            row,
        ) for key, row in selected.items()
    )
