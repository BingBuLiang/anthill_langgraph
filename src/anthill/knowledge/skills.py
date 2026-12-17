r"""Declarative Skill Registry, secure loader, and bounded session knowledge manager (SDO-P2).

Design invariants:
- Knowledge Extension is orthogonal to Semantic Extension (`CapabilityRegistry`).
- Skills are declarative data only: they never grant CLI permissions, execute scripts,
  register capabilities or parsers, or alter Evidence or Claim evaluations.
- Progressive disclosure:
  - Stage K0: Global `SkillRegistry` metadata index (no body in model context).
  - Stage K1: Bounded `SkillCatalogEntry` list + `search()` catalog browse.
  - Stage K2: On-demand `SKILL.md` loading (`section=None`).
  - Stage K3: On-demand `references/<section>.md` loading (`section=<name>`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import (
    KnowledgeSlice,
    SkillCatalogEntry,
    SkillLoadFeedback,
)
from anthill.network.capabilities import CapabilityRegistry

MAX_SKILL_FILE_BYTES = 64_000
DEFAULT_MAX_CATALOG_ENTRIES: int | None = None
DEFAULT_MAX_SLICE_CHARS = 2400
DEFAULT_MAX_SKILL_CHARS = 4000
DEFAULT_MAX_TOTAL_KNOWLEDGE_CHARS = 6000
DEFAULT_MAX_LOAD_CALLS = 12

_SAFE_SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_SECTION_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SKILL_ROOT = Path(__file__).resolve().parent / "skills"


class SkillLoadError(ValueError):
    """Raised when a declarative Skill resource fails validation or security checks."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class SkillApplicability(StrictModel):
    vendor: str | None = None
    os_family: str | None = None
    os_versions: tuple[str, ...] = ()
    protocols: tuple[str, ...] = ()


class SkillMetadata(StrictModel):
    skill_id: str
    version: str
    kind: Literal["vendor", "diagnostic"]
    summary: str
    title: str = ""
    aliases: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    applicability: SkillApplicability = SkillApplicability()
    topics: tuple[str, ...] = ()
    related_capabilities: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    source_ref: str
    content_digest: str


@dataclass(frozen=True, slots=True)
class LoadedSkillDocument:
    metadata: SkillMetadata
    body: str
    reference_bodies: Mapping[str, tuple[str, str, str]]  # ref -> (source_ref, digest, body)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_frontmatter(raw_text: str, source_ref: str) -> tuple[dict[str, object], str]:
    """Parse strict, safe YAML-subset frontmatter without arbitrary object deserialization."""
    lines = raw_text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"{source_ref} missing opening '---'")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"{source_ref} missing closing '---'")

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).strip()
    data: dict[str, object] = {}
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line.startswith(" "):
            raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"unexpected indent in {source_ref}")
        if ":" not in line:
            raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"invalid line {line!r}")
        key, _, rest = line.partition(":")
        key = key.strip()
        val = rest.strip()
        if val and val != "[]":
            data[key] = _unquote(val)
            i += 1
            continue
        if val == "[]":
            data[key] = []
            i += 1
            continue

        # Nested list or 1-level dict
        i += 1
        items: list[str] = []
        mapping: dict[str, object] = {}
        mode: Literal["list", "dict", "unknown"] = "unknown"
        while i < len(fm_lines):
            sub = fm_lines[i]
            if not sub.strip() or sub.lstrip().startswith("#"):
                i += 1
                continue
            if not sub.startswith("  "):
                break
            stripped = sub.strip()
            if stripped.startswith("- "):
                if mode == "dict":
                    raise SkillLoadError("SKILL_INVALID_FRONTMATTER", "mixed dict/list")
                mode = "list"
                items.append(_unquote(stripped[2:].strip()))
                i += 1
            elif ":" in stripped:
                if mode == "list":
                    raise SkillLoadError("SKILL_INVALID_FRONTMATTER", "mixed list/dict")
                mode = "dict"
                sk, _, sv = stripped.partition(":")
                sk = sk.strip()
                sv = sv.strip()
                if sv == "[]":
                    mapping[sk] = []
                    i += 1
                elif sv:
                    mapping[sk] = _unquote(sv)
                    i += 1
                else:
                    # 2-level nested list inside dict (e.g. applicability.os_versions)
                    i += 1
                    sub_items: list[str] = []
                    while i < len(fm_lines):
                        sub2 = fm_lines[i]
                        if not sub2.strip():
                            i += 1
                            continue
                        if not sub2.startswith("    "):
                            break
                        s2 = sub2.strip()
                        if not s2.startswith("- "):
                            raise SkillLoadError(
                                "SKILL_INVALID_FRONTMATTER", f"expected list item: {s2!r}"
                            )
                        sub_items.append(_unquote(s2[2:].strip()))
                        i += 1
                    mapping[sk] = sub_items
            else:
                raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"invalid nested line {sub!r}")
        data[key] = mapping if mode == "dict" else items
    return data, body


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _read_confined_markdown(path: Path, root: Path) -> str:
    """Safely read a markdown file strictly confined within `root`."""
    if path.is_symlink():
        raise SkillLoadError("SKILL_SYMLINK_FORBIDDEN", f"symlink not allowed: {path}")
    resolved_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise SkillLoadError("SKILL_PATH_TRAVERSAL", f"path escapes skill root: {path}")
    if resolved.suffix.lower() != ".md":
        raise SkillLoadError("SKILL_UNSUPPORTED_FILETYPE", f"expected .md file: {path}")
    if not resolved.is_file():
        raise SkillLoadError("SKILL_NOT_FOUND", f"missing skill file: {path}")
    size = resolved.stat().st_size
    if size > MAX_SKILL_FILE_BYTES:
        raise SkillLoadError(
            "SKILL_FILE_TOO_LARGE",
            f"{path.name} ({size} bytes) exceeds limit {MAX_SKILL_FILE_BYTES}",
        )
    return resolved.read_text(encoding="utf-8")


