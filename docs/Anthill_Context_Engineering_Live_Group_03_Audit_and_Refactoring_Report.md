# Anthill Q1 Group 03 复盘与整改

## 冻结条件与结果

Run 05 和 Run 06 使用 Group 02 提交 `add9bc2d0b86ce4ea1bd3e033e0582636234ecf6`，实际包 SHA-256 `e458fc965edd90a8cc42149eb748d9a0605f9c48d35cd071e27904d691163ad2`。GDA 版本 40，使用已修订的 `verify_open` 工具说明。Q1 项目、静态环境、作用域、DeepSeek `deepseek-flash`、temperature 0、thinking disabled 和 6000 输出上限一致。现有预算、时限和停止条件照常。 [P0-F 条件](Anthill_Context_Engineering_P0_F_Integration_Validation_Report.md) [运行索引](../.anthill/ctbench/20261208-context-engineering/group-03-index.json)

| 指标 | Run 05 | Run 06 |
| --- | ---: | ---: |
| Case ID | `case:ctbench-q1:04e906d24c57467cbd55d461446f6617` | `case:ctbench-q1:82a6893858dd4a0896601848a34eafe4` |
| 上海时间（12 月 8 日） | 02:00:23–02:01:27 | 02:01:41–02:02:37 |
| Scoping / GDA / HVA 实际请求 | 8 / 14 / 0 | 10 / 9 / 0 |
| 输入 / 输出 / 缓存命中 Token | 735301 / 5879 / 393600 | 674585 / 6008 / 282496 |
| 估算 USD | 0.055963350 | 0.063265638 |
| NETWORK_READ / EVIDENCE_ACCESS / ARCHIVE_SCAN_BYTES | 5 / 35 / 160323 | 8 / 38 / 188762 |
| Scoping 结果 | PARTIAL / RETURN_RESULT_ASSISTED | PARTIAL / RETURN_RESULT_ASSISTED |
| H 提交 / 认识修订 / HVA 启动 / REPORT 保存 / 送达 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| Host 动作准入拒绝 / Skill 章节拒绝 | 0 / 2 | 0 / 1 |
| 正式结果 / 终止 | ABSTAINED / NO_PROGRESS | ABSTAINED / NO_PROGRESS |

