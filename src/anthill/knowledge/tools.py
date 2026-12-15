"""Discover and load applicable guidance for authorized devices."""

from hashlib import sha256
from json import dumps

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.evidence.observations import InMemoryObservationStore
from anthill.reasoning.records import Text


class SkillLoadProposal(StrictModel):
    """Discover skills by query or load guidance by ID. Check applicability and truncation
    before relying on the content."""

    skill_id: Text | None = Field(None, description="Exact skill ID from the catalog or search results.")
    section: Text | None = Field(None, description="Optional section of the specified skill.")
    query: Text | None = Field(
        None, description="Discovery text. Supply alone without skill_id or section.",
    )

    @model_validator(mode="after")
    def _require_target(self) -> "SkillLoadProposal":
        if (self.skill_id is None) == (self.query is None) or (self.query and self.section):
            raise PydanticCustomError(
                "diagnosis_skill_target_required", "Use query alone for discovery, or skill_id with an optional section",
            )
        return self


def load_skill(tx, case_id, actor, request: SkillLoadProposal, *, skills, read_gateway) -> dict:
    if request.skill_id is not None:
        result = skills.load(request.skill_id, request.section)
        if result.applicability_status != "PLATFORM_UNKNOWN" or read_gateway is None:
            return result.model_dump(mode="json", exclude_unset=True)

    # Only platform-specific text and discovery need deployment metadata.
    case = tx.get(case_id)
    gateway = read_gateway(case, InMemoryObservationStore(), actor) if read_gateway else None
    platforms = [platform for device, platform in getattr(gateway, "device_platforms", {}).items()
                 if (device in case.task.readable_devices) and platform]
    versions = getattr(gateway, "platform_versions", None)
    if request.skill_id is not None:
        return skills.load(
            request.skill_id, request.section, platforms=platforms, platform_versions=versions,
        ).model_dump(mode="json", exclude_unset=True)

    query = " ".join(request.query.casefold().split())
    key = sha256(dumps([
        query, [m.model_dump(mode="json") for m in skills.all_metadata()],
        sorted(platforms), versions,
    ], sort_keys=True).encode()).hexdigest()
    turn = tx.instances(case_id)[actor]["turn"]
    batches = [actions for _, actions in tx.history(case_id, actor)]
    batches.append(tx.actions(case_id, turn))
    prior = next((
        row["result"] for actions in reversed(batches) for row in reversed(actions)
        if row["name"] == "load_skill" and row["outcome"] == "EXECUTED"
        and "_skill_search" in row["result"]
    ), None)
    if prior is not None and prior["_skill_search"] == key:
        return {**prior, "reused_result": True}
    result = skills.search(
        query, platforms=platforms, platform_versions=versions,
    ).model_dump(mode="json", exclude_unset=True)
    return {**result, "reused_result": False, "_skill_search": key}
