"""Validated Markdown registry and stateless discovery and retrieval."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from anthill.contracts.base import StrictModel
from anthill.knowledge.skill_material import (
    SkillCatalogEntry,
    SkillLoadFeedback,
)

MAX_SKILL_FILE_BYTES = 64_000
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
    references: tuple[str, ...] = ()
    source_ref: str
    content_digest: str


@dataclass(frozen=True, slots=True)
class Reference:
    source_ref: str
    version: str | None
    content_digest: str
    body: str
    applicability: SkillApplicability


@dataclass(frozen=True, slots=True)
class LoadedSkillDocument:
    metadata: SkillMetadata
    body: str
    reference_bodies: Mapping[str, Reference]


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
    if not body:
        raise SkillLoadError("SKILL_EMPTY_BODY", f"empty Markdown resource: {source_ref}")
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


def _version(header: dict[str, object], source: str) -> str | None:
    value = header.get("version")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SkillLoadError("SKILL_INVALID_FRONTMATTER", f"invalid version in {source}")
    return value.strip()


def _applicability(fm: dict[str, object]) -> SkillApplicability:
    app_raw = fm.get("applicability") or {}
    if not isinstance(app_raw, dict):
        raise SkillLoadError("SKILL_INVALID_FRONTMATTER", "applicability must be a mapping")
    return SkillApplicability(
        vendor=str(app_raw["vendor"]).strip() if app_raw.get("vendor") else None,
        os_family=str(app_raw["os_family"]).strip() if app_raw.get("os_family") else None,
        os_versions=tuple(str(v) for v in app_raw.get("os_versions", [])),
        protocols=tuple(str(p).lower() for p in app_raw.get("protocols", [])),
    )


class SkillRegistry:
    """Index validated Markdown resources once, independent of Case or role."""

    def __init__(self, documents: Mapping[str, LoadedSkillDocument]) -> None:
        self._documents = dict(documents)

    @classmethod
    def from_directory(cls, root: Path) -> SkillRegistry:
        if not root.exists():
            return cls({})
        resolved_root = root.resolve()
        documents: dict[str, LoadedSkillDocument] = {}
        seen_paths: set[Path] = set()
        for skill_file in sorted(root.rglob("SKILL.md")):
            raw = _read_confined_markdown(skill_file, resolved_root)
            resolved_skill = skill_file.resolve()
            if resolved_skill in seen_paths:
                raise SkillLoadError("SKILL_CIRCULAR_REFERENCE", f"duplicate path {resolved_skill}")
            seen_paths.add(resolved_skill)

            rel_ref = resolved_skill.relative_to(resolved_root).as_posix()
            fm, body = _parse_frontmatter(raw, rel_ref)
            skill_id = str(fm.get("skill_id", "")).strip()
            version = _version(fm, rel_ref)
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

            applicability = _applicability(fm)
            heading = re.search(r"^# (.+)$", body, re.MULTILINE)
            title = str(fm.get("title") or (heading[1] if heading else ""))
            aliases = tuple(str(alias) for alias in fm.get("aliases", ()))
            keywords = tuple(str(word) for word in fm.get("keywords", ()))
            topics = tuple(str(t).lower() for t in (fm.get("topics") or []))
            refs = tuple(str(r) for r in (fm.get("references") or []))
            if len(set(refs)) != len(refs):
                raise SkillLoadError("SKILL_DUPLICATE_REFERENCE", rel_ref)

            ref_bodies: dict[str, Reference] = {}
            skill_dir = resolved_skill.parent
            for ref in refs:
                if not _SAFE_SECTION_ID.fullmatch(ref):
                    raise SkillLoadError("SKILL_UNDECLARED_REFERENCE", f"invalid reference {ref!r}")
                ref_path = skill_dir / "references" / f"{ref}.md"
                if ref_path.resolve() == resolved_skill:
                    raise SkillLoadError("SKILL_CIRCULAR_REFERENCE", f"circular ref {ref!r}")
                ref_raw = _read_confined_markdown(ref_path, resolved_root)
                ref_rel = ref_path.resolve().relative_to(resolved_root).as_posix()
                header, ref_body = _parse_frontmatter(ref_raw, ref_rel)
                ref_bodies[ref] = Reference(
                    ref_rel,
                    _version(header, ref_rel),
                    _sha256_hex(ref_body),
                    ref_body,
                    _applicability(header),
                )

            meta = SkillMetadata(
                skill_id=skill_id,
                version=version,
                kind=kind,  # type: ignore[arg-type]
                summary=summary,
                title=title,
                aliases=aliases,
                keywords=keywords,
                applicability=applicability,
                topics=topics,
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

    def catalog(self) -> list[dict]:
        """Only static discovery metadata. No task or gateway is needed."""
        return [
            {
                "skill_id": meta.skill_id,
                "summary": meta.summary,
                **(
                    {
                        "platform": meta.applicability.os_family,
                        "versions": list(meta.applicability.os_versions),
                    }
                    if meta.kind == "vendor"
                    else {}
                ),
            }
            for meta in self.all_metadata()
        ]

    def search(
        self,
        query: str,
        *,
        platforms: Collection[str] = (),
        platform_versions: Mapping[str, str | None] | None = None,
    ) -> SkillLoadFeedback:
        normalized = " ".join(query.casefold().split())
        terms = set(re.findall(r"[^\W_]+", normalized))
        scored = []
        for meta in self.all_metadata():
            names = " ".join((meta.skill_id, meta.title, *meta.aliases)).casefold()
            text = " ".join(
                (
                    names,
                    meta.summary,
                    *meta.topics,
                    *meta.keywords,
                    *meta.references,
                    *meta.applicability.protocols,
                )
            ).casefold()
            name_hits = len(terms.intersection(re.findall(r"[^\W_]+", names)))
            hits = len(terms.intersection(re.findall(r"[^\W_]+", text)))
            phrase = bool(normalized and normalized in text)
            if hits or phrase:
                matched = phrase or hits >= min(2, len(terms))
                score = (-int(normalized == meta.skill_id), -int(phrase), -name_hits, -hits)
                scored.append((score, meta.skill_id, matched, meta))
        ranked = sorted(scored, key=lambda row: row[:2])
        matches = tuple(row[3] for row in ranked if row[2])
        suggestions = tuple(row[3] for row in ranked if not row[2])[:3] if not matches else ()

        def entry(meta):
            status, _ = evaluate_applicability(
                meta, platforms=platforms, platform_versions=platform_versions
            )
            return SkillCatalogEntry(
                skill_id=meta.skill_id,
                version=meta.version,
                kind=meta.kind,
                summary=meta.summary,
                topics=meta.topics,
                references=meta.references,
                applicability_status=status,
            )

        return SkillLoadFeedback(
            status="CATALOG_SEARCHED",
            message=f"Found {len(matches)} matches. Load by skill_id."
            if matches or suggestions
            else "No matching skills.",
            matching_skills=tuple(map(entry, matches)),
            suggested_skills=tuple(map(entry, suggestions)),
        )

    def load(
        self,
        skill_id: str,
        section: str | None = None,
        *,
        platforms: Collection[str] = (),
        platform_versions: Mapping[str, str | None] | None = None,
    ) -> SkillLoadFeedback:
        doc = self.get(skill_id)
        section = "SKILL" if section is None else section
        if doc is None:
            return SkillLoadFeedback(
                status="NOT_FOUND",
                skill_id=skill_id,
                message="Unknown skill_id. Search the catalog.",
            )
        meta = doc.metadata
        ref = doc.reference_bodies.get(section)
        identity = dict(
            skill_id=skill_id,
            skill_version=meta.version,
            section_id=section,
            references=meta.references,
        )
        if section != "SKILL" and ref is None:
            return SkillLoadFeedback(
                status="SECTION_NOT_FOUND",
                **identity,
                message="Use a declared reference or omit section for the main text.",
            )
        status, verified = evaluate_applicability(
            meta,
            platforms=platforms,
            platform_versions=platform_versions,
            reference=ref,
        )
        if status in {"PLATFORM_MISMATCH", "PLATFORM_MATCH_VERSION_MISMATCH"}:
            return SkillLoadFeedback(
                status="PLATFORM_INAPPLICABLE",
                **identity,
                applicability_status=status,
                message=status,
            )
        return SkillLoadFeedback(
            status="LOADED",
            **identity,
            applicability_status=status,
            version_verified=verified,
            reference_version=ref.version if ref else None,
            source_ref=ref.source_ref if ref else meta.source_ref,
            content_digest=ref.content_digest if ref else meta.content_digest,
            content=ref.body if ref else doc.body,
        )


def evaluate_applicability(
    meta: SkillMetadata,
    *,
    platforms: Collection[str],
    platform_versions: Mapping[str, str | None] | None = None,
    reference: Reference | None = None,
) -> tuple[str, bool]:
    """A platform-specific reference must satisfy both sets of constraints."""
    requirements = [meta.applicability]
    if reference:
        requirements.append(reference.applicability)
    families = {a.os_family.casefold() for a in requirements if a.os_family}
    if not families:
        return ("PLATFORM_AGNOSTIC" if meta.kind == "diagnostic" else "PLATFORM_UNBOUND", False)
    if len(families) != 1:
        return "PLATFORM_MISMATCH", False
    family = next(iter(families))
    known = {p.casefold() for p in platforms if p}
    if not known:
        return "PLATFORM_UNKNOWN", False
    if family not in known:
        return "PLATFORM_MISMATCH", False
    version = {k.casefold(): v for k, v in (platform_versions or {}).items()}.get(family)
    if not version:
        return "PLATFORM_MATCH_VERSION_UNKNOWN", False
    constraints = [a.os_versions for a in requirements if a.os_versions]
    if not constraints:
        return "PLATFORM_MATCH_VERSION_UNBOUND", False
    if any(version not in versions for versions in constraints):
        return "PLATFORM_MATCH_VERSION_MISMATCH", False
    return "PLATFORM_MATCH_VERSION_MATCH", True


DEFAULT_SKILL_REGISTRY = SkillRegistry.from_directory(_SKILL_ROOT)
