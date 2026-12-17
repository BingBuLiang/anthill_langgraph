"""Allow a fixed release artifact to identify a parser, never devices or operations."""

import ast
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re

from anthill.network.vrp_topology import PLATFORM

SOURCE_FILE = "server_clean_c.py"
INDEX_SHA256 = "d5a4a78e93e70ae272e95e61676cb469ffb2ea19184c6d6578ad8ae20e437f93"
FIELD = "DEVICE_VENDOR_MAP"
# This hash attests source bytes, not an individual case, answer, device, or command.
SOURCE_SHA256 = "9dce7e973edfedfeb0560a0b3e5ba4f81f1769e87f6d86bc35a0a3c2caedec60"
MAX_SOURCE_BYTES = 256 * 1024


@dataclass(frozen=True)
class PlatformBinding:
    per_device: dict[str, str]
    status: str
    source_digest: str | None = None

    def provenance(self) -> dict:
        return {"status": self.status, "artifact_sha256": self.source_digest,
                "attested_devices": len(self.per_device), "purpose": "OBSERVATION_PARSER_ONLY"}


def _known_vendors(data: bytes) -> dict[str, str]:
    # Never execute/import this file. Decode only literal string keys and values, preserving
    # duplicate keys for rejection rather than silently letting a later entry win.
    tree = ast.parse(data.decode("utf-8-sig"))
    fields = [stmt.value for stmt in tree.body if isinstance(stmt, ast.Assign)
              and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
              and stmt.targets[0].id == FIELD]
    if len(fields) != 1 or not isinstance(fields[0], ast.Dict):
        raise ValueError("expected one top-level literal vendor map")
    result = {}
    for key, value in zip(fields[0].keys, fields[0].values, strict=True):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)
                and re.fullmatch(r"[A-Za-z0-9_-]+", key.value)
                and isinstance(value, ast.Constant) and isinstance(value.value, str)):
            raise ValueError("nonliteral vendor entry")
        device = key.value.upper()
        if device in result:
            raise ValueError("ambiguous case-insensitive vendor identity")
        result[device] = value.value
    return result


def bind_public_platforms(index: Path, catalog, *, index_digest: str) -> PlatformBinding:
    """Unknown/missing/altered metadata leaves all reads on the existing generic path."""
    if index.name != "index.json" or index.parent.name != "public":
        return PlatformBinding({}, "UNRECOGNIZED_LAYOUT")
    source = index.parent.parent / SOURCE_FILE
    try:
        if source.is_symlink() or source.is_junction() or source.resolve().parent != index.parent.parent:
            return PlatformBinding({}, "UNTRUSTED_SOURCE_PATH")
        if not source.is_file():
            return PlatformBinding({}, "SOURCE_UNAVAILABLE")
        with source.open("rb") as f:
            data = f.read(MAX_SOURCE_BYTES + 1)
    except (OSError, RuntimeError):
        return PlatformBinding({}, "SOURCE_UNAVAILABLE")
    digest = sha256(data).hexdigest()
    if len(data) > MAX_SOURCE_BYTES or digest != SOURCE_SHA256:
        return PlatformBinding({}, "SOURCE_NOT_ATTESTED", digest if len(data) <= MAX_SOURCE_BYTES else None)
    # A genuine, hash-pinned metadata file copied beside an unrelated index is not authority.
    if index_digest != INDEX_SHA256:
        return PlatformBinding({}, "INDEX_NOT_ATTESTED", digest)
    try:
        mapping = _known_vendors(data)
    except (ValueError, UnicodeError, SyntaxError):
        return PlatformBinding({}, "INVALID_VENDOR_MAP", digest)
    supported = {device: PLATFORM for device in catalog if mapping.get(device) == "huawei"}
    return PlatformBinding(supported, "ATTESTED", digest)
