"""Evidence coverage and absence proof semantics (L2 Observation & Evidence).

This module implements coverage-based reasoning rules, determining whether an
observation's coverage is sufficient to prove negative claims (absence of entities).
"""

from collections.abc import Callable, Mapping

from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import Coverage, EvidenceRecord


def can_prove_absence(coverage: Coverage, requested_domain: str) -> bool:
    r"""判断观测覆盖是否满足证明指定域内对象不存在（Absence）的闭域契约。

    **形式化定义**

    设观测覆盖为三元组：

    \[
    \kappa = (D, c, n)
    \in \Sigma^{+} \times \mathcal C_{\mathrm{comp}} \times \mathcal N_{\mathrm{proof}}
    \]

    其中：

    - $D$ 为实际覆盖域标识（`coverage.domain`）；
    - $c$ 为覆盖完整度（`coverage.completeness`）；
    - $n$ 为负向证明语义（`coverage.negative_proof`）。

    设待证明的目标对象所属域为 $D_{\mathrm{req}}$（`requested_domain`）。
    则可以推导负向事实（即“未观察到 $\Rightarrow$ 不存在”）当且仅当：

    \[
    \operatorname{CanProveAbsence}(\kappa, D_{\mathrm{req}}) \iff
    (D = D_{\mathrm{req}})
    \land (c = \mathrm{COMPLETE})
    \land (n = \mathrm{CLOSED\_WORLD})
    \]

    **不变量与关键原则（INV-05）**

    1. **域严格对齐**：覆盖域必须与请求的查询域完全一致，不能跨域或假设施加外推。
    2. **完全覆盖而非局部（$c = \mathrm{COMPLETE}$）**：
       `PARTIAL` 覆盖只能作为正向事实的见证，绝不能用于证明不存在。
    3. **闭域假定（$n = \mathrm{CLOSED\_WORLD}$）**：
       只有在系统、协议或 Schema 具备确定性全量枚举能力的闭域上下文下，
       “未观察到”才能等价于“不存在”。

    Args:
        coverage: 证据所附带的观测覆盖声明。
        requested_domain: 待检验的目标对象域标识
            （如 `CE/default/ipv4/loc_rib/exact-prefix`）。

    Returns:
        如果满足闭域完全覆盖条件返回 `True`；
        否则返回 `False`（缺少观测不足以支持缺席推断）。
    """
    return coverage.can_prove_absence(requested_domain)


def observed_absence_domain(record: EvidenceRecord) -> str | None:
    """Return the closed domain of an explicit negative field observation."""
    domain = record.coverage.domain
    if (record.origin is EvidenceOrigin.OBSERVED_STATE
            and record.fact.get("present") is False
            and record.coverage.can_prove_absence(domain)):
        return domain
    return None


def range_gaps(
    bounds: tuple[int, int], spans: list[tuple[int, int, str]],
) -> list[tuple[int, int]]:
    cursor, end = bounds
    missing = []
    for left, right, _ in sorted(spans):
        if right <= cursor or left >= end:
            continue
        right = min(right, end)
        if left > cursor:
            missing.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < end:
        missing.append((cursor, end))
    return missing


def unread_handoffs(
    locators: Mapping[tuple[str, int, int | None], str], *, coverage: Callable[..., dict | None],
) -> dict[tuple[str, int, int | None], str]:
    """Intersect each handoff with the authorized receiver's unconfirmed bytes.

    A proposed request or an outstanding transport reservation is not a receipt.
    Do not donate the sender's coverage, or expand a caller's exact byte range.
    """
    unread = {}
    checked = {}
    for locator, digest in locators.items():
        observation, start, end = locator
        key = observation, digest
        if key not in checked:
            checked[key] = coverage(observation, expected_digest=digest)
        if (source := checked[key]) is None:
            continue
        stop = source["captured_bytes"] if end is None else end
        if not 0 <= start < stop <= source["captured_bytes"]:
            continue
        for left, right in source["unread_ranges"]:
            lower, upper = max(left, start), min(right, stop)
            if lower < upper:
                gap = locator if (lower, upper) == (start, stop) else (observation, lower, upper)
                unread[gap] = digest
    return unread