class SkillRegistry:
    """Immutable Stage-K0 index and lazy/validated Stage-K2/K3 Skill store."""

    def __init__(self, documents: Mapping[str, LoadedSkillDocument]) -> None:
        self._documents = dict(documents)

    @classmethod
    def from_directory(
        cls, root: Path, *, only_subtrees: tuple[str, ...] | None = None,
    ) -> SkillRegistry:
        if not root.exists():
            return cls({})
        resolved_root = root.resolve()
        documents: dict[str, LoadedSkillDocument] = {}
        seen_paths: set[Path] = set()
        if only_subtrees is None:
            search_roots = (root,)
        else:
            if any(not re.fullmatch(r"[a-z][a-z0-9_-]*", x) for x in only_subtrees):
                raise ValueError("invalid skill subtree")
            search_roots = tuple(root / name for name in only_subtrees)
            if any(p.is_symlink() or p.is_junction() for p in search_roots):
                raise ValueError("linked skill subtree is not allowed")
        skill_files = (item for base in search_roots for item in base.rglob("SKILL.md"))
        for skill_file in sorted(skill_files):
            raw = _read_confined_markdown(skill_file, resolved_root)
            resolved_skill = skill_file.resolve()
            if resolved_skill in seen_paths:
                raise SkillLoadError("SKILL_CIRCULAR_REFERENCE", f"duplicate path {resolved_skill}")
            seen_paths.add(resolved_skill)

            rel_ref = resolved_skill.relative_to(resolved_root).as_posix()
            fm, body = _parse_frontmatter(raw, rel_ref)
            skill_id = str(fm.get("skill_id", "")).strip()
            version = str(fm.get("version", "")).strip()
            kind = str(fm.get("kind", "")).strip()
            summary = str(fm.get("summary", "")).strip()
            if not _SAFE_SKILL_ID.fullmatch(skill_id):
                raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"invalid skill_id {skill_id!r}")
            if not version or not summary or kind not in {"vendor", "diagnostic"}:
                raise SkillLoadError(
                    "SKILL_INVALID_FRONTMATTER",
                    f"{rel_ref} requires valid version, summary, and kind",
                )
            if skill_id in documents:
                raise SkillLoadError("SKILL_DUPLICATE_ID", f"duplicate skill_id {skill_id!r}")

            app_raw = fm.get("applicability") or {}
            if not isinstance(app_raw, dict):
                raise SkillLoadError("SKILL_INVALID_FRONTMATTER", "applicability must be a mapping")
            applicability = SkillApplicability(
                vendor=str(app_raw["vendor"]).strip() if app_raw.get("vendor") else None,
                os_family=str(app_raw["os_family"]).strip() if app_raw.get("os_family") else None,
                os_versions=tuple(str(v) for v in app_raw.get("os_versions", [])),
                protocols=tuple(str(p).lower() for p in app_raw.get("protocols", [])),
            )
            heading = re.search(r"^# (.+)$", body, re.MULTILINE)
            title = str(fm.get("title") or (heading[1] if heading else ""))
            aliases = tuple(str(alias) for alias in fm.get("aliases", ()))
            keywords = tuple(str(word) for word in fm.get("keywords", ()))
            topics = tuple(str(t).lower() for t in (fm.get("topics") or []))
            related_caps = tuple(str(c) for c in (fm.get("related_capabilities") or []))
            refs = tuple(str(r) for r in (fm.get("references") or []))

            ref_bodies: dict[str, tuple[str, str, str]] = {}
            skill_dir = resolved_skill.parent
            for ref in refs:
                if not _SAFE_SECTION_ID.fullmatch(ref):
                    raise SkillLoadError("SKILL_UNDECLARED_REFERENCE", f"invalid reference {ref!r}")
                ref_path = skill_dir / "references" / f"{ref}.md"
                if ref_path.resolve() == resolved_skill:
                    raise SkillLoadError("SKILL_CIRCULAR_REFERENCE", f"circular ref {ref!r}")
                ref_raw = _read_confined_markdown(ref_path, resolved_root)
                ref_rel = ref_path.resolve().relative_to(resolved_root).as_posix()
                _, ref_body = _parse_frontmatter(ref_raw, ref_rel)
                ref_bodies[ref] = (ref_rel, _sha256_hex(ref_body), ref_body)

            meta = SkillMetadata(
                skill_id=skill_id,
                version=version,
                kind=kind,  # type: ignore[arg-type]
                summary=summary,
                title=title, aliases=aliases, keywords=keywords,
                applicability=applicability,
                topics=topics,
                related_capabilities=related_caps,
                references=refs,
                source_ref=rel_ref,
                content_digest=_sha256_hex(body),
            )
            documents[skill_id] = LoadedSkillDocument(
                metadata=meta,
                body=body,
                reference_bodies=ref_bodies,
            )
        return cls(documents)

    def all_metadata(self) -> tuple[SkillMetadata, ...]:
        return tuple(self._documents[k].metadata for k in sorted(self._documents))

    def get(self, skill_id: str) -> LoadedSkillDocument | None:
        return self._documents.get(skill_id)


