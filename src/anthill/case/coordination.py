r"""P2-C3 三类状态的版本协调视图：只读投影，不是新的权威状态。

**三个版本刻意独立**

| 状态 | 载体 | 何时前进 |
| --- | --- | --- |
| 调查范围 $\rho_t$ | `InvestigationScope.revision` | 范围内容真的变化（扩足迹或增补 $\Phi_t$） |
| 局部网络视图 $\widehat T_t$ | `NetworkContextView.revision` | 登记了一条新关系 |
| 上下文需求 $N_t$ | `CaseContext.revision` | 某条需求状态变化 |

因此：

\[
\Delta N_t\not\Rightarrow\Delta\rho_t,
\qquad
\Delta\widehat T_t\not\Rightarrow\Delta\rho_t,
\qquad
\Delta\widehat T_t\not\Rightarrow\Delta\Phi_t .
\]

**本模块不持有状态**

`ContextRevisions` 只是把三个已有记录里的修订号取出来，`open_context_gaps()`
只是筛出仍未回答的需求。两者都不缓存、不同步、不提供“统一修订号”：
一旦引入第四个可独立更新的版本，就会出现“它和另外三个谁先提交”的问题，
而那正是 P2-C3 要避免的副本状态。

**跨仓储的原子性仍未解决**

三个修订号独立不等于三个提交原子：如果一次操作同时要更新 `CaseContext` 与
`Scope`，事务边界与幂等恢复属于持久化阶段（P3）的工作。本模块只保证展示层
拿到的是同一时刻的三个真实修订号，不假装它们已经被一起提交。
"""

from __future__ import annotations

from dataclasses import dataclass

from anthill.contracts.context import CaseContext, ContextNeed
from anthill.contracts.scopes import InvestigationScope
from anthill.network.context import NetworkContextView


@dataclass(frozen=True, slots=True)
class ContextRevisions:
    r"""某一时刻三类状态的修订号快照。

    Attributes:
        scope_revision: 调查范围 $\rho_t$ 的修订号。
        network_view_revision: 局部网络视图 $\widehat T_t$ 的修订号；
            尚未建立视图时为 `None`（不是 0——0 表示“空视图已建立”）。
        case_context_revision: Case Context $N_t$ 的修订号；
            尚未建立上下文记录时为 `None`。
    """

    scope_revision: int
    network_view_revision: int | None = None
    case_context_revision: int | None = None

    @classmethod
    def of(
        cls,
        *,
        scope: InvestigationScope,
        network_view: NetworkContextView | None = None,
        case_context: CaseContext | None = None,
    ) -> ContextRevisions:
        """从已有记录读取修订号；不复制任何其它字段。"""
        return cls(
            scope_revision=scope.revision,
            network_view_revision=None if network_view is None else network_view.revision,
            case_context_revision=None if case_context is None else case_context.revision,
        )

    def label(self) -> str:
        r"""渲染成一行 `scope=rev R | network-view=rev T | case-context=rev C`。

        缺失的版本显示 `rev (none)`，避免把“没有建立”读成“版本 0”。
        """
        return (
            f"scope=rev {self.scope_revision} | "
            f"network-view=rev {self._show(self.network_view_revision)} | "
            f"case-context=rev {self._show(self.case_context_revision)}"
        )

    @staticmethod
    def _show(revision: int | None) -> str:
        return "(none)" if revision is None else str(revision)


def open_context_gaps(context: CaseContext) -> tuple[ContextNeed, ...]:
    r"""当前仍未回答的需求：$\sigma\in\{\mathrm{PENDING},\mathrm{ACTIVE},\mathrm{BLOCKED}\}$。

    返回的是 `CaseContext` 里的原记录，不是副本状态；调用方只能读。
    `BLOCKED` 也算缺口：它表示这条问题暂时走不通，而不是已经被回答。
    """
    return context.open_needs


__all__ = ["ContextRevisions", "open_context_gaps"]