41 次尝试均有真实 Provider 用量及对应 SDK 样本。全组估算 **USD 0.119228988**。SDK 档案均未出现配置的 API Key 字面量。索引 SHA-256 为 `f0a279f4391ff355e23071f7d331023f2c3a2d48f8e09ed28e4af0c469ba4408`。 [Run 05](../.anthill/ctbench/20261208-context-engineering/run-05) [Run 06](../.anthill/ctbench/20261208-context-engineering/run-06) [DeepSeek 公开费率](https://api-docs.deepseek.com/quick_start/pricing/)

| 原始档案 SHA-256 | Run 05 | Run 06 |
| --- | --- | --- |
| SQLite | `2cd9c5bbcf267d6927468c47f648b2448e3a5a57c1844e653b61abe2b90687b0` | `b2b2f053e470c04c20e166de712b072771df2f878787943de227b180e1a70f7a` |
| 结果及完整 Trace JSON | `8380160013b4a49db4542fdf4eb32cc02aa9643499dc1cbd65cb03ea97c9c7fc` | `a202e7daced380a496e4db0a47f1a77b3720cb5ddb2c904c200a504a71623d81` |

## 两次调查与架构行为

- **Scoping。** Run 05 seq 159 保存 5 份观测与 16 个拓扑引用，提供两侧 VRRP 运行状态和目标侧配置，保留对照侧接口状态及广告传播未知。Run 06 seq 219 交接 8 份观测及 16 个拓扑引用，已经比较到了重复地址。两案均限制对照侧的归因，保留拓扑截断和本地状态无法证明端到端广告的限制。
- **GDA。** Run 05 正常请求 0009–0021 一直能用新版委派工具。其 23 项 Evidence 检查、3 项 Skill 请求和 2 项结构查询，产生了部分新覆盖但没有正式假设。seq 380 后，重规划轮继续恢复原文。Run 06 的正常请求 0011–0018 包含候选和委派工具，读取了重复地址相关材料，18 项 Evidence 检查仍未形成候选，seq 375 重规划后最终弃权。
- **独立验证。** Group 02 说明修订后，两案都没有实际请求 HVA，因而无法评价新说明对真正派发的影响，也没有独立依据来确认或反驳两个可能机制。未发现 D4 合法委派被拒绝的现场反例，D4 仍以免费验证为证。
- **结案。** Run 05 证实症状并保留广告、L2、参数等候选条件，缺少对照侧配置。Run 06 找到目标配置与对照的实地址冲突，与标准答案对象一致，但缺乏独立因果支持。Run 06 将接口类别描述为缺项，题面实际有 `interface IP error`。两案当前证据都未支持完整 Gate。

## Context Engineering 观察

| 角色与运行 | HTTP bytes | System | Tools | 静态 | 近期 | 动态 | 原文 / 已覆盖重发 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Run 05 Scoping | 563525 | 24888 | 112117 | 6384 | 24567 | 362785 | 32722 / 21822 |
| Run 05 GDA | 1436953 | 58744 | 410452 | 143514 | 29211 | 734772 | 62694 / 51794 |
| Run 06 Scoping | 802227 | 31110 | 143875 | 7980 | 29196 | 543480 | 49759 / 33229 |
| Run 06 GDA | 1019581 | 37764 | 252787 | 98667 | 19975 | 563773 | 54688 / 38158 |

GDA 的重复原文约为各自原文发送量的 83% 和 70%。WorkBench 连续提供工具结果及引用，但模型在重规划前后仍主要选择读取。上一组 Run 03 的竞争假设生成没有在第三组复现。静态输入、工具和角色边界保持一致，自主读取的不同导致两次获得不同深度的 Scoping 材料。

## 已确认缺陷及整改

**A 类，Skill 目录返回的主章节不能原样恢复。** Run 05 实际请求 0014 和 Run 06 实际请求 0017 中，Workbench 所示 `loaded_sections=["SKILL"]` 与 Agent 选择的 `section="SKILL"` 一致。Host 随后分别在 seq 257 和 seq 369 记录 `SKILL_SECTION_NOT_FOUND`。Run 05 seq 178 另有一次自拟的 `dual-master` 章节错误，属于合法拒绝。

`SkillSessionState.load` 原先只在省略 section 时读取主文档，对显式章节只查声明过的引用。修复复用既有 main slice 路径，使目录返回的同一 ID 可以恢复主文档。保持适用性、已声明引用优先级、版本、LRU、知识隔离、预算和实际交付。无需新增接口或第二套 Skill 状态。`test_skill_driven_ospf_vertical_slice_and_epistemic_isolation` 使用实际 SDK 从 Workbench 复制章节，SQLite 顺序记录 `LOADED → REUSED`，一次加载预算，Skill 仍不能被用作现场事实。02 同步可复制章节 ID 的条款。

| 处置 | 实际变化和边界 |
| --- | --- |
| RETAIN | Skill Registry 与会话切片、声明引用、适用性、预算、历史身份和证据隔离。 |
| REPLACE | 显式主章节沿用现有 Skill 主目录加载分支及已有 canonical reference。 |
| DELETE | 主章节只能通过遗漏 section 才可访问的调用差异。 |
| DEFER | 分类误读、重复恢复、候选与独立验证的决策缺口。继续依据 P1/P2/P3 合同讨论，六次真实实验已全部用完。 |

最终运行时包 SHA-256 为 `4fe1c5df199c85e95edb3390568407b7db60100ea5d18d958d032bfc517a821a`。这份修复在最后一次真实运行之后完成，仅有软件回归证据。

## 免费回归

```sh
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider \
  tests/integration/test_skill_driven_vertical_slice.py tests/unit/test_skill_registry_and_session.py \
  tests/diagnosis/hypothesis_verification/test_skill_orchestration.py tests/integration/test_skill_budget_semantics.py \
  tests/integration/test_p0_c_knowledge_access.py tests/integration/test_p0_d_hybrid_context.py \
  tests/integration/test_verify_open_controlled.py tests/integration/test_c3_report_authority.py \
  tests/integration/test_ctbench_runner.py --basetemp tmp/anthill-group-03/verified
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider
git diff --check
git diff --cached --check
```

[定向日志](../tmp/anthill-group-03/verified.log) [最终全量日志](../tmp/anthill-group-03/final.log)

定向回归 **87 passed**，最终全量 **1497 passed, 1 skipped**。已达到六次真实调用 Case 的授权上限。进入综合报告阶段。
