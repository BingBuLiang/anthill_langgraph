"""Case-local names for material. Naming never grants access or confirms delivery."""

import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from pydantic_core import to_json

if TYPE_CHECKING:
    from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

# Only typed reference slots cross the boundary. Never substitute within strings.
_FIELDS = frozenset("""
    evidence sources source_ref source_refs observation observation_id observations observation_ids observation_refs
    capture_ref source_captures evidence_id evidence_ref evidence_refs span_ref span_refs
    basis basis_refs grounds keep_refs reference_cues supporting_evidence_refs
    receipt_id window_source_refs
""".split())
_DISPLAY = _FIELDS | {"ref", "refs", "version", "material_ref", "material_refs", "domain", "subject_key"}
_FEEDBACK = _DISPLAY | {"reference", "invalid_refs"}
_OPAQUE = {"fact", "attributes", "identity", "scope", "configuration", "metadata"}
_SHORT = re.compile(r"[Ee]([0-9]+)")
_LONG = re.compile(r"(?:ev|obs|span|receipt):[A-Za-z0-9_./:@-]+")
_HINTS = {"source_ref", "evidence_ref", "evidence_id", "span_ref", "observation_id", "observation", "observations", "observation_ids"}


def short_name(value: str) -> str | None:
    if match := _SHORT.fullmatch(value.strip()):
        return "E" + (match[1].lstrip("0") or "0")
    return None


def map_material_refs(value, transform, *, fields=_FIELDS, key=""):
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if (k in _OPAQUE or k == "properties" and not ("supports" in value and "type" in value)
                    or k == "value" and "basis" in value):
                result[k] = v
            elif k == "value" and key == "detail" and fields is _FEEDBACK and isinstance(v, str):
                result[k] = transform(k, v)
            elif k == "source" and ("quote" in value or key == "relations") and isinstance(v, str):
                result[k] = transform(k, v)
            elif key == "locations" and k == "references":
                # Result location citations are typed material slots. Communication
                # references elsewhere preserve their own exact domain contract.
                result[k] = map_material_refs(v, transform, fields=fields | {k}, key=k)
            elif k == "ref" and value.get("kind") == "observation" and isinstance(v, str):
                result[k] = transform(k, v)
            else:
                result[k] = map_material_refs(v, transform, fields=fields, key=k)
        return result
    if isinstance(value, list):
        return [map_material_refs(item, transform, fields=fields, key=key) for item in value]
    if isinstance(value, str) and key in {"domain", "subject_key"} and key in fields:
        # A CLI domain embeds its observation identity after the device.
        if match := re.fullmatch(r"(cli:[^:]+:)(obs:[A-Za-z0-9_-]+|E[0-9]+)", value):
            return match[1] + transform(key, match[2])
    if isinstance(value, str) and key in fields:
        return transform(key, value)
    return value


def restore_material_ids(payload: dict, index: Mapping[str, str]) -> dict:
    """For offline audits, compare the SDK projection against canonical receipts."""
    return map_material_refs(payload, lambda _, ref: index.get(ref, ref), fields=_FEEDBACK)


class CaseReferences:
    def __init__(self, case_id: str, store: "SQLiteDomainStore | None"):
        self.case_id = case_id
        self.store = store
        self._names: dict[str, str] = {}
        self._originals: dict[str, str] = {}
        self._loaded = store is None

    def _allocate(self, refs: dict[str, None], *, preview: bool) -> dict[str, str]:
        if not self._loaded and self.store is not None:
            with self.store.transaction(write=False) as tx:
                self._originals = tx.material_index(self.case_id)
            self._names = {ref: name for name, ref in self._originals.items()}
            self._loaded = True
        missing = [ref for ref in refs if ref not in self._names]
        if not missing:
            return self._names
        if preview or self.store is None:
            names = {ref: f"E{i}" for i, ref in enumerate(missing, len(self._names) + 1)}
            if preview:
                return self._names | names
        else:
            with self.store.transaction() as tx:
                names = tx.material_names(self.case_id, missing)
        self._names.update(names)
        self._originals.update((name, ref) for ref, name in names.items())
        return self._names

    def shorten(self, messages: list[dict], *, preview: bool) -> tuple[list[dict], dict[str, str]]:
        """Shorten typed slots only. Assistant history and raw CLI stay verbatim."""
        refs = {}
        bodies = {}

        def collect(key, value):
            if _LONG.fullmatch(value):
                refs[value] = None
            return value

        for index, row in enumerate(messages):
            if row["role"] not in ("user", "tool"):
                continue
            try:
                body = json.loads(row["content"])
            except (TypeError, ValueError):
                continue
            map_material_refs(body, collect, fields=_DISPLAY)
            bodies[index] = body
        names = self._allocate(refs, preview=preview)
        candidates = {}
        projected = list(messages)

        def shorten(key, value):
            name = names.get(value)
            if name and key in _HINTS:
                candidates[name] = key
            return name or value

        for index, body in bodies.items():
            short = map_material_refs(body, shorten, fields=_FEEDBACK)
            if short != body:
                projected[index] = {**messages[index], "content": to_json(short).decode()}

        return projected, candidates

    def history_arguments(self, arguments: dict) -> dict:
        """Match past tool calls to selectors without changing the recorded call."""
        return map_material_refs(arguments, lambda _, ref: self._originals.get(short_name(ref) or "", ref))

    def preview(self, messages: list[dict]) -> list[dict]:
        """Size an unsent workbench without reserving any names."""
        return self.shorten(messages, preview=True)[0]

    @property
    def index(self) -> Mapping[str, str]:
        """A read-only view of allocated names, never an authorization or delivery receipt."""
        return MappingProxyType(self._originals)


def material_ranges(payload: dict) -> list[dict]:
    """Enumerate resident bytes with their observation and stream coordinates."""
    def _pick(row, *keys):
        return {key: row[key] for key in keys if row.get(key) is not None}

    view = payload.get("context_pack", payload.get("context", payload))
    return [
        {
            **_pick(item, "ref", "device", "operation", "command", "epoch_match"),
            **_pick(data, "captured_bytes", "capture_complete", "truncated"),
            "stream": name,
            **part,
        }
        for item in view.get("materials", ())
        for name, data in item.get("streams", {"stdout": item}).items()
        for part in data.get("ranges", ())
    ]
