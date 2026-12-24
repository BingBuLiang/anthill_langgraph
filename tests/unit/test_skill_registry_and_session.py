"""Unit tests for SkillRegistry, loading security, and resource identity."""

from __future__ import annotations

from pathlib import Path

import pytest

from anthill.knowledge.skills import (
    DEFAULT_SKILL_REGISTRY,
    MAX_SKILL_FILE_BYTES,
    SkillLoadError,
    SkillNotApplicable,
    SkillRegistry,
    SkillService,
    evaluate_applicability,
)
from anthill.knowledge.tools import LoadSkillTool
from anthill.network.cli_policy import FRR_READ_POLICY, FRR_PLATFORM
from anthill.tools import ToolContext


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
        + "related_capabilities:\n  - READ_CLI\n  - NON_EXISTENT_CAP\n"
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
    assert "diagnostic.observation_planes" in metas
    assert "diagnostic.object_identity" in metas
    assert "diagnostic.scope_and_time" in metas
    assert "diagnostic.stp" in metas
    assert "diagnostic.link_aggregation" in metas
    assert "diagnostic.mac_learning" in metas
    assert "diagnostic.arp_nd" in metas
    assert "diagnostic.interface_address" in metas
    assert metas["vendor.frr"].references == ("ospf",)
    assert metas["diagnostic.ospf"].references == ("adjacency", "ospf-cli")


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


def test_platform_applicability_boundaries() -> None:
    frr_meta = DEFAULT_SKILL_REGISTRY.get("vendor.frr").metadata  # type: ignore[union-attr]
    status, verified = evaluate_applicability(
        frr_meta, platforms={"cisco_ios"}, platform_versions={}
    )
    assert status == "PLATFORM_MISMATCH"
    assert verified is False

    status_unk, verified_unk = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": None}
    )
    assert status_unk == "PLATFORM_MATCH_VERSION_UNKNOWN"
    assert verified_unk is False

    status_mis, verified_mis = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "7.0"}
    )
    assert status_mis == "PLATFORM_MATCH_VERSION_MISMATCH"
    assert verified_mis is False

    status_ok, verified_ok = evaluate_applicability(
        frr_meta, platforms={"frr"}, platform_versions={"frr": "8.4"}
    )
    assert status_ok == "PLATFORM_MATCH_VERSION_MATCH"
    assert verified_ok is True

    mismatch = SkillService(
        DEFAULT_SKILL_REGISTRY, platforms={"frr", "ios"}, platform_versions={"frr": "7.0"},
    )
    with pytest.raises(SkillNotApplicable) as error:
        mismatch.get("vendor.frr")
    assert error.value.version_mismatch is True
    assert error.value.versions == ("8.4", "8.4_git")

    unknown_version = SkillService(DEFAULT_SKILL_REGISTRY, platforms={"frr", "ios"})
    loaded = unknown_version.get("vendor.frr")
    assert loaded is not None and loaded.skill_id == "vendor.frr"
    assert "FRRouting Observation Semantics" in loaded.content
    assert "FRRouting OSPF Observation Fields" in loaded.content


def test_loading_security_traversal_symlink_oversize_and_undeclared_ref(tmp_path: Path) -> None:
    _write_skill(tmp_path, "s1", "vendor.test", refs=("../secret",))
    with pytest.raises(SkillLoadError, match="SKILL_UNDECLARED_REFERENCE"):
        SkillRegistry.from_directory(tmp_path)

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

    big_root = tmp_path / "big"
    _write_skill(big_root, "v", "vendor.big", body="x" * (MAX_SKILL_FILE_BYTES + 10))
    with pytest.raises(SkillLoadError, match="SKILL_FILE_TOO_LARGE"):
        SkillRegistry.from_directory(big_root)

    registry = DEFAULT_SKILL_REGISTRY
    assert SkillService(registry).get("../../../etc/passwd") is None
    with pytest.raises(SkillNotApplicable):
        SkillService(registry, platforms={"cisco_ios"}).get("vendor.frr")


def test_skill_instructions_cannot_expand_cli_policy() -> None:
    dec = FRR_READ_POLICY.admit(platform=FRR_PLATFORM, command="configure terminal")
    assert dec.admitted is False


def test_all_resources_discoverable_and_exact():
    registry = DEFAULT_SKILL_REGISTRY
    catalog = registry.catalog()
    assert len(catalog) == 26
    assert all(set(row) == {"skill_id", "summary"} for row in catalog)
    assert sum(len(meta.references) for meta in registry.all_metadata()) == 23
    service = SkillService(registry)
    for meta in registry.all_metadata():
        document = registry.get(meta.skill_id)
        loaded = service.get(meta.skill_id)
        assert loaded is not None and loaded.skill_id == meta.skill_id
        assert loaded.content == document.body
        assert loaded.content.startswith(document.body.split("\n\n---\n\n", 1)[0])
    frr = service.get("vendor.frr")
    assert frr is not None and "OSPF Observation" in frr.content


def test_reference_body_is_merged_without_implicit_version_filter(tmp_path):
    main = _write_skill(tmp_path, "test", "vendor.test", refs=("guide",), body="中" * 7000)
    folder = main.parent / "references"
    folder.mkdir()
    section = folder / "guide.md"
    section.write_text("---\nsummary: test\n---\n" + "A" * 5000)
    registry = SkillRegistry.from_directory(tmp_path)
    service = SkillService(registry, platforms={"frr"}, platform_versions={"frr": "8.4"})
    loaded = service.get("vendor.test")
    assert loaded is not None
    assert loaded.content == "中" * 7000 + "\n\n---\n\n" + "A" * 5000
    section.write_text("---\nversion: 2\napplicability:\n  os_versions:\n    - 9.0\n---\nbody")
    registry = SkillRegistry.from_directory(tmp_path)
    loaded = SkillService(
        registry, platforms={"frr"}, platform_versions={"frr": "8.4"},
    ).get("vendor.test")
    assert loaded is not None and loaded.content.endswith("\n\n---\n\nbody")


def test_catalog_and_tool_without_task_filter(tmp_path):
    for i in range(30):
        _write_skill(tmp_path, str(i), f"diagnostic.test{i}", kind="diagnostic")
    registry = SkillRegistry.from_directory(tmp_path)
    assert len(registry.catalog()) == 30
    assert registry.catalog()[0] == {
        "skill_id": registry.catalog()[0]["skill_id"],
        "summary": registry.catalog()[0]["summary"],
    }
    assert "related_capabilities" not in registry.catalog()[0]
    tool = LoadSkillTool()
    context = ToolContext(
        case_id="case", agent_id="agent", role="diagnosis.general",
        skills=SkillService(registry),
    )
    loaded = tool.execute({"skill_id": "diagnostic.test0"}, context).wire()
    assert loaded["status"] == "LOADED" and loaded["content"]
    assert tool.execute({"skill_id": "diagnostic.vrrp"}, context).wire()["status"] == "FAILED"
    assert DEFAULT_SKILL_REGISTRY.get("diagnostic.vrrp") is not None


def test_invalid_id_and_missing_reference(tmp_path):
    file = _write_skill(tmp_path, "d", "../invalid", refs=("missing",))
    with pytest.raises(SkillLoadError, match="SKILL_INVALID_FRONTMATTER"):
        SkillRegistry.from_directory(tmp_path)
    file.write_text(file.read_text().replace("../invalid", "vendor.ok"))
    with pytest.raises(SkillLoadError, match="SKILL_NOT_FOUND"):
        SkillRegistry.from_directory(tmp_path)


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
        for phrase in forbidden:
            assert phrase not in document.body
