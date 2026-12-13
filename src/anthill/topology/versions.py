"""Stable topology versions and their delivery records."""

from collections.abc import Mapping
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