def evaluate_applicability(
    meta: SkillMetadata,
    *,
    platforms: Collection[str],
    platform_versions: Mapping[str, str | None],
    protocol_domains: Collection[str],
) -> tuple[str, bool]:
    """Evaluate platform & version applicability without assuming unknown versions match."""
    norm_platforms = {p.lower() for p in platforms if p}
    norm_protocols = {p.lower() for p in protocol_domains if p}

    if meta.kind == "diagnostic":
        if meta.applicability.protocols and norm_protocols:
            if not (set(meta.applicability.protocols) & norm_protocols):
                return ("PROTOCOL_UNSCOPED", False)
        return ("PLATFORM_AGNOSTIC", True)

    target_os = (meta.applicability.os_family or "").lower()
    if not target_os:
        return ("PLATFORM_UNBOUND", False)
    if norm_platforms and target_os not in norm_platforms:
        return ("PLATFORM_MISMATCH", False)
    if not norm_platforms:
        return ("PLATFORM_UNKNOWN", False)

    known_version = platform_versions.get(target_os)
    if known_version is None:
        return ("PLATFORM_MATCH_VERSION_UNKNOWN", False)
    if not meta.applicability.os_versions:
        return ("PLATFORM_MATCH_VERSION_UNBOUND", False)
    if known_version in meta.applicability.os_versions:
        return ("PLATFORM_MATCH_VERSION_MATCH", True)
    return ("PLATFORM_MATCH_VERSION_MISMATCH", False)


def resolve_related_capabilities(
    meta: SkillMetadata,
    *,
    capabilities: CapabilityRegistry | None,
    allowed_operations: Collection[str],
) -> tuple[str, ...]:
    """Resolve `related_capabilities` against actual Registry and TaskContract."""
    if capabilities is None:
        return ()
    registered = set(capabilities.operations)
    allowed = set(allowed_operations)
    return tuple(op for op in meta.related_capabilities if op in registered and op in allowed)


