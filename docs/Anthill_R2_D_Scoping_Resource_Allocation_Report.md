# R2-D · Scoping Resource Allocation

## 基线与生效路径

| 初始 Scoping | 开工 | R2 候选 |
| --- | ---: | ---: |
| LLM_CALL，含最终交接 | 18 | 8 |
| NETWORK_READ | 12 | 8 |
| MODEL_RAW_BYTES，首次确认交付 | 65,536 | 24,576 |
| EVIDENCE_ACCESS | 24 | 24 |
| 执行时长 | 180 秒 | 180 秒 |

`INITIAL_SCOPING_LIMITS` 接入 Case Application、CLI Bootstrap 和 CTBench 生产入口。ScopingRunner 按角色局部与 Case 实际余额取交集，沿用最后一次调用的 handoff-only 和 PARTIAL 准入。定向 Scoping 的 12 次调用、4 次读、64 KiB 原文、12 次访问及 60 秒保持。Case 总限额保持 36 次 LLM_CALL、24 次 NETWORK_READ、131072 字节 MODEL_RAW_BYTES、64 次 EVIDENCE_ACCESS、67108864 字节 ARCHIVE_SCAN_BYTES、2 次 SCOPE_PIVOT。HVA 保留启动时保护的 2 次调用与 24 KiB 原文，GDA 保留 1 次结案调用保护。此参数是工程候选值，真实效果仍待实验。

## 变更与消费者

- **DELETE** · 容量不足时，一般 Scoping 交接按整份捕获排在较小材料前的行为。活跃工作集不继续自动补满已预览大捕获的其余文本。
- **RETAIN** · 完整归档、只读 Task 授权与中间设备调查、structure_update、混合建图、Way C、GDA/HVA 独立 Receipt 与调度保护。
- **REPLACE** · Scoping Prompt 与定义版本 17。优先最小充分观测，允许在路径部分未知时交接。GDA Turn Admission 复用现有归档投影及容量拣选：当一般 Scoping 交接超过工作集容量时，优先小捕获，每份大捕获先自动交付最多一个 4096 字节窗口。未投影原文仍有定位目录，按当前接收者权限和预算使用 look 恢复。GDA 新采集的反馈及 HVA 现有交接窗口沿原消费链。
- **RETAIN（历史回放）** · 两份真实前缀用当时的 18/12/64 KiB 局部限额重演，包括 101038 的 15 轮 Scoping。新上限在独立的生产默认测试验证。历史档案只读，回放生成独立 SDK、SQLite 和审计。

阶段源码、测试及增删见相应 Git checkpoint。

## 免费验收

```bash
OPENAI_API_KEY=anthill-free-regression ANTHILL_STABILIZATION_Q1_REPLAY=1 \
.venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-free/r2-d-http.json -q --tb=short \
  tests/integration/test_r2_scoping_resource_allocation.py tests/integration/test_initial_scoping_handoff.py \
  tests/integration/test_r1_hybrid_topology_construction.py tests/integration/test_r2_graceful_settlement.py \
  --basetemp=.anthill/ctbench/r2-free/r2-d
```

定向验收 38 passed，审计中真实 Provider 请求和费用为零。受控 CTBench 生产默认用例读取 43,520 字节的完整大捕获和七份小观测，包括非初始种子。Scoping 账本计入 8 次模型调用、8 次物理读和 24576 字节原文，最后一轮真实提供 handoff，保存远端路径未知的 PARTIAL 交接。SQLite 原文按内容校验完整。GDA 首次交付大捕获 4096 字节并可见小观测，接收者 Receipt 与 Scoping 独立。后续通过现有 look 恢复 4096–4360 的实际字节。原文折叠及历史引用由 EvidenceAccess 回归保护。R1 混合拓扑专项继续证明未知 CLI 的结构补充与生产消费者。

模型动作为受控脚本。工程验收确认参数和交接路径，真实 Scoping 的调查深度、合适交接时机和参数有效性仍待验证。
