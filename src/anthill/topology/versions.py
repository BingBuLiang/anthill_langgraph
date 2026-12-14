"""Internal delivery pins, distinct from readable graph IDs."""
from hashlib import sha256
from json import dumps, loads
from urllib.parse import quote
from pydantic_core import to_json


def topology_version(basis: object) -> str:
    return sha256(dumps(loads(to_json(basis)), sort_keys=True).encode()).hexdigest()


def topology_ref(ref: str) -> bool:
    return ref.startswith(("topology:node:", "topology:edge:"))


def entity_ref(kind, name):
    return f"topology:{kind}:{quote(name, safe='')}"


def topology_rows(view):
    for kind in ("node", "edge"):
        for row in view.get(kind + "s", ()):
            if row.get("supports"):
                yield entity_ref(kind, row["id"])
