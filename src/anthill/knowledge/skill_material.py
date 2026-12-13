from typing import Literal

from anthill.contracts.base import StrictModel


class SkillCatalogEntry(StrictModel):
    """Stage K1 bounded Skill catalog entry (metadata only, no body)."""

    skill_id: str
    version: str
    kind: Literal["vendor", "diagnostic"]
    summary: str
    topics: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    applicability_status: str
    related_capabilities: tuple[str, ...] = ()
    loaded_sections: tuple[str, ...] = ()


class KnowledgeSlice(StrictModel):
    """Bounded skill material, never a network observation or evidence."""

    skill_id: str
    skill_version: str
    section_id: str
    source_ref: str
    content_digest: str
    applicability_status: str
    version_verified: bool = False
    content: str
    truncated: bool = False
    referenced_by_hypotheses: tuple[str, ...] = ()


class SkillLoadFeedback(StrictModel):
    """Feedback from the latest Host-reviewed Skill discovery/loading action."""

    status: Literal[
        "LOADED",
        "REUSED",
        "NOT_FOUND",
        "SECTION_NOT_FOUND",
        "PLATFORM_INAPPLICABLE",
        "BUDGET_EXHAUSTED",
        "CATALOG_SEARCHED",
        "IDENTITY_CONFLICT",
    ]
    skill_id: str | None = None
    section_id: str | None = None
    applicability_status: str | None = None
    message: str
    matching_skills: tuple[SkillCatalogEntry, ...] = ()
    suggested_skills: tuple[SkillCatalogEntry, ...] = ()
    reused_result: bool = False
