from typing import Literal

from anthill.contracts.base import StrictModel


class SkillCatalogEntry(StrictModel):
    """Search result containing metadata only."""

    skill_id: str
    version: str
    kind: Literal["vendor", "diagnostic"]
    summary: str
    topics: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    applicability_status: str


class SkillLoadFeedback(StrictModel):
    """One search, precise error, or complete resource. Never an evidence source."""

    status: Literal[
        "LOADED", "NOT_FOUND", "SECTION_NOT_FOUND", "PLATFORM_INAPPLICABLE", "CATALOG_SEARCHED"
    ]
    skill_id: str | None = None
    skill_version: str | None = None
    section_id: str | None = None
    reference_version: str | None = None
    references: tuple[str, ...] = ()
    applicability_status: str | None = None
    version_verified: bool = False
    source_ref: str | None = None
    content_digest: str | None = None
    content: str | None = None
    message: str | None = None
    matching_skills: tuple[SkillCatalogEntry, ...] = ()
    suggested_skills: tuple[SkillCatalogEntry, ...] = ()
