r"""Composition Root：把入口依赖组装成 `DiagnosisApplication`。

**装配内容**

```text
.env (python-dotenv)
  -> LabEnvironment.from_env()        # 已部署实验的 Engine / 实验名
  -> VerificationCaseApplication      # 授权 + Scope + L2/L3 + Verification Agent
```

**为什么在这里组装**

只有组合根允许依赖具体实现（Containerlab 适配器、内存账本、Fake/脚本 Planner）。
业务模块只依赖自己的 Port，不 import 入口模块。装配失败（例如 ``.env`` 缺项）
直接抛 `LabConfigurationError`，由 CLI 报告，不会创建半个 Case。

**尚未装配**

General Diagnosis Agent、L5 决策、Case/Evidence 持久化与 LangGraph 工作流都还没有
实现，因此这里不伪造它们的构造方式。等这些模块落地后，只需替换本函数，
CLI 与 `DiagnosisApplication` 契约保持不变。
"""

from collections.abc import Sequence
from pathlib import Path

from anthill.case.application import VerificationCaseApplication
from anthill.case.ports import DiagnosisApplication
from anthill.contracts.goals import VerificationPlanProposal
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabEnvironment


def build_application(
    *,
    plans: Sequence[VerificationPlanProposal],
    dotenv_path: str | Path = DEFAULT_DOTENV_PATH,
) -> DiagnosisApplication:
    r"""装配可运行的 Case Application。

    Args:
        plans: 待执行的验证提案序列（来自 ``--plan`` 文件）。
        dotenv_path: ``.env`` 路径；进程环境变量始终优先于文件值。

    Returns:
        已装配的 `DiagnosisApplication`；此时尚未连接任何 Docker Engine。

    Raises:
        LabConfigurationError: ``.env`` 缺少必需键、模式不是 ``containerlab``，
            或 endpoint / 实验名非法。
        ContractViolation: 提案序列为空。
    """
    environment = LabEnvironment.from_env(dotenv_path=dotenv_path)
    return VerificationCaseApplication(environment=environment, plans=plans)
