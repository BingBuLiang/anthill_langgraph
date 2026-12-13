"""Stable topology versions and their delivery records."""

from collections.abc import Iterable, Mapping
from hashlib import sha256
from json import dumps, loads

from pydantic_core import to_json


def topology_version(basis: object) -> str:
    return sha256(dumps(loads(to_json(basis)), sort_keys=True).encode()).hexdigest()


def _topology_rows(view: dict):
    rows = (*view.get("nodes", ()), *view.get("edges", ()), view.get("node"))
    return (row for row in rows if isinstance(row, dict))


def present_topology_versions(view: dict, basis: Mapping[str, dict]) -> dict:
    for row in _topology_rows(view):
        if (ref := row["id"]) in basis:
            row["version_ref"] = f"{ref}@{topology_version(basis[ref])}"
    return view


def note_topology_delivery(versions: dict[str, set[int | str]], view: dict) -> None:
    for row in _topology_rows(view):
        if binding := row.get("version_ref"):
            ref, stamp = binding.rsplit("@", 1)
            versions.setdefault(ref, set()).add(stamp)


def topology_ref(ref: str) -> bool:
    return ref.startswith(("topology:node:", "topology:edge:"))


def project_topology_material(view: dict, *, compact: bool = True) -> None:
    """Expose delivered topology versions and capture locators, without source fact IDs."""
    def bounded_support(source: dict, *, keep_refs: bool = False) -> dict:
        result = {"origin": source["origin"]}
        if keep_refs and "refs" in source:
            result["refs"] = source["refs"]
        if scoped := source.get("validation"):
            result["validation"] = {"rule": scoped["rule"], "fields": scoped["fields"]}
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
        # private producer and exact validation locators never leave the Host.
        keep_refs = not compact or view.get("mode") == "FIND_ADDRESS"
        attributes = (row.get("attribute_sources", {}) if keep_refs
                      else row.pop("attribute_sources", {}))
        if keep_refs:
            for name, entries in attributes.items():
                attributes[name] = [bounded_support(source, keep_refs=True) for source in entries]
        if not compact and "sources" in row:
            row["sources"] = [
                (bounded_support(source, keep_refs=True) if "refs" in source else {
                    **source, "material_refs": [ref for ref in source["material_refs"]
                                                 if not ref.startswith("cli-topology-v1:")],
                }) if source.get("validation") or source.get("producer") or source.get("validation_rule")
                else source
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
        scoped = [
            {"origin": source["origin"], "rule": source["validation_rule"],
             "fields": source["validated_fields"]}
            for source in sources if source.get("validation_rule")
        ]
        if scoped:
            row["source_validation"] = scoped
        if any("UNQUALIFIED_IDENTITY_CONFLICT" in source.get("reasons", ()) for source in sources):
            row["source_limits"] = ["UNQUALIFIED_IDENTITY_CONFLICT"]


def delivered_topology_refs(view: dict, batch: Iterable[dict]) -> set[str]:
    """Record actual model-visible references, not the full topology pool."""
    topology_refs = {
        item["id"] for group in ("nodes", "edges")
        for item in view.get(group, ()) if "id" in item
    }
    for item in batch:
        for group in ("nodes", "edges", "devices"):
            topology_refs.update(
                row["id"] for row in item.get(group, ()) if "id" in row
            )
        for key in ("node", "edge"):
            row = item.get(key)
            if isinstance(row, dict) and "id" in row:
                topology_refs.add(row["id"])
    return topology_refs
