r"""L1 任务解释的 Agent 侧补充：端口、缺口判定与合并规则。

**为什么放在 diagnosis 下**

`diagnosis` 放“谁来做判断”：这里的 Scoping Agent 负责把确定性规则处理不了的
自然语言部分补成候选解释。Host 侧的权威计算不在这里：

- 授权核定 $\pi=\operatorname{ResolvePolicy}(\pi_{\mathrm{host}},\hat\pi_u,C_t)$
  在 `anthill.case.policies.resolution`；
- 调查范围 $\rho_0=\operatorname{InitializeScope}(g,\eta,\pi)$
  在 `anthill.case.scoping`；
- 核心契约 $K^{\mathrm{core}}=(g,\pi,\omega,\eta)$ 由
  `anthill.case.application` 在核定之后组装。

因此本包**没有任何写契约或改权限的入口**：`agent.py` 是端口与请求/响应契约，
`gaps.py` 判断“哪些没处理”，`merge.py` 把 Agent 输出降级为候选。

```text
Question u
  -> draft_interpretation(u)   # case.interpretation，确定性部分
  -> ResolvePolicy             # case.policies.resolution，Host 策略与用户限制
  -> detect_gaps(draft)        # 本包
  -> ScopingAgent.interpret    # 本包端口，可由 LLM / 规则模板实现
  -> merge_interpretation      # Host 仅合并诊断线索
  -> TaskContract -> InitializeScope
```
"""

from anthill.diagnosis.scoping.agent import (
    ScopingAgent,
    ScopingAgentProposal,
    ScopingAgentRequest,
    SymptomTypeAssignment,
)
from anthill.diagnosis.scoping.gaps import InterpretationGap, detect_gaps
from anthill.diagnosis.scoping.merge import merge_interpretation

__all__ = [
    "InterpretationGap",
    "ScopingAgent",
    "ScopingAgentProposal",
    "ScopingAgentRequest",
    "SymptomTypeAssignment",
    "detect_gaps",
    "merge_interpretation",
]
