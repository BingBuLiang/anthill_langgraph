"""发现轮次的进展与查询重试记录。"""

from __future__ import annotations

import json
from collections.abc import Sequence

from anthill.contracts.base import StrictModel
from anthill.contracts.context import ContextBlockReason
from anthill.contracts.enums import EvidenceReadStatus, ObservationStatus
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.network import ReadRequest
from anthill.contracts.relations import NetworkRelation
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import ReadCapability
from anthill.network.context import NetworkContextView


class DiscoveryAttempt(StrictModel):
    """同一查询策略最近一次观测的结果，以及当前是否继续重试。"""

    query_key: str
    status: ObservationStatus
    error_code: str | None
    evidence_status: EvidenceReadStatus
    stop_reason: ContextBlockReason | None = None

    @property
    def detail(self) -> str:
        suffix = f" ({self.error_code})" if self.error_code else ""
        if self.stop_reason is ContextBlockReason.NO_PROGRESS:
            return f"repeated {self.status.value}{suffix} without new context"
        return f"{self.status.value}{suffix} requires a change before another read"


class DiscoveryProgress(StrictModel):
    """本轮新增的语义材料、需求变化和等待后续处理的缺口。"""

    new_evidence_refs: tuple[str, ...] = ()
    new_relation_refs: tuple[str, ...] = ()
    changed_need_ids: tuple[str, ...] = ()
    scope_changed: bool = False
    remaining_need_ids: tuple[str, ...] = ()

    @property
    def has_progress(self) -> bool:
        return bool(
            self.new_evidence_refs
            or self.new_relation_refs
            or self.changed_need_ids
            or self.scope_changed
        )


def query_key(
    request: ReadRequest,
    capability: ReadCapability,
    config_epoch: str | None,
    task_revision: int,
) -> str:
    """查询身份独立于需求身份和请求幂等键，版本变化后可以重新尝试。"""
    return json.dumps(
        [
            request.model_dump(mode="json", exclude={"request_id"}),
            capability.parser_version,
            capability.semantic_model_version,
            config_epoch,
            task_revision,
        ],
        sort_keys=True,
    )


def record_attempt(
    key: str,
    observation: ObservationRecord,
    *,
    evidence_status: EvidenceReadStatus,
    previous: DiscoveryAttempt | None,
    gained_context: bool,
) -> DiscoveryAttempt:
    """同一路径的一次临时失败可重试，重复相同结果且无新增材料时停止。"""
    stop_reason = {
        ObservationStatus.PERMISSION_DENIED: ContextBlockReason.UNAUTHORIZED_TARGET,
        ObservationStatus.UNSUPPORTED: ContextBlockReason.NO_SUPPORTED_CAPABILITY,
    }.get(observation.status)
    if (
        observation.status is ObservationStatus.SUCCEEDED
        and observation.normalization_status == "NOT_ATTEMPTED"
        and observation.raw_output_refs
    ):
        # Repeating this query cannot turn an archived capture into a semantic fact.
        stop_reason = ContextBlockReason.NO_PROGRESS
    if (
        stop_reason is None
        and not gained_context
        and previous is not None
        and (previous.status, previous.error_code, previous.evidence_status)
        == (observation.status, observation.error_code, evidence_status)
    ):
        stop_reason = ContextBlockReason.NO_PROGRESS
    return DiscoveryAttempt(
        query_key=key,
        status=observation.status,
        error_code=observation.error_code,
        evidence_status=evidence_status,
        stop_reason=stop_reason,
    )


def new_evidence_refs(
    before: Sequence[EvidenceRecord], after: Sequence[EvidenceRecord]
) -> tuple[str, ...]:
    """同一版本重复采到相同事实时，保留来源记录，但不视作新材料。"""
    known = {_evidence_key(record) for record in before}
    refs: list[str] = []
    for record in after:
        key = _evidence_key(record)
        if key not in known:
            known.add(key)
            refs.append(record.evidence_id)
    return tuple(refs)


def _evidence_key(record: EvidenceRecord) -> str:
    # 排除物理采集细节（观测身份、采集完成时刻、查询执行窗口）：它们是执行属性，
    # 不是语义内容。相同版本重复采到相同事实时，即使物理窗口不同，也不算新材料。
    contents = record.model_dump(
        mode="json",
        exclude={
            "evidence_id": True,
            "observation_id": True,
            "version": {
                "observed_at",
                "collection_started_at",
                "collection_ended_at",
            },
        },
    )
    return json.dumps(contents, sort_keys=True)


def new_relation_refs(before: NetworkContextView, after: NetworkContextView) -> tuple[str, ...]:
    """关系的同版本重复来源与新增拓扑关系分别计量。"""
    known = {_relation_key(relation) for relation in before.relations}
    refs: list[str] = []
    for relation in after.relations:
        key = _relation_key(relation)
        if key not in known:
            known.add(key)
            refs.append(relation.relation_id)
    return tuple(refs)


def _relation_key(relation: NetworkRelation) -> tuple[object, ...]:
    anchor = relation.version_anchor
    return (
        relation.semantic_key,
        relation.origin,
        None if anchor is None else anchor.config_epoch,
        None if anchor is None else anchor.state_epoch,
    )
