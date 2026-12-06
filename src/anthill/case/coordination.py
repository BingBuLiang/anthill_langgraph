"""Read scope and context metadata from committed Case state."""

from __future__ import annotations

from dataclasses import dataclass

from anthill.contracts.context import CaseContext, ContextNeed
from anthill.contracts.scopes import InvestigationScope


@dataclass(frozen=True, slots=True)
class ContextRevisions:
    r"""同一 Case 的调查范围与上下文修订号。

    Attributes:
        scope_revision: 调查范围 $\rho_t$ 的修订号。
        case_context_revision: Case Context $N_t$ 的修订号；
            尚未建立上下文记录时为 `None`。
    """

    scope_revision: int
    case_context_revision: int | None = None

    @classmethod
    def of(
        cls,
        *,
        scope: InvestigationScope,
        case_context: CaseContext | None = None,
    ) -> ContextRevisions:
        """从已有记录读取修订号；不复制任何其它字段。"""
        return cls(
            scope_revision=scope.revision,
            case_context_revision=None if case_context is None else case_context.revision,
        )

    def label(self) -> str:
        """Render the two existing revisions for display."""
        return (
            f"scope=rev {self.scope_revision} | "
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
