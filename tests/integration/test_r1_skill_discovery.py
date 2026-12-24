"""Skill catalog discovery and loading on the unified tool contract."""

from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillService
from anthill.knowledge.tools import LoadSkillTool
from anthill.tools import ToolContext


def test_catalog_exposes_skill_id_and_summary_and_tool_loads_complete_body():
    catalog = DEFAULT_SKILL_REGISTRY.catalog()
    assert catalog
    assert all(set(row) == {"skill_id", "summary"} for row in catalog)
    entries = {row["skill_id"]: row for row in catalog}
    skill_id = "diagnostic.l3_reachability"
    assert skill_id in entries and entries[skill_id]["summary"]
    assert all("version" not in row and "references" not in row for row in catalog)

    tool = LoadSkillTool()
    context = ToolContext(
        case_id="case", agent_id="agent", role="diagnosis.general",
        skills=SkillService(DEFAULT_SKILL_REGISTRY),
    )
    loaded = tool.execute({"skill_id": skill_id}, context).wire()
    assert loaded["status"] == "LOADED" and loaded["skill_id"] == skill_id
    assert loaded["content"] and "content_digest" not in loaded

    missing = tool.execute({"skill_id": "unknown.skill"}, context).wire()
    assert missing["status"] == "FAILED"
    assert missing["skill_id"] == "unknown.skill"
    assert "skill_catalog" in missing["message"]
    search = tool.execute({"skill_id": skill_id, "query": "reachability"}, context).wire()
    assert search["status"] == "FAILED"
    assert search["errors"][0]["path"] == "query"
