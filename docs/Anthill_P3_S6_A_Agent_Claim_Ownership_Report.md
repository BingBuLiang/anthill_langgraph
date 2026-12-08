# Anthill P3 S6-A · Claim 职责

开工分支 `feat/repair`，前置提交 `46a99d43cd14f975fd0e7b6609826fc04b9b15de`。工作树已有 `.gitignore` 修改、九个 Repair 文件删除和未跟踪的 `docs/archive_gda/`。开工时暂存区为空。

2026-12-08 23:24 启动的 Q1 样本中，GDA 有两个 Claim，HVA 有三个 Claim。双主和重复实 IP 各由两个角色分别记录。生产根因是 `general_diagnosis.native_tools._ACTIONS` 同时向 SDK 注册 Claim 和 Relation，GDA 指令也明确要求调用 Claim。Action Space 和函数执行校验由同一工具快照派生。

| 处置 | 实际变化 |
|---|---|
| DELETE | 从 GDA 注册、认知批次分类和参数绑定移除 `claim`。未出现在工具快照中的历史 Claim 动作收到 `TOOL_NOT_EXPOSED`。 |
| REPLACE | GDA Prompt 直接采用 Evidence 或已有 Claim，HVA Prompt 在适用条件等价时复用已交付版本，再独立评价。同步 AGENTS、00、03、04。 |
| RETAIN | 共用 `SubmitClaims`、版本、生产者验证和历史结点。GDA 的 `relate` 只产生其中的关系变更。HVA 继续使用 `claim` 创建和更新，本文不扩大底层评价接口。 |

定向运行 **54 passed**。S5 T2 用真实 SDK、MockTransport 和 SQLite 验证 HVA 创建及更新 Claim、GDA 接收并用 Claim 和 REPORT 修订 H。共享 Host 夹具验证历史 GDA Claim 可以被 HVA 独立评价，保留单一命题身份与两个生产者，并拒绝跨主体陈述改写。T4 验证一轮直接 Evidence REPORT 可以零 Claim。跨主体 Evidence 交付负例继续执行。迁移两个 GDA 专测为 `hypothesize`，分别保留伪造 Span 批次不产生半提交及 Skill 不能用作现场 Evidence 的断言。Mock 验证的是工具和权限合同，真实模型的等价命题识别留待授权实验。

```sh
ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q tests/integration/test_p3_s5_verification.py \
  tests/diagnosis/general_diagnosis/test_native_tools.py tests/integration/test_c3_report_authority.py \
  tests/integration/test_f1_replay_admission_state.py tests/integration/test_skill_driven_vertical_slice.py \
  --basetemp=.anthill/ctbench/p3-s6-free/s6-a
```

定向 SDK 请求使用 MockTransport。S5 夹具拒绝创建真实 HTTP transport，未生成付费请求审计文件。这组验收真实 Provider 请求 0 次，费用 USD 0。实现提交号在综合报告记录。

历史 P2 免费脚本的受控 GDA 仍发送旧 Claim 动作。改为从真实交付的双侧 VRRP 状态直接建立 Evidence → H 中性关系，保持已收到的 REPORT 和 `revise`。原始历史资料和修订对照 Prompt 保留。另运行 `tests/integration/test_p2_cognitive_acceptance.py`，**16 passed**，其单独 transport 拦截和费用审计继续有效。
