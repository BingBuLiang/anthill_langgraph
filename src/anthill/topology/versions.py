"""Stable topology versions and their delivery records."""

from collections.abc import Mapping
from hashlib import sha256
from json import dumps, loads

from pydantic_core import to_json


def topology_version(basis: object) -> str:
    return sha256(dumps(loads(to_json(basis)), sort_keys=True).encode()).hexdigest()


def topology_rows(view: dict):
    rows = (*view.get("nodes", ()), *view.get("edges", ()), *view.get("references", ()), *view.get("devices", ()), view.get("node"))
    return (row for row in rows if isinstance(row, dict))


def present_topology_versions(view: dict, basis: Mapping[str, dict]) -> dict:
    for row in topology_rows(view):
        if (ref := row.get("id")) in basis:
            row["version_ref"] = f"{ref}@{topology_version(basis[ref])}"
    return view


def topology_ref(ref: str) -> bool:
    return ref.startswith(("topology:node:", "topology:edge:"))


def project_topology_material(view: dict, *, compact: bool = True) -> None:
    """Expose delivered topology versions and capture locators, without source fact IDs."""
    def bounded_support(source: dict, *, keep_refs: bool = False) -> dict:
        result = {"origin": source["origin"]}
        if keep_refs and "refs" in source:
            result["refs"] = [ref for ref in source["refs"] if not ref.startswith(("cli-topology-v1:", "span:", "receipt:"))]
        return result

    rows = (*view.get("nodes", ()), *view.get("edges", ()), view.get("node"))
    for row in rows:
        if not isinstance(row, dict):
            continue
        sources = row.pop("sources", ()) if compact else row.get("sources", ())
        if row.get("open_semantics") is not None:
            row["direction"] = "DIRECTED"
            row["relationship_guarantee"] = "OPEN_ASSOCIATION"
        else:
            row.pop("open_semantics", None)
        # Detailed query projection keeps the established ref fields. The new
        # private producer never leaves the Host.
        keep_refs = not compact or view.get("mode") == "FIND_ADDRESS"
        attributes = (row.get("attribute_sources", {}) if keep_refs
                      else row.pop("attribute_sources", {}))
        if keep_refs:
            for name, entries in attributes.items():
                attributes[name] = [bounded_support(source, keep_refs=True) for source in entries]
        if not compact and "sources" in row:
            row["sources"] = [
                bounded_support(source, keep_refs=True) if "refs" in source else {
                    **source, "material_refs": [ref for ref in source.get("material_refs", ())
                                                 if not ref.startswith(("cli-topology-v1:", "span:", "receipt:"))],
                }
                for source in sources
            ]
        open_support = {
            name: [bounded_support(source) for source in entries]
            for name, entries in attributes.items() if name.startswith("open:")
        }
        if open_support:
            row["open_attribute_support"] = open_support
        if compact or row.get("open_semantics") is not None or open_support:
            proposed = sorted(name for name, entries in attributes.items()
                              if any(source.get("origin") == "AGENT_PROPOSED" for source in entries))
            if proposed:
                row["agent_proposed_attributes"] = proposed
            origins = sorted({source["origin"] for source in sources if "origin" in source})
            if origins:
                row["source_origins"] = origins
            captures = sorted({ref for source in sources for ref in source.get("observation_refs", ())})
            if captures:
                row["source_captures"] = captures
        if any("UNQUALIFIED_IDENTITY_CONFLICT" in source.get("reasons", ()) for source in sources):
            row["source_limits"] = ["UNQUALIFIED_IDENTITY_CONFLICT"]
