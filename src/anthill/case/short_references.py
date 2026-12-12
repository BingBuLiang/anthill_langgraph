"""Case-local names for material. Naming never grants access or confirms delivery."""

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic_core import to_json

if TYPE_CHECKING:
    from anthill.case.sqlite_store import SQLiteDomainStore

# Only typed reference slots cross the boundary. Never substitute within strings.
_FIELDS = frozenset("""
    evidence source_ref source_refs observation_id observation_ids observation_refs
    capture_ref source_captures evidence_id evidence_ref evidence_refs span_ref span_refs
    basis basis_refs grounds keep_refs reference_cues supporting_evidence_refs
    anchor_evidence_ref receipt_id window_source_refs
""".split())
_DISPLAY = _FIELDS | {"ref", "refs", "version", "material_ref", "material_refs", "domain", "subject_key"}
_FEEDBACK = _DISPLAY | {"reference", "invalid_refs"}
_OPAQUE = {"fact", "attributes", "identity", "scope", "configuration", "metadata"}
_SHORT = re.compile(r"[Ee]([0-9]+)")
_LONG = re.compile(r"(?:ev|obs|span|receipt|cli-topology-v1):[A-Za-z0-9_./:@-]+")
_HINTS = {"source_ref", "evidence_ref", "evidence_id", "span_ref", "observation_id"}


def _short_name(value: str) -> str | None:
    if match := _SHORT.fullmatch(value.strip()):
        return "E" + (match[1].lstrip("0") or "0")
    return None


def _visit(value, fields, transform, key=""):
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if k in _OPAQUE:
                result[k] = v
            elif k == "value" and key == "detail" and fields is _FEEDBACK and isinstance(v, str):
                result[k] = transform(k, v)
            elif k == "source" and "quote" in value and isinstance(v, str):
                result[k] = transform(k, v)
            elif k == "ref" and value.get("kind") == "observation" and isinstance(v, str):
                result[k] = transform(k, v)
            else:
                result[k] = _visit(v, fields, transform, k)
        return result
    if isinstance(value, list):
        return [_visit(item, fields, transform, key) for item in value]
    if isinstance(value, str) and key in {"domain", "subject_key"} and key in fields:
        # A CLI domain embeds its observation identity after the device.
        if match := re.fullmatch(r"(cli:[^:]+:)(obs:[A-Za-z0-9_-]+|E[0-9]+)", value):
            return match[1] + transform(key, match[2])
    if isinstance(value, str) and key in fields:
        return transform(key, value)
    return value


def restore_material_ids(payload: dict, index: dict[str, str]) -> dict:
    """For offline audits, compare the SDK projection against canonical receipts."""
    return _visit(payload, _FEEDBACK, lambda _, ref: index.get(ref, ref))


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

    def _project(self, messages: list[dict], *, preview: bool) -> tuple[list[dict], dict[str, str]]:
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
            _visit(body, _DISPLAY, collect)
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
            short = _visit(body, _FEEDBACK, shorten)
            if short != body:
                projected[index] = {**messages[index], "content": to_json(short).decode()}

        return projected, candidates

    def history_arguments(self, arguments: dict) -> dict:
        """Match past tool calls to selectors without changing the recorded call."""
        return _visit(arguments, _FIELDS, lambda _, ref: self._originals.get(_short_name(ref) or "", ref))

    def preview(self, messages: list[dict]) -> list[dict]:
        """Size an unsent workbench without reserving any names."""
        return self._project(messages, preview=True)[0]

    def project(self, messages: list[dict]) -> tuple[list[dict], Callable[[dict], dict]]:
        projected, candidates = self._project(messages, preview=False)
        # Prefer the latest workbench. Never look up a description outside it.
        from anthill.diagnosis.agents.workbench import material_ranges

        descriptions = {}
        if projected and projected[-1].get("role") == "user":
            try:
                current = json.loads(projected[-1]["content"])
            except (TypeError, ValueError):
                current = None
            if isinstance(current, dict):
                for row in material_ranges(current):
                    label = " · ".join(str(v) for v in (row.get("device"), row.get("command") or row.get("operation")) if v)
                    for field in ("evidence_ref", "source_ref", "ref"):
                        if (ref := row.get(field)) in self._originals:
                            candidates[ref] = field
                            if label:
                                descriptions[ref] = label[:120]

        def resolve(arguments: dict) -> dict:
            def expand(key, value):
                name = _short_name(value)
                if not name:
                    return value
                if name in self._originals:
                    return self._originals[name]
                from anthill.diagnosis.agents.native_tools import tool_failure

                # Suggestions come only from this authorized request, never a Case search.
                preferred = "ref" if key in {"observation_ids", "reference_cues", "source"} else "evidence_ref"
                options = sorted(candidates, key=lambda ref: (
                    ref not in descriptions, candidates[ref] != preferred, candidates[ref] != key,
                ))[:4]
                hint = " Check visible references: " + ", ".join(options) + "." if options else ""
                failure = tool_failure(
                    "REFERENCE_NOT_FOUND", key, f"Unknown material reference {name[:24]}." + hint,
                    stage="TOOL_ARGUMENT_VALIDATION",
                )
                failure.detail[0].update(submitted=name[:24], candidates=[
                    {"ref": option, "field": candidates[option],
                     **({"description": descriptions[option]} if option in descriptions else {})}
                    for option in options
                ])
                raise failure

            return _visit(arguments, _FIELDS, expand)

        return projected, resolve
