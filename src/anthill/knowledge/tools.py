"""Load complete guidance for a skill selected from the visible catalog."""

from typing import Annotated

from pydantic import Field, StringConstraints, ValidationError

from anthill.tools import FeedbackError, ToolContext, ToolFeedback, ToolInput
from anthill.knowledge.skills import SkillNotApplicable


class LoadSkillInput(ToolInput):
    """Choose one skill from the current context's skill_catalog."""

    skill_id: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=1600),
    ] = Field(
        description=(
            "技能唯一标识，从上下文 skill_catalog 中选择；"
            "1~1600 字符，去空白后不能为空。"
        )
    )


class LoadSkillFeedback(ToolFeedback):
    """Complete skill guidance or an actionable loading failure."""

    skill_id: str | None = None
    content: str | None = None


def _input_errors(error: ValidationError) -> list[FeedbackError]:
    issues = []
    for issue in error.errors(include_url=False):
        loc = issue["loc"]
        path = ".".join(str(part) for part in loc) or "skill_id"
        kind = issue["type"]
        if path == "skill_id" and kind in {"missing", "string_too_short"}:
            message = "skill_id 不能为空，请从 skill_catalog 中选择有效的技能标识。"
        elif path == "skill_id" and kind == "string_too_long":
            message = "skill_id 不能超过 1600 字符，请从 skill_catalog 中选择有效的技能标识。"
        elif path == "skill_id" and kind == "string_type":
            message = "skill_id 必须是字符串，请从 skill_catalog 中选择有效的技能标识。"
        elif kind == "extra_forbidden":
            message = (
                f"不支持字段 {path}，请仅提供 skill_id 并从 skill_catalog 中选择有效的技能标识。"
            )
        else:
            message = "skill_id 无效，请从 skill_catalog 中选择有效的技能标识。"
        issues.append(FeedbackError(path=path, message=message))
    return issues or [
        FeedbackError(path="skill_id", message="请从 skill_catalog 中选择有效的技能标识。")
    ]


class LoadSkillTool:
    """A tool that owns its input model, execution, and agent-facing feedback."""

    name = "load_skill"
    description = (
        "加载指定技能的完整指导文本，帮助理解网络功能、配置语义、诊断方法与验证方法。"
        "仅支持通过 skill_id 加载完整正文。技能文本属于通用指导，不构成当前网络的事实依据，"
        "不产生 Observation 或 Evidence，不占用网络读取与证据访问预算。"
    )
    input_model = LoadSkillInput
    resident_fields = ("content",)
    foldable = True

    def execute(self, arguments: dict, context: ToolContext) -> LoadSkillFeedback:
        try:
            request = LoadSkillInput.model_validate(arguments)
        except ValidationError as error:
            return LoadSkillFeedback(status="FAILED", errors=_input_errors(error))
        try:
            skill = context.skills.get(request.skill_id)
        except SkillNotApplicable as error:
            if error.version_mismatch:
                required = "、".join(error.versions) or "未限定"
                actual = error.actual_version or "未知"
                message = (
                    f"技能 {request.skill_id} 仅适用于平台 {error.platform or '指定'} "
                    f"版本 {required}；当前授权设备版本为 {actual}。"
                    "请改用适用的技能，或继续不使用该指导。"
                )
            else:
                shown = "、".join(error.actual_platforms) or "未知"
                requirement = error.platform or "指定平台"
                if error.versions:
                    requirement += f"（版本 {'、'.join(error.versions)}）"
                message = (
                    f"技能 {request.skill_id} 仅适用于平台 {requirement}；"
                    f"当前授权设备平台为 {shown}。"
                    "请改用适用的技能，或继续不使用该指导。"
                )
            return LoadSkillFeedback(
                status="FAILED", skill_id=request.skill_id, message=message,
            )
        if skill is None:
            return LoadSkillFeedback(
                status="FAILED",
                skill_id=request.skill_id,
                message=f"技能 {request.skill_id} 不存在，请从 skill_catalog 中选择有效的 skill_id。",
            )
        return LoadSkillFeedback(
            status="LOADED", skill_id=skill.skill_id, content=skill.content,
        )
