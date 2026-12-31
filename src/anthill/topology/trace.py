"""Read-only IPv4 branch exploration."""

from ipaddress import IPv4Address

from pydantic import Field, StrictInt, ValidationError, field_validator

from anthill.contracts.base import ProposalText, StrictModel
from anthill.tools.feedback import FeedbackError, ToolFeedback


class TraceInput(StrictModel):
    source: str
    destination: str
    purpose: ProposalText = Field(max_length=1600)
    limit: StrictInt = Field(default=8, ge=1, le=32)

    @field_validator("source", "destination")
    @classmethod
    def ipv4(cls, value):
        return str(IPv4Address(value))


class TraceFeedback(ToolFeedback):
    derived: dict | None = None


class TracePathTool:
    name = "trace_path"
    description = (
        "按源和目的 IPv4 查询默认路由域的候选路径、未决分支和反向路由缺口。"
        "不模拟 NAT 或策略，target 仅表示地址归属。observation_refs 中每项可直接用于 read_observation 回查取证。"
    )
    input_model = TraceInput
    foldable = True

    def execute(self, arguments, context):
        try:
            request = TraceInput.model_validate(arguments)
        except ValidationError as exc:
            return TraceFeedback(
                status="FAILED",
                errors=[
                    FeedbackError(path=".".join(map(str, e["loc"])), message=e["msg"])
                    for e in exc.errors()
                ],
            )
        return context.topology.logical(request)
