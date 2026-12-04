r"""P2-B2 Network Context View：关系登记、查询与来源保留。

**视图是投影，不是第二个事实账本**

```text
Gateway / 用户报告 / 实验声明 / 观测解析 / Agent 推测
        │  NetworkRelation（类型 + 对象身份 + 来源 + 版本）
        ▼
NetworkContextView                # 本项目：可查询的局部关系投影
        │  按对象 / 设备 / 类型 / 版本查询
        ▼
Scoping / General Diagnosis       # 后续：解释、假设、路径推测
```

视图只做三件事：**存**（append-only 登记）、**查**（按对象、设备、类型、版本）、
**聚合**（按语义键分组展示，但保留每条记录）。它不判断真假，也不把关系变成结论：

\[
\text{Network Context Relation}\ \neq\ \text{Verified Causal Relation}.
\]

**为什么登记是只增的**

一条关系可能先由用户报告，再由 LLDP 观测确认，最后被 Checker 用于判定某项策略效果。
这三件事是同一语义键下的**三条记录**，不是三个互相覆盖的版本：

\[
\operatorname{key}(r_1)=\operatorname{key}(r_2)
\ \not\Rightarrow\
r_1=r_2 .
\]

若按语义键去重，就只剩最后一条，Provenance 随之消失；若按时间覆盖，
“用户当时怎么说的”就无法审计。因此视图按 `relation_id` 保留记录，
按 `semantic_key` 聚合展示。

**不推断“不存在”**

\[
(u,v)\notin\widehat T_t \;\not\Rightarrow\; (u,v)\notin T .
\]

查询返回空元组只表示“**本视图里**没有这条关系”。局部视图没有负向覆盖保证，
因此本模块**不提供** `exists()` / `absent()` 这类接口：调用方拿不到“关系不存在”
这个结论，只能拿到“当前没有记录”，并自行决定是否去发现。

**不组合跨版本路径**

不同 `config_epoch` / `state_epoch` 的两条关系不能自动视为同时成立。
`co_temporal()` 给出这个判断；`relations_at_epoch()` 只返回与给定版本完全一致的关系。
两者都遵循同一条约定：`None` 是“版本未知”，不是“与任何版本兼容”。

**与 P2-A 的边界**

本模块**不**修改 `ContextNeed.status`。新增一条关系并不自动回答某条需求：

```text
NetworkContextView 新增关系  ⇏  CaseContext.resolve_need()
```

需求是否被回答，取决于后续 Context Need Evaluation（P2-C/P3）对“是否真的回答了
这个问题”的判断，而不是“视图里多了一条边”。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.errors import ContractViolation
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationType,
    ObjectFingerprint,
    RelationOrigin,
    RelationSemanticKey,
)
from anthill.contracts.scoping_discovery import DiscoveryRecord


class RelationDirection(StrEnum):
    r"""按对象查询时要走哪一侧。

    | 取值 | 有向关系 | 无向关系 |
    | --- | --- | --- |
    | `OUTGOING` | 对象是 `source_object` | 对象是任意一端 |
    | `INCOMING` | 对象是 `target_object` | 对象是任意一端 |
    | `EITHER` | 任意一端 | 任意一端 |

    无向关系的两个方向查询结果相同：`PHYSICAL_LINK` 的 `A—B` 与 `B—A`
    是同一个物理事实，不能因为记录时写的是 `A → B` 就让 `B` 查不到 `A`。

    有向关系**不能**随意反转：`ROUTE_MAP_BOUND_TO_PEER` 的方向是“策略 → 邻居”。
    用 `INCOMING` 查邻居，得到的是“哪些策略绑在它上面”，与用 `OUTGOING`
    查同一条策略得到的是同一批记录，但语义问题不同。
    """

    OUTGOING = "OUTGOING"
    INCOMING = "INCOMING"
    EITHER = "EITHER"


@dataclass(frozen=True, slots=True)
class RelationGroup:
    r"""同一语义键下的全部记录。

    **它不是“合并后的关系”**

    `records` 里每条记录都保留自己的 `origin`、`source_refs` 与 `version_anchor`。
    分组只改变展示方式，不产生新的事实，也不挑选“更可信的一条”：

    - 没有 `authoritative` 记录：谁更可信要由下游按来源与版本判断；
    - 没有 `latest` 记录：最新观察不等于当前真相，旧记录也不因此失效；
    - `origins` 只是本组出现过的来源集合，是“谁说过”，不是“谁说得对”。

    Attributes:
        relation_type: 语义键中的关系类型。
        source_key: 语义键中的规范起点指纹（无向关系为排序后的较小者）。
        target_key: 语义键中的规范终点指纹（无向关系为排序后的较大者）。
        records: 该语义键下的全部记录，按登记顺序。
    """

    relation_type: NetworkRelationType
    source_key: ObjectFingerprint
    target_key: ObjectFingerprint
    records: tuple[NetworkRelation, ...]

    @property
    def semantic_key(self) -> RelationSemanticKey:
        r"""$\operatorname{key}(r)$：本组的聚合键。"""
        return (self.relation_type.value, self.source_key, self.target_key)

    @property
    def origins(self) -> frozenset[RelationOrigin]:
        """本组出现过的来源集合；包含 `AGENT_PROPOSED` 时不代表存在观测。"""
        return frozenset(record.origin for record in self.records)

    @property
    def observed(self) -> bool:
        r"""组内是否存在非模型来源的记录。

        只有全部记录都是 `AGENT_PROPOSED` 时返回 `False`：这种关系可以进入
        推理上下文，但不能当作网络事实使用。
        """
        return any(not record.origin.model_proposed for record in self.records)


class NetworkContextView(StrictModel):
    r"""一个 Case 的局部网络关系视图 $\widehat T_t=(c,\nu,R_t)$。

    **不变量**

    1. **记录身份唯一**：`relations` 中 `relation_id` 不重复；
    2. **同 Case**：每条记录的 `case_id` 都等于 `view.case_id`；
    3. **只增不改**：同一 `relation_id` 的内容不可被替换（登记时校验），
       语义相同的多条记录并存；
    4. **版本单调**：`revision` 只在成功登记新记录后加一；
    5. **与 $\rho_t$ 解耦**：视图没有任何指向 `InvestigationScope` 的字段，
       因此新增关系不产生新的范围版本，也不改变范围就绪状态。

    **它不保存什么**

    - 不保存拓扑真值：这里是“已知的关系”，不是“全网拓扑”；
    - 不保存因果：`ROUTE_MAP_BOUND_TO_PEER` 不说明策略效果；
    - 不保存需求状态：Need 的生命周期属于 `CaseContext`（P2-A）；
    - 不保存“不存在”的证明：没有负向覆盖，就没有负向结论。

    Attributes:
        case_id: Case 身份 $c$。
        revision: 视图修订号 $\nu$；每次成功登记至少一条新记录后加一。
        relations: 关系记录集合 $R_t$；按登记顺序保存，历史记录不会被删除。
    """

    case_id: str = Field(min_length=1)
    revision: int = Field(default=0, ge=0)
    relations: tuple[NetworkRelation, ...] = ()
    discoveries: tuple[DiscoveryRecord, ...] = ()

    @model_validator(mode="after")
    def unique_records_of_one_case(self) -> NetworkContextView:
        r"""记录身份唯一且同 Case（见类文档不变量 1、2）。"""
        ids = [relation.relation_id for relation in self.relations]
        if len(set(ids)) != len(ids):
            raise ValueError("network relation ids must be unique")
        foreign = sorted({relation.case_id for relation in self.relations} - {self.case_id})
        if foreign:
            raise ValueError("network relations must belong to the same case")
        return self

    # ------------------------------------------------------------- queries

    def relation(self, relation_id: str) -> NetworkRelation | None:
        """按记录身份查找一条关系；不存在时返回 ``None``。"""
        for relation in self.relations:
            if relation.relation_id == relation_id:
                return relation
        return None

    def relations_of_type(
        self, *relation_types: NetworkRelationType
    ) -> tuple[NetworkRelation, ...]:
        """按关系类型筛选记录；不传类型时返回全部。"""
        if not relation_types:
            return self.relations
        wanted = frozenset(relation_types)
        return tuple(relation for relation in self.relations if relation.relation_type in wanted)

    def relations_for(
        self,
        ref: ObjectRef,
        *,
        direction: RelationDirection = RelationDirection.EITHER,
        relation_types: Collection[NetworkRelationType] | None = None,
        include_model_proposed: bool = True,
    ) -> tuple[NetworkRelation, ...]:
        r"""查询与某个对象相关的关系记录。

        **对象引用在这里是选择器**

        传入的 `ObjectRef` 可以只带部分身份键（例如只知道
        `{"device": "Core_SW_01", "interface": "Vlanif120"}` 而不知道 `vrid`）。
        匹配规则是“**提供的键必须一致**”：

        \[
        \operatorname{match}(x,s)
        \iff
        x.\tau=s.\tau
        \ \land\
        \forall k\in\operatorname{dom}(s.\mathrm{identity}):
        \ x.\mathrm{identity}(k)=s.\mathrm{identity}(k).
        \]

        因此：

        - 选择器缺键 → 可以匹配更具体的记录（模糊查询可用）；
        - 选择器给的键在记录里不存在 → **不匹配**。系统不会替记录补一个
          它没有的身份键，所以“只知道接口、不知道 VRID”不会凭空造出一个
          “唯一 VRRP 实例关系”。

        匹配只做字符串精确比较，不做大小写或别名归一化：归一化属于对象
        Schema 的职责，视图不另造一套身份规则。

        Args:
            ref: 查询对象引用，可以是不完整的选择器。
            direction: 走哪一侧；无向关系忽略该参数的方向差异。
            relation_types: 只查这些类型；为 ``None`` 时查全部类型，传空集合时
                不匹配任何类型（“全部”与“没有”在这里必须显式区分）。
            include_model_proposed: 是否包含 `AGENT_PROPOSED` 记录。默认包含，
                因为推理上下文也需要看到模型推测；需要“只看有来源的记录”的
                调用方应显式传 ``False``。

        Returns:
            匹配的记录，按登记顺序；空元组表示**本视图**里没有，不表示网络中不存在。
        """
        wanted = frozenset(relation_types) if relation_types is not None else None
        matched: list[NetworkRelation] = []
        for relation in self.relations:
            if wanted is not None and relation.relation_type not in wanted:
                continue
            if not include_model_proposed and relation.origin.model_proposed:
                continue
            if _touches(relation, ref, direction):
                matched.append(relation)
        return tuple(matched)

    def about_device(self, device: str) -> tuple[NetworkRelation, ...]:
        r"""查询任意一端位于某台设备上的关系（设备级足迹查询）。

        这是“这台设备涉及哪些已知关系”，不是“这台设备直连谁”：
        一台设备可以有多个接口、多个协议实例，返回的每条关系仍需看端点身份。

        Args:
            device: 设备名；必须非空。

        Returns:
            匹配的记录，按登记顺序。

        Raises:
            ContractViolation: `device` 为空白（`DEVICE_REQUIRED`）。
        """
        if not device.strip():
            raise ContractViolation("DEVICE_REQUIRED: a device query needs a device name")
        return tuple(
            relation
            for relation in self.relations
            if relation.source_object.identity.get("device") == device
            or relation.target_object.identity.get("device") == device
        )

    def groups(self) -> tuple[RelationGroup, ...]:
        r"""按语义键聚合记录；同一语义的多条来源记录全部保留。

        分组顺序按语义键首次出现的顺序，便于稳定展示与对比测试。
        """
        buckets: dict[RelationSemanticKey, list[NetworkRelation]] = {}
        for relation in self.relations:
            buckets.setdefault(relation.semantic_key, []).append(relation)
        return tuple(
            RelationGroup(
                relation_type=records[0].relation_type,
                source_key=key[1],
                target_key=key[2],
                records=tuple(records),
            )
            for key, records in buckets.items()
        )

    def co_temporal(self, relation_ids: Sequence[str]) -> bool:
        r"""这些关系是否来自同一个网络状态版本。

        \[
        \operatorname{co\_temporal}(r_1,\dots,r_n)
        \iff
        \forall i:\ a_i\neq\bot
        \ \land\
        \nu^{cfg}_i=\nu^{cfg}_1
        \ \land\
        \nu^{state}_i=\nu^{state}_1 .
        \]

        只有一条关系时返回 ``True``（它自己总是与自身同期）。任何一条缺少版本锚点、
        或锚点缺少配置 / 状态 Epoch 时返回 ``False``：**未知版本不能当作兼容版本**。
        观测的锚点即使只有 `observed_at`、Epoch 缺失，也同样返回 ``False``——
        时间已知不等于版本已知。

        **Epoch 相等不是全网同步证明**

        不同设备上的 Epoch 标签属于各自的局部作用域：字符串相等不证明两台设备
        处于同一全局版本，也不证明它们之间没有发生过变更。本方法因此只把它当作
        **必要条件**，并刻意不比较 `observed_at` 的远近（那需要先有观测时间窗口
        与时钟模型）。它的语义是“在已知版本条件下，这些关系能否被安全地联合使用”，
        返回 ``False`` 的含义是“不可确认”，不是“确定不同期”。

        这个判断是后续路径推测的前置条件。视图本身**不**组合路径：
        跨版本的两条关系即使端点相接，也必须先被拆到各自的版本切片里。

        Args:
            relation_ids: 关系记录身份；允许为空（返回 ``True``）。

        Returns:
            所有关系是否同期。

        Raises:
            ContractViolation: 引用了本视图不存在的记录（`UNKNOWN_RELATION`）。
        """
        records: list[NetworkRelation] = []
        for relation_id in relation_ids:
            relation = self.relation(relation_id)
            if relation is None:
                raise ContractViolation(f"UNKNOWN_RELATION: {relation_id}")
            records.append(relation)
        if len(records) <= 1:
            return True
        first = records[0].version_anchor
        if first is None or first.config_epoch is None or first.state_epoch is None:
            return False
        for relation in records[1:]:
            anchor = relation.version_anchor
            if anchor is None:
                return False
            if anchor.config_epoch != first.config_epoch:
                return False
            if anchor.state_epoch != first.state_epoch:
                return False
        return True

    def relations_at_epoch(
        self, *, config_epoch: str, state_epoch: str
    ) -> tuple[NetworkRelation, ...]:
        r"""只返回与给定配置 / 状态版本完全一致的记录。

        这是“把视图切到一个网络状态版本”的最简形式。把切片结果当作路径推测的
        输入，比在一张无时间语义的邻接表上凑路径要安全：

        - 版本不一致的记录不会出现在同一切片里；
        - 没有版本锚点的记录（用户报告等）也不会被强行归入某个切片；
        - 因此“切片里没有某条边”依然只是“这个版本下没有记录”，不是“不存在”。

        Args:
            config_epoch: 配置版本标签；必须非空。
            state_epoch: 运行状态版本标签；必须非空。

        Returns:
            完全匹配该版本对的记录，按登记顺序。

        Raises:
            ContractViolation: 任一 Epoch 为空白（`EPOCH_REQUIRED`）。
                这里不接受 `None`：`None` 表示版本未知，不能当作通配符。
        """
        if not config_epoch.strip() or not state_epoch.strip():
            raise ContractViolation(
                "EPOCH_REQUIRED: a version slice needs both config and state epochs"
            )
        return tuple(
            relation
            for relation in self.relations
            if relation.version_anchor is not None
            and relation.version_anchor.config_epoch == config_epoch
            and relation.version_anchor.state_epoch == state_epoch
        )

    def versions(self) -> tuple[tuple[str | None, str | None], ...]:
        r"""本视图出现过的全部 $(\nu^{cfg},\nu^{state})$ 组合，按首次出现顺序。

        用于发现“视图里混着几个网络状态版本”。组合里出现 `None` 说明有记录
        没有可信版本；这类记录不能参与跨记录的时间推理。
        """
        seen: dict[tuple[str | None, str | None], None] = {}
        for relation in self.relations:
            anchor = relation.version_anchor
            key = (None, None) if anchor is None else (anchor.config_epoch, anchor.state_epoch)
            seen.setdefault(key, None)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class RelationRegistration:
    r"""一次关系登记的结果。

    Attributes:
        view: 登记后的视图；没有新增时与输入相同（版本不变）。
        added: 新写入的记录身份，按登记顺序。
        skipped: 因为已存在完全相同的记录而跳过的记录身份（幂等）。
    """

    view: NetworkContextView
    added: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


def initial_network_context(case_id: str) -> NetworkContextView:
    r"""建立空视图 $\widehat T_0=(\varnothing)$。

    空视图是合法的初始状态：“还不知道任何关系”不等于“什么都没有连接”。
    节点清单不在这里变成关系——两台设备都在运行，不说明它们相连。
    """
    return NetworkContextView(case_id=case_id)


def register_relations(
    view: NetworkContextView, relations: Sequence[NetworkRelation]
) -> RelationRegistration:
    r"""把关系记录追加进视图；只增不改，重复登记幂等。

    **三条登记规则**

    1. **同 Case**：`relation.case_id` 必须等于 `view.case_id`，
       否则抛 `RELATION_CASE_MISMATCH`——跨 Case 的关系记录会让两个诊断
       互相污染；
    2. **同身份同内容幂等**：`relation_id` 已存在且内容完全相同，跳过，不涨版本；
    3. **同身份不同内容冲突**：同一个 `relation_id` 不能对应两份不同内容，
       抛 `CONFLICTING_RELATION_ID`。想表达“同一语义的新观察”应使用新的记录身份，
       这样两条记录都会保留。

    语义键相同但 `relation_id` 不同的记录可以共存，这正是保留 Provenance 的方式。

    Args:
        view: 当前视图。
        relations: 待登记记录；允许为空。

    Returns:
        登记结果。没有新增记录时 `view` 与输入完全相同，`revision` 不变。

    Raises:
        ContractViolation: 跨 Case（`RELATION_CASE_MISMATCH`）或同身份内容冲突
            （`CONFLICTING_RELATION_ID`）。
    """
    current = view
    added: list[str] = []
    skipped: list[str] = []
    for relation in relations:
        if relation.case_id != view.case_id:
            raise ContractViolation(
                f"RELATION_CASE_MISMATCH: {relation.relation_id} belongs to "
                f"{relation.case_id}, not {view.case_id}"
            )
        existing = current.relation(relation.relation_id)
        if existing is not None:
            if existing != relation:
                raise ContractViolation(
                    f"CONFLICTING_RELATION_ID: {relation.relation_id} is already recorded "
                    "with different content"
                )
            skipped.append(relation.relation_id)
            continue
        current = NetworkContextView(
            case_id=current.case_id,
            revision=current.revision + 1,
            relations=(*current.relations, relation),
            discoveries=current.discoveries,
        )
        added.append(relation.relation_id)
    return RelationRegistration(view=current, added=tuple(added), skipped=tuple(skipped))


def _touches(
    relation: NetworkRelation, ref: ObjectRef, direction: RelationDirection
) -> bool:
    r"""判断关系是否以 `ref` 为指定侧的对象（含无向关系的对称匹配）。"""
    outgoing = _matches(relation.source_object, ref)
    incoming = _matches(relation.target_object, ref)
    if not relation.directed:
        outgoing = incoming = outgoing or incoming
    if direction is RelationDirection.OUTGOING:
        return outgoing
    if direction is RelationDirection.INCOMING:
        return incoming
    return outgoing or incoming


def _matches(endpoint: ObjectRef, selector: ObjectRef) -> bool:
    r"""选择器匹配：类型相同且选择器提供的每个身份键都一致。"""
    if endpoint.object_type is not selector.object_type:
        return False
    return all(
        endpoint.identity.get(key) == value for key, value in selector.identity.items()
    )
