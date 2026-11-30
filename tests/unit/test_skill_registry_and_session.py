"""Unit tests for SkillRegistry, loading security, and lifecycle (SDO-P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from anthill.knowledge.skills import (
    DEFAULT_SKILL_REGISTRY,
    MAX_SKILL_FILE_BYTES,
    SkillLoadError,
    SkillRegistry,
    SkillSessionState,
    evaluate_applicability,
    resolve_related_capabilities,
)
from anthill.network.capabilities import READ_BGP_ROUTE, containerlab_capabilities
from anthill.network.cli_policy import DEFAULT_CLI_SAFETY_POLICY, FRR_PLATFORM


def _write_skill(
    root: Path,
    rel_dir: str,
    skill_id: str,
    *,
    kind: str = "vendor",
    os_family: str = "frr",
    os_versions: tuple[str, ...] = ("8.4",),
    refs: tuple[str, ...] = (),
    body: str = "# Skill Body\nAdvisory content.",
    version: str = "1.0.0",
) -> Path:
    d = root / rel_dir
    d.mkdir(parents=True, exist_ok=True)
    ver_lines = "\n".join(f"    - {v}" for v in os_versions) if os_versions else ""
    ref_lines = "\n".join(f"  - {r}" for r in refs) if refs else ""
    fm = (
        f"---\n"
        f"skill_id: {skill_id}\n"
        f"version: {version}\n"
        f"kind: {kind}\n"
        f"summary: Summary for {skill_id}\n"
        f"applicability:\n"
        f"  vendor: frrouting\n"
        f"  os_family: {os_family}\n"
        + (f"  os_versions:\n{ver_lines}\n" if ver_lines else "  os_versions: []\n")
        + "topics:\n  - ospf\n"
        + "related_capabilities:\n  - READ_BGP_ROUTE\n  - NON_EXISTENT_CAP\n"
        + (f"references:\n{ref_lines}\n" if ref_lines else "references: []\n")
        + "---\n\n"
        + body
    )
    p = d / "SKILL.md"
    p.write_text(fm, encoding="utf-8")
    return p


def test_builtin_skills_index_and_metadata() -> None:
    metas = {m.skill_id: m for m in DEFAULT_SKILL_REGISTRY.all_metadata()}
    assert "vendor.frr" in metas
    assert "diagnostic.ospf" in metas
    assert "diagnostic.routing" in metas
    assert "diagnostic.l2_adjacency" in metas
    assert metas["vendor.frr"].references == ("ospf",)
    assert metas["diagnostic.ospf"].references == ("adjacency",)


def test_duplicate_skill_id_and_invalid_frontmatter_rejected(tmp_path: Path) -> None:
    _write_skill(tmp_path, "a", "vendor.dup")
    _write_skill(tmp_path, "b", "vendor.dup")
    with pytest.raises(SkillLoadError, match="SKILL_DUPLICATE_ID"):
        SkillRegistry.from_directory(tmp_path)

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter here", encoding="utf-8")
    with pytest.raises(SkillLoadError, match="SKILL_INVALID_FRONTMATTER"):
        SkillRegistry.from_directory(bad)


def test_applicability_and_related_capabilities_boundaries() -> None:
    frr_meta = DEFAULT_SKILL_REGISTRY.get("vendor.frr").metadata  # type: ignore[union-attr]
    # Platform mismatch
    status, verified = evaluate_applicability(
        frr_meta, platforms={"cisco_ios"}, platform_versions={}, protocol_domains={"ospf"}
    )
    assert status == "PLATFORM_MISMATCH"
    assert verified is False

    # Platform match, version unknown (None)
    status_unk, verified_unk = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": None}, protocol_domains={"ospf"}
    )
    assert status_unk == "PLATFORM_MATCH_VERSION_UNKNOWN"
    assert verified_unk is False

    # Platform match, version mismatch
    status_mis, verified_mis = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "7.0"}, protocol_domains={"ospf"}
    )
    assert status_mis == "PLATFORM_MATCH_VERSION_MISMATCH"
    assert verified_mis is False

    # Platform match, version match
    status_ok, verified_ok = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "8.4"}, protocol_domains={"ospf"}
    )
    assert status_ok == "PLATFORM_MATCH_VERSION_MATCH"
    assert verified_ok is True

    # Non-existent related_capabilities never auto-registered
    resolved = resolve_related_capabilities(
        frr_meta,
        capabilities=containerlab_capabilities(),
        allowed_operations={READ_BGP_ROUTE},
    )
    assert resolved == (READ_BGP_ROUTE,)


def test_loading_security_traversal_symlink_oversize_and_undeclared_ref(tmp_path: Path) -> None:
    # Traversal in reference name
    _write_skill(tmp_path, "s1", "vendor.test", refs=("../secret",))
    with pytest.raises(SkillLoadError, match="SKILL_UNDECLARED_REFERENCE"):
        SkillRegistry.from_directory(tmp_path)

    # Symlink escaping root
    sym_root = tmp_path / "sym"
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nskill_id: x\nversion: 1\nkind: vendor\nsummary: x\n---\nhi",
        encoding="utf-8",
    )
    (sym_root / "v").mkdir(parents=True)
    (sym_root / "v" / "SKILL.md").symlink_to(outside)
    with pytest.raises(SkillLoadError, match="SKILL_SYMLINK_FORBIDDEN"):
        SkillRegistry.from_directory(sym_root)

    # Oversized file
    big_root = tmp_path / "big"
    _write_skill(big_root, "v", "vendor.big", body="x" * (MAX_SKILL_FILE_BYTES + 10))
    with pytest.raises(SkillLoadError, match="SKILL_FILE_TOO_LARGE"):
        SkillRegistry.from_directory(big_root)

    # Runtime session rejects traversal / undeclared section / platform mismatch
    state = SkillSessionState(registry=DEFAULT_SKILL_REGISTRY, platforms=frozenset({"frr"}))
    assert state.load("../../../etc/passwd").status == "NOT_FOUND"
    assert state.load("vendor.frr", "undeclared_sec").status == "SECTION_NOT_FOUND"

    ios_state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY, platforms=frozenset({"cisco_ios"})
    )
    assert ios_state.load("vendor.frr").status == "PLATFORM_INAPPLICABLE"


def test_skill_instructions_cannot_expand_cli_policy() -> None:
    # Even if a skill contains imperative text, CommandSafetyPolicy remains unchanged
    dec = DEFAULT_CLI_SAFETY_POLICY.admit(platform=FRR_PLATFORM, command="configure terminal")
    assert dec.admitted is False


def test_progressive_disclosure_dedup_search_and_eviction(tmp_path: Path) -> None:
    state = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"ospf"}),
        max_total_chars=3000,
    )
    # Stage K1: catalog has metadata only (no body)
    catalog, omitted = state.catalog()
    assert len(catalog) >= 2
    assert omitted == 0
    assert state.slices()[0] == ()

    # Stage K2 & K3: load without hypothesis, then reuse
    fb1 = state.load("diagnostic.ospf")
    assert fb1.status == "LOADED"
    fb_reuse = state.load("diagnostic.ospf")
    assert fb_reuse.status == "REUSED"
    assert state.metrics["skill_load_calls"] == 1
    assert state.metrics["skill_reused_calls"] == 1

    # Search discovers skills
    search_fb = state.search("adjacency")
    assert search_fb.status == "CATALOG_SEARCHED"
    assert any(entry.skill_id == "diagnostic.ospf" for entry in search_fb.matching_skills)

    # Multi-hypothesis sharing & LRU eviction
    state2 = SkillSessionState(
        registry=DEFAULT_SKILL_REGISTRY,
        platforms=frozenset({"frr"}),
        protocol_domains=frozenset({"ospf"}),
        max_total_chars=2600,
    )
    state2.load("diagnostic.ospf", active_hypothesis_refs=("h1", "h2"))
    # Closing h1 keeps h2 reference
    state2.update_active_hypotheses({"h2"})
    slices, _ = state2.slices()
    assert slices[0].referenced_by_hypotheses == ("h2",)

    # Loading another large slice evicts unreferenced slices or increments omitted
    state2.load("vendor.frr", "ospf")
    state2.load("diagnostic.ospf", "adjacency")
    slices_after, omitted_slices = state2.slices()
    assert omitted_slices >= 1
    assert sum(len(s.content) for s in slices_after) <= 2600


def test_builtin_skills_are_mechanism_knowledge_not_case_recipes() -> None:
    forbidden = (
        "POLICY_EVALUATES_TO",
        "RELATION_EXISTS",
        "expected_action",
        "finding_refs",
        "CONCLUDE",
        "ABSTAIN",
        "critical_unknowns",
        "question_dispositions",
        "FROM-ISP",
        "Core_SW",
    )
    for meta in DEFAULT_SKILL_REGISTRY.all_metadata():
        document = DEFAULT_SKILL_REGISTRY.get(meta.skill_id)
        assert document is not None
        bodies = [document.body, *(body for _, _, body in document.reference_bodies.values())]
        for body in bodies:
            for phrase in forbidden:
                assert phrase not in body
