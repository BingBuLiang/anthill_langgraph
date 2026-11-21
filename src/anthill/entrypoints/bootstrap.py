r"""Composition Root：把入口依赖组装成 `DiagnosisApplication`。

**装配内容**

```text
.env (python-dotenv)
  -> LabEnvironment.from_env()        # 已部署实验的 Engine / 实验名
  -> VerificationCaseApplication      # 解释 + 核定 + Scoping + L2/L3 (+ 可选验证)
```

**为什么在这里组装**

只有组合根允许依赖具体实现（Containerlab 适配器、内存账本、Fake/脚本 Planner）。
业务模块只依赖自己的 Port，不 import 入口模块。装配失败（例如 ``.env`` 缺项）
直接抛 `LabConfigurationError`，由 CLI 报告，不会创建半个 Case。

**关于 plans**

`plans` 是可选参数：它是 L3 的开发测试入口，用于在没有 General Diagnosis 的情况下
单独驱动 Verifier / Registry / Checker。正常诊断不传它——那时 `start()` 只完成
“解释 → 核定 → 建范围”。

**关于 scoping_agent**

`scoping_agent` 是可选的：确定性解释处理不了的自然语言部分交给它补齐。
仓库里还没有具体模型适配器，因此默认不注入；此时缺症状的任务会被明确拒绝，
其他缺口只记录在 notes 里。接入 LLM 时在这里构造实现即可，
`VerificationCaseApplication` 与 CLI 都不需要改。

**尚未装配**

General Diagnosis Agent、L5 决策与 LangGraph 工作流都还没有
实现，因此这里不伪造它们的构造方式。等这些模块落地后，只需替换本函数，
CLI 与 `DiagnosisApplication` 契约保持不变。
"""

from collections.abc import Sequence
from pathlib import Path

from anthill.case.application import VerificationCaseApplication
from anthill.case.ports import DiagnosisApplication
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.goals import VerificationPlanProposal
from anthill.diagnosis.scoping import ScopingAgent
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabEnvironment


def build_application(
    *,
    plans: Sequence[VerificationPlanProposal] = (),
    dotenv_path: str | Path = DEFAULT_DOTENV_PATH,
    scoping_agent: ScopingAgent | None = None,
    state_db: str | Path | None = None,
) -> DiagnosisApplication:
    r"""装配可运行的 Case Application。

    Args:
        plans: 可选的开发用验证提案序列（来自 ``--plan`` 文件）；为空时只做 L1 初始化。
        dotenv_path: ``.env`` 路径；进程环境变量始终优先于文件值。
        scoping_agent: 自然语言兜底端口；为空时确定性解释处理不了的部分只记录缺口。
        state_db: 可选的 SQLite 文件路径，用于保存 Case 的领域状态。

    Returns:
        已装配的 `DiagnosisApplication`；此时尚未连接任何 Docker Engine。

    Raises:
        LabConfigurationError: ``.env`` 缺少必需键、模式不是 ``containerlab``，
            或 endpoint / 实验名非法。
    """
    environment = LabEnvironment.from_env(dotenv_path=dotenv_path)
    return VerificationCaseApplication(
        environment=environment,
        plans=plans,
        scoping_agent=scoping_agent,
        domain_store=SQLiteDomainStore(state_db) if state_db is not None else None,
    )