@dataclass
class SkillSessionState:
    """Case-scoped bounded knowledge manager (Stage K1-K3, cache, deduplication, eviction)."""

    registry: SkillRegistry
    platforms: frozenset[str] = frozenset()
    platform_versions: dict[str, str | None] = field(default_factory=dict)
    protocol_domains: frozenset[str] = frozenset()
    capabilities: CapabilityRegistry | None = None
    allowed_operations: frozenset[str] = frozenset()
    max_catalog_entries: int | None = DEFAULT_MAX_CATALOG_ENTRIES
    max_slice_chars: int = DEFAULT_MAX_SLICE_CHARS
    max_skill_chars: int = DEFAULT_MAX_SKILL_CHARS
    max_total_chars: int = DEFAULT_MAX_TOTAL_KNOWLEDGE_CHARS
    max_load_calls: int = DEFAULT_MAX_LOAD_CALLS

    _active_slices: dict[tuple[str, str], KnowledgeSlice] = field(default_factory=dict)
    _lru_order: list[tuple[str, str]] = field(default_factory=list)
    _omitted_slices: int = 0
    _load_calls: int = 0
    _discovery_calls: int = 0
    _reused_calls: int = 0
    _last_feedback: SkillLoadFeedback | None = None
    _hypothesis_refs_by_key: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    _historical_slices: dict[str, KnowledgeSlice] = field(default_factory=dict)
    _ref_aliases: dict[str, str] = field(default_factory=dict)
    _confirmed_slices: set[str] = field(default_factory=set)
    _inherited_slices: set[str] = field(default_factory=set)
    _last_search: tuple[tuple, tuple[SkillMetadata, ...], tuple[SkillMetadata, ...]] | None = None

    @staticmethod
    def canonical_ref(slice_obj: KnowledgeSlice) -> str:
        return (
            f"{slice_obj.skill_id}:{slice_obj.section_id}"
            f"@{slice_obj.skill_version}#{slice_obj.content_digest[:12]}"
        )

    def resolve_knowledge_ref(self, ref: str) -> str | None:
        if ref in self._historical_slices:
            return ref
        return self._ref_aliases.get(ref)

    def knowledge_refs(self) -> frozenset[str]:
        """References obtained in this actor's session, including evicted slices."""
        return frozenset(self._historical_slices)

    def historical_slices(self) -> tuple[KnowledgeSlice, ...]:
        return tuple(self._historical_slices.values())

    def confirm_delivery(self, refs: Collection[str]) -> None:
        self._confirmed_slices.update(self.knowledge_refs().intersection(refs))

    def reuse_confirmed(self, source: SkillSessionState) -> None:
        """Reuse exact, applicable content while retaining independent delivery."""
        for item in reversed(source.slices()[0]):
            ref = self.canonical_ref(item)
            key = (item.skill_id, item.section_id)
            doc = self.registry.get(item.skill_id)
            if (
                ref not in source._confirmed_slices or key in self._active_slices
                or ref in self._historical_slices or doc is None or self.registry is not source.registry
            ):
                continue
            status, verified = evaluate_applicability(
                doc.metadata, platforms=self.platforms, platform_versions=self.platform_versions,
                protocol_domains=self.protocol_domains,
            )
            if status != "PLATFORM_AGNOSTIC" and not verified:
                continue
            size = len(item.content)
            if size > self.max_slice_chars or any(
                size + used > limit for used, limit in (
                    (sum(len(s.content) for k, s in self._active_slices.items() if k[0] == item.skill_id),
                     self.max_skill_chars),
                    (sum(len(s.content) for s in self._active_slices.values()), self.max_total_chars),
                )
            ):
                continue
            self._activate(item.model_copy(update={
                "applicability_status": status, "version_verified": verified,
                "referenced_by_hypotheses": (),
            }))
            self._inherited_slices.add(ref)

    def _activate(self, item: KnowledgeSlice) -> None:
        key = (item.skill_id, item.section_id)
        ref = self.canonical_ref(item)
        self._active_slices[key] = item
        self._historical_slices.setdefault(ref, item)
        self._ref_aliases[f"{item.skill_id}:{item.section_id}"] = ref
        if item.section_id == "SKILL":
            self._ref_aliases[item.skill_id] = ref
        if key in self._lru_order:
            self._lru_order.remove(key)
        self._lru_order.append(key)

    def bind_hypothesis_knowledge(self, hyp_ref: str, knowledge_refs: Collection[str]) -> None:
        for raw_ref in knowledge_refs:
            canonical = self.resolve_knowledge_ref(raw_ref)
            if canonical is None:
                continue
            hist = self._historical_slices[canonical]
            key = (hist.skill_id, hist.section_id)
            if key in self._active_slices:
                self._hypothesis_refs_by_key.setdefault(key, set()).add(hyp_ref)

    @property
    def metrics(self) -> dict[str, int]:
        return {
            "skill_discovery_calls": self._discovery_calls,
            "skill_load_calls": self._load_calls,
            "skill_reused_calls": self._reused_calls,
            "active_knowledge_slices": len(self._active_slices),
            "active_knowledge_chars": sum(len(s.content) for s in self._active_slices.values()),
            "omitted_knowledge_slices": self._omitted_slices,
        }

    def _catalog_entry(
        self, meta: SkillMetadata, protocol_domains: Collection[str] | None = None,
    ) -> SkillCatalogEntry:
        app_status, _ = evaluate_applicability(
            meta,
            platforms=self.platforms,
            platform_versions=self.platform_versions,
            protocol_domains=self.protocol_domains if protocol_domains is None else protocol_domains,
        )
        loaded_sections = tuple(
            sec for (sid, sec) in self._active_slices if sid == meta.skill_id
        )
        return SkillCatalogEntry(
            skill_id=meta.skill_id,
            version=meta.version,
            kind=meta.kind,
            summary=meta.summary,
            topics=meta.topics,
            references=meta.references,
            applicability_status=app_status,
            related_capabilities=resolve_related_capabilities(
                meta, capabilities=self.capabilities, allowed_operations=self.allowed_operations
            ),
            loaded_sections=loaded_sections,
        )

    def _relevance_score(
        self, meta: SkillMetadata, protocol_domains: Collection[str],
    ) -> tuple[int, str]:
        app_status, _ = evaluate_applicability(
            meta,
            platforms=self.platforms,
            platform_versions=self.platform_versions,
            protocol_domains=protocol_domains,
        )
        score = 0
        if app_status == "PLATFORM_MISMATCH":
            score -= 10
        elif app_status.startswith("PLATFORM_MATCH"):
            score += 5
        elif app_status == "PLATFORM_AGNOSTIC":
            score += 3
        if set(meta.topics).intersection(protocol_domains):
            score += 4
        return (-score, meta.skill_id)

    def catalog(
        self, *, protocol_domains: Collection[str] | None = None,
    ) -> tuple[tuple[SkillCatalogEntry, ...], int]:
        domains = self.protocol_domains if protocol_domains is None else protocol_domains
        metas = sorted(self.registry.all_metadata(), key=lambda meta: self._relevance_score(meta, domains))
        visible = tuple(self._catalog_entry(m, domains) for m in metas[: self.max_catalog_entries])
        omitted = max(0, len(metas) - len(visible))
        return visible, omitted

    def slices(
        self, *, active_hypotheses: Collection[str] | None = None,
        applicable_domains: Collection[str] | None = None,
        for_model: bool = False,
    ) -> tuple[tuple[KnowledgeSlice, ...], int]:
        ordered = []
        for key in self._lru_order:
            s = self._active_slices.get(key)
            if s is not None:
                if for_model and self.canonical_ref(s) in self._inherited_slices & self._confirmed_slices:
                    continue
                if applicable_domains is not None:
                    doc = self.registry.get(s.skill_id)
                    if doc is None or doc.metadata.version != s.skill_version:
                        continue
                    status, _ = evaluate_applicability(
                        doc.metadata, platforms=self.platforms, platform_versions=self.platform_versions,
                        protocol_domains=applicable_domains,
                    )
                    if status in {"PLATFORM_MISMATCH", "PLATFORM_MATCH_VERSION_MISMATCH", "PROTOCOL_UNSCOPED"}:
                        continue
                refs = self._hypothesis_refs_by_key.get(key, set())
                if active_hypotheses is not None:
                    refs = refs.intersection(active_hypotheses)
                ordered.append(s.model_copy(update={"referenced_by_hypotheses": tuple(sorted(refs))}))
        return tuple(ordered), self._omitted_slices

    def take_feedback(self) -> SkillLoadFeedback | None:
        return self._last_feedback

    def update_active_hypotheses(self, active_refs: Collection[str]) -> None:
        """Retain shared slices as long as any active hypothesis still references them."""
        active_set = set(active_refs)
        for key in list(self._hypothesis_refs_by_key):
            self._hypothesis_refs_by_key[key] &= active_set

    def search(self, query: str) -> SkillLoadFeedback:
        self._discovery_calls += 1
        normalized = " ".join(query.casefold().split())
        search_key = (normalized, self.registry, self.platforms, self.protocol_domains,
                      tuple(sorted(self.platform_versions.items())))
        reused = self._last_search is not None and self._last_search[0] == search_key
        if reused:
            _, matches, suggestions = self._last_search
        else:
            terms = set(re.findall(r"[^\W_]+", normalized))
            scored = []
            for meta in self.registry.all_metadata():
                names = " ".join((meta.skill_id, meta.title, *meta.aliases)).casefold()
                text = " ".join((
                    names, meta.summary, *meta.topics, *meta.keywords, *meta.references,
                    *meta.applicability.protocols,
                )).casefold()
                name_hits = len(terms.intersection(re.findall(r"[^\W_]+", names)))
                hits = len(terms.intersection(re.findall(r"[^\W_]+", text)))
                phrase = bool(normalized and normalized in text)
                if hits or phrase:
                    matched = phrase or hits >= min(2, len(terms))
                    score = (-int(normalized == meta.skill_id), -int(phrase), -name_hits, -hits)
                    scored.append((score, self._relevance_score(meta, self.protocol_domains), matched, meta))
            ranked = sorted(scored, key=lambda row: row[:2])
            matches = tuple(row[3] for row in ranked if row[2])
            suggestions = tuple(row[3] for row in ranked if not row[2])[:3] if not matches else ()
            self._last_search = search_key, matches, suggestions

        guidance = ""
        if matches or suggestions:
            guidance = " Load an applicable candidate by its skill_id."
        if self.max_catalog_entries is not None and len(matches) > self.max_catalog_entries:
            guidance += " Use a more specific query to see other matches."
        fb = SkillLoadFeedback(
            status="CATALOG_SEARCHED",
            message=f"Found {len(matches)} skill(s) matching {query!r}." + guidance,
            matching_skills=tuple(self._catalog_entry(meta) for meta in matches[:self.max_catalog_entries]),
            suggested_skills=tuple(self._catalog_entry(meta) for meta in suggestions),
            reused_result=reused,
        )
        self._last_feedback = fb
        return fb

    def load(
        self,
        skill_id: str,
        section: str | None = None,
        *,
        active_hypothesis_refs: Collection[str] = (),
        remaining_case_loads: int | None = None,
    ) -> SkillLoadFeedback:
        if not _SAFE_SKILL_ID.fullmatch(skill_id):
            fb = SkillLoadFeedback(
                status="NOT_FOUND",
                skill_id=skill_id,
                section_id=section,
                message=(f"Invalid or unknown skill_id {skill_id!r}. "
                         "Search the skill catalog for a valid skill ID."),
            )
            self._last_feedback = fb
            return fb

        doc = self.registry.get(skill_id)
        if doc is None:
            fb = SkillLoadFeedback(
                status="NOT_FOUND",
                skill_id=skill_id,
                section_id=section,
                message=(f"Skill {skill_id!r} is not registered. "
                         "Search the skill catalog for a valid skill ID."),
            )
            self._last_feedback = fb
            return fb

        app_status, version_verified = evaluate_applicability(
            doc.metadata,
            platforms=self.platforms,
            platform_versions=self.platform_versions,
            protocol_domains=self.protocol_domains,
        )
        if app_status == "PLATFORM_MISMATCH":
            fb = SkillLoadFeedback(
                status="PLATFORM_INAPPLICABLE",
                skill_id=skill_id,
                section_id=section,
                applicability_status=app_status,
                message=(f"Skill {skill_id!r} does not apply to target device platform(s). "
                         "Choose a skill for the target platform from the catalog."),
            )
            self._last_feedback = fb
            return fb

        # The catalog returns SKILL as the main section's ID. Accept that ID
        # on lookup while preserving explicitly declared reference sections.
        if section == "SKILL" and section not in doc.reference_bodies:
            section = None
        section_id = section if section is not None else "SKILL"
        if section is not None:
            if not _SAFE_SECTION_ID.fullmatch(section) or section not in doc.reference_bodies:
                fb = SkillLoadFeedback(
                    status="SECTION_NOT_FOUND",
                    skill_id=skill_id,
                    section_id=section,
                    applicability_status=app_status,
                    message=(
                        f"Section {section!r} is not declared in skill {skill_id!r}. "
                        f"Available sections: {', '.join(doc.metadata.references) or 'none'}; "
                        "omit section to load the main skill."
                    ),
                )
                self._last_feedback = fb
                return fb
            source_ref, digest, body = doc.reference_bodies[section]
        else:
            source_ref = doc.metadata.source_ref
            digest = doc.metadata.content_digest
            body = doc.body

        key = (skill_id, section_id)
        existing = self._active_slices.get(key)
        if (
            existing is not None
            and existing.skill_version == doc.metadata.version
            and existing.content_digest == digest
        ):
            self._reused_calls += 1
            self._inherited_slices.discard(self.canonical_ref(existing))
            self._hypothesis_refs_by_key.setdefault(key, set()).update(active_hypothesis_refs)
            if key in self._lru_order:
                self._lru_order.remove(key)
            self._lru_order.append(key)
            fb = SkillLoadFeedback(
                status="REUSED",
                skill_id=skill_id,
                section_id=section_id,
                applicability_status=app_status,
                message=f"Reused knowledge slice {skill_id}:{section_id}.\n{existing.content}",
            )
            self._last_feedback = fb
            return fb

        canonical = f"{skill_id}:{section_id}@{doc.metadata.version}#{digest[:12]}"
        previous = self._historical_slices.get(canonical)
        if previous is not None:
            if previous.content_digest != digest:
                fb = SkillLoadFeedback(
                    status="IDENTITY_CONFLICT",
                    skill_id=skill_id,
                    section_id=section_id,
                    message="Knowledge label already identifies a different historical projection.",
                )
                self._last_feedback = fb
                return fb

            if len(previous.content) > min(
                self.max_slice_chars, self.max_skill_chars, self.max_total_chars
            ):
                fb = SkillLoadFeedback(
                    status="BUDGET_EXHAUSTED", skill_id=skill_id, section_id=section_id,
                    applicability_status=app_status,
                    message="The cached knowledge slice exceeds the current projection budget.",
                )
                self._last_feedback = fb
                return fb
            # Restore the original projection, evicting other active slices as needed.
            # Reprojection would change the content associated with its historical identity.
            while True:
                others = [(k, s) for k, s in self._active_slices.items() if k != key]
                skill_over = (
                    sum(len(s.content) for k, s in others if k[0] == skill_id)
                    + len(previous.content) > self.max_skill_chars
                )
                total_over = (
                    sum(len(s.content) for _, s in others) + len(previous.content)
                    > self.max_total_chars
                )
                if not skill_over and not total_over:
                    break
                candidates = [
                    k for k in self._lru_order
                    if k != key and (not skill_over or k[0] == skill_id)
                ]
                if not candidates:
                    fb = SkillLoadFeedback(
                        status="BUDGET_EXHAUSTED", skill_id=skill_id, section_id=section_id,
                        applicability_status=app_status,
                        message="The cached knowledge slice exceeds the current projection budget.",
                    )
                    self._last_feedback = fb
                    return fb
                evict_key = next(
                    (k for k in candidates if not self._hypothesis_refs_by_key.get(k)),
                    candidates[0],
                )
                self._active_slices.pop(evict_key, None)
                self._lru_order.remove(evict_key)
                self._omitted_slices += 1
            self._inherited_slices.discard(canonical)
            self._activate(previous.model_copy(update={
                "applicability_status": app_status, "version_verified": version_verified,
            }))
            self._hypothesis_refs_by_key.setdefault(key, set()).update(active_hypothesis_refs)
            self._reused_calls += 1
            fb = SkillLoadFeedback(
                status="REUSED", skill_id=skill_id, section_id=section_id,
                applicability_status=app_status,
                message=(f"Restored cached knowledge slice {skill_id}:{section_id}.\n"
                         f"{previous.content}"),
            )
            self._last_feedback = fb
            return fb

        if self._load_calls >= self.max_load_calls or (
            remaining_case_loads is not None and remaining_case_loads <= 0
        ):
            fb = SkillLoadFeedback(
                status="BUDGET_EXHAUSTED",
                skill_id=skill_id,
                section_id=section_id,
                applicability_status=app_status,
                message=("Skill load call budget exhausted for this Case. "
                         "Use already loaded knowledge or continue without a new load."),
            )
            self._last_feedback = fb
            return fb

        # Enforce per-slice and per-skill projection bounds
        skill_used = sum(
            len(s.content)
            for (sid, _), s in self._active_slices.items()
            if sid == skill_id and (sid, _) != key
        )
        allowed_chars = min(
            self.max_slice_chars, self.max_total_chars, max(0, self.max_skill_chars - skill_used)
        )
        if allowed_chars <= 0:
            fb = SkillLoadFeedback(
                status="BUDGET_EXHAUSTED",
                skill_id=skill_id,
                section_id=section_id,
                applicability_status=app_status,
                message=(f"Knowledge projection budget exhausted for {skill_id!r}. "
                         "Use already loaded knowledge or continue without this section."),
            )
            self._last_feedback = fb
            return fb

        truncated = len(body) > allowed_chars
        projected_text = body[:allowed_chars]

        canonical = f"{skill_id}:{section_id}@{doc.metadata.version}#{digest[:12]}"
        previous = self._historical_slices.get(canonical)
        if previous is not None and (
            previous.content_digest != digest or previous.content != projected_text
        ):
            fb = SkillLoadFeedback(
                status="IDENTITY_CONFLICT",
                skill_id=skill_id,
                section_id=section_id,
                message="Knowledge label already identifies a different historical projection.",
            )
            self._last_feedback = fb
            return fb

        # Evict unreferenced LRU slices if total knowledge budget would be exceeded
        while (
            sum(len(s.content) for k, s in self._active_slices.items() if k != key)
            + len(projected_text)
            > self.max_total_chars
        ):
            evict_key = next(
                (
                    k
                    for k in self._lru_order
                    if k != key and not self._hypothesis_refs_by_key.get(k)
                ),
                None,
            )
            if evict_key is None:
                evict_key = next((k for k in self._lru_order if k != key), None)
            if evict_key is None:
                break
            self._active_slices.pop(evict_key, None)
            self._lru_order.remove(evict_key)
            self._omitted_slices += 1

        new_slice = KnowledgeSlice(
            skill_id=skill_id,
            skill_version=doc.metadata.version,
            section_id=section_id,
            source_ref=source_ref,
            content_digest=digest,
            applicability_status=app_status,
            version_verified=version_verified,
            content=projected_text,
            truncated=truncated,
            referenced_by_hypotheses=tuple(sorted(active_hypothesis_refs)),
        )
        self._load_calls += 1
        self._activate(new_slice)
        self._hypothesis_refs_by_key.setdefault(key, set()).update(active_hypothesis_refs)

        fb = SkillLoadFeedback(
            status="LOADED",
            skill_id=skill_id,
            section_id=section_id,
            applicability_status=app_status,
            message=f"Loaded {skill_id}:{section_id} ({app_status}).",
        )
        self._last_feedback = fb
        return fb


if TYPE_CHECKING:
    DEFAULT_SKILL_REGISTRY: SkillRegistry


@cache
def default_skill_registry() -> SkillRegistry:
    # Do not scan unselected skill collections when an explicit registry is provided.
    return SkillRegistry.from_directory(_SKILL_ROOT)


def builtin_diagnostic_skills() -> SkillRegistry:
    """Load native checklists, never historical papers in the literature subtree."""
    return SkillRegistry.from_directory(_SKILL_ROOT, only_subtrees=("diagnostics", "vendors"))


def __getattr__(name: str) -> SkillRegistry:
    # Preserve the historical import for external callers without eager file reads.
    if name == "DEFAULT_SKILL_REGISTRY":
        return default_skill_registry()
    raise AttributeError(name)
