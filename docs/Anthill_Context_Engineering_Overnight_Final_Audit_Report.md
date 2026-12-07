# Anthill 上下文工程与真实 Agent 验收综合报告

P0-A 至 P0-F 的软件验收完成。最终全量 **1497 passed, 1 skipped**。CTBench Q1 的六次真实运行均在 `NO_PROGRESS` 下弃权。Run 03 保存了两个竞争机制，其余五次未提交候选。六次均未发起 HVA，真实独立验证闭环和可信的配置级完整 RCA **未达成**。126 次请求均有实际 Provider 用量，累计估算 **USD 0.392519322**。

## 阶段状态与提交

| 阶段 | 状态 | 提交与报告 |
| --- | --- | --- |
| P0-A 旧机制退出 | PASS，保留既知 A04 Adapter 缺口 | `01fa1e6` [报告](Anthill_Context_Engineering_P0_A_Legacy_Removal_Implementation_Report.md) |
| P0-B 唯一 Workbench | PASS | `f7ecc21` [报告](Anthill_Context_Engineering_P0_B_Workbench_Consolidation_Implementation_Report.md) |
| P0-C 知识访问与版本 | PASS | `420bea1` [报告](Anthill_Context_Engineering_P0_C_Knowledge_Access_Implementation_Report.md) |
| P0-D Hybrid | PASS | `9230812` [报告](Anthill_Context_Engineering_P0_D_Hybrid_Context_Lifecycle_Implementation_Report.md) |
| P0-E 交付语义 | PASS | `1fae7caaa1dd5b2ba49a45508bdd3cb97b71290d` [报告](Anthill_Context_Engineering_P0_E_Delivery_Semantics_Implementation_Report.md) |
| P0-F 免费联合验收 | PASS，保留后续合同和真实性能与认知边界 | `121d49c43661b406c92d69cbeb46592961806afa` [报告](Anthill_Context_Engineering_P0_F_Integration_Validation_Report.md) |
| Group 01 | PASS 运行与复盘，实际认知 PARTIAL；角色指引整改免费通过 | `5d2f404265bf94128e395221064b27d3c3d37fdd` [报告](Anthill_Context_Engineering_Live_Group_01_Audit_and_Refactoring_Report.md) |
| Group 02 | PASS 运行与复盘，实际认知 PARTIAL；工具说明整改免费通过 | `add9bc2d0b86ce4ea1bd3e033e0582636234ecf6` [报告](Anthill_Context_Engineering_Live_Group_02_Audit_and_Refactoring_Report.md) |
| Group 03 | PASS 运行与复盘，实际认知 PARTIAL；Skill 章节整改免费通过 | `919d74aa1e0db6b1b63932974c8f0ca31978b024` [报告](Anthill_Context_Engineering_Live_Group_03_Audit_and_Refactoring_Report.md) |

P0-D 的代码和测试已在授权前提交。A–D 的阶段报告及早期 SDK 对照样本仍在工作区可读，其中报告本身属历史忽略文件。P0-F 使用一个完整生产 CLI 的合成场景，另用 Run03 真实历史回显协议验证 D4。完整历史 Q1 双侧轨迹未集中于一个免费 fixture，联合矩阵由多个可复现的生产测试组成。 [F 验收矩阵](Anthill_Context_Engineering_P0_F_Integration_Validation_Report.md)

## 六次真实运行

角色请求数包括交接前后的实际角色调用，模型逻辑轮次与 SDK attempts 可在 SQLite 和逐案索引中分辨。六次均无普通 SDK transport 重试。缓存命中 Token 是输入 Token 的子集。机械错误列只累计实际工具、Skill 或动作准入的拒绝，区分自主重复读取。

| Run | 运行基线 | 请求 Scoping/GDA/HVA | 输入 / 输出 / 缓存命中 Token | USD 估算 | NETWORK_READ / EVIDENCE_ACCESS | H 及机制 | HVA / REPORT 保存 / 送达 / GDA 修订 | 机械错误 | Scoping / 正式结果 / 停止原因 |
| --- | --- | --- | --- | ---: | --- | --- | --- | ---: | --- |
| 01 | `121d49c` | 13/9/0 | 785309 / 6660 / 289024 | 0.079305822 | 9 / 40 | 0；结尾指出重复实地址 | 0/0/0/0 | 2 | PARTIAL / ABSTAINED / NO_PROGRESS |
| 02 | `121d49c` | 7/12/0 | 697421 / 6021 / 328320 | 0.059962710 | 9 / 39 | 0；未区分 L2 和广告条件 | 0/0/0/0 | 0 | PARTIAL / ABSTAINED / NO_PROGRESS |
| 03 | `5d2f404` | 9/15/0 | 832616 / 7077 / 391680 | 0.071561640 | 8 / 43 | 2；重复实地址、核心间 VLAN 120 路径 | 0/0/0/0 | 0 | PARTIAL / ABSTAINED / NO_PROGRESS |
| 04 | `5d2f404` | 11/9/0 | 651171 / 6160 / 264704 | 0.062460162 | 8 / 35 | 0；结尾指出重复实地址 | 0/0/0/0 | 0 | PARTIAL / ABSTAINED / NO_PROGRESS |
| 05 | `add9bc2` | 8/14/0 | 735301 / 5879 / 393600 | 0.055963350 | 5 / 35 | 0；保留 L2 和广告条件 | 0/0/0/0 | 2 | PARTIAL / ABSTAINED / NO_PROGRESS |
| 06 | `add9bc2` | 10/9/0 | 674585 / 6008 / 282496 | 0.063265638 | 8 / 38 | 0；结尾指出重复实地址 | 0/0/0/0 | 1 | PARTIAL / ABSTAINED / NO_PROGRESS |

共 **4,376,403 输入、37,805 输出、1,949,824 缓存命中 Token**，缓存命中占输入约 44.6%。读取 **47 次**，均为 `READ_CLI`，归档访问 **230 次**。所有 Case 的 CORE_SW_02 均为只读对照及排除归因对象。费用按 UTC 发送所在时段的 DeepSeek 公开单价及实报 Token 估算，账户实付不可用。 [官方计费](https://api-docs.deepseek.com/quick_start/pricing/)

Q1 标准答案为 `Core_SW_01;Vlanif120;interface IP error`。Run 01、03、04 和 06 触及相同接口及重复实地址异常。Run 02 的采集得到对照侧正文，但最终没有接受该异常为机制；Run 05 主要保留广告及 L2 缺口。六次均无合法的正式配置级 RCA。标准答案确认期望对象与分类，无法为实际 Case 补足独立传播证据。

## 三组观察与整改

1. **Group 01** 两次都有可用的候选提交和委派菜单，模型反复恢复证据，没有提交 H。将 GDA 指引明确为先保存可检验的未评价候选，再围绕狭窄必要条件调查。软件回归验证原有动作和 Gate。
2. **Group 02** Run 03 在重规划时提交两个竞争机制，已有 H 的后三个正常轮次继续读取和加载知识。Run 04 仍未提出候选。改正实际工具说明对 premise 和 full_mechanism 的表述。Group 03 仍无 Goal 调用，不能据此认定新版说明改善真实委派。
3. **Group 03** 两案重复出现 Skill 目录可见的 `SKILL` 被加载器拒绝。修复后同一 SDK 公开 ID 可恢复同一知识切片，SQLite 验证一次 Skill 加载额度与随后复用。第三组后没有真实验证该修复，六次授权额度已用完。

六案 GDA 实际发送 **396,612** 原文字节，其中 **297,935** 字节属于主体自身已确认覆盖。Scoping 实际发送 **270,319**，其中已覆盖重发 **175,063**。主动恢复与有界续呈均贡献原文，不能把重复总量单独归因为其中一个机制。P0-F 的固定输入共同前缀加长，GDA 请求仍增加 4,755 字节；六案的工作台通常大于工具 Schema。真实缓存数据仅描述实际六案。历史 C6-A 约 19.4% 的缓存比例来自不同路径与时间，不能用该差值证明 Hybrid 降低成本或 Token。 [SDK 请求配对](../tmp/anthill-p0-f/sdk-comparison.json)

## 对标冻结目标架构

| 维度 | 达成情况和证据 | 下一边界 |
| --- | --- | --- |
| Scoping | 六次 PARTIAL 可用交接，明确症状、可读与归因差异、材料及拓扑缺口。未写正式 E–C–H。Run 05 对照侧材料较少。 | P0 生产交接已用；继续观察停滞和交接判断。 |
| GDA | Run 03 保存重复 IP 和隔离路径两个机制。其余五案停在检索与症状总结。六案均未进入委派。 | P1 优先收敛查询、提交和比较之间的交互。 |
| HVA | 免费生产测试证实真实 Host 派发、独立原文、REPORT 保存与回传。六案没有实际启动 HVA。 | P2 的命题自主授权和 C07 尚待实施；真实认知证据缺失。 |
| Evidence Pool | 实际 47 次只读观测成功归档，可从目录或精确范围恢复。合法权限与字节范围真实检查。大量重复恢复。 | P0 源与覆盖保护保留，减少交互摩擦需可比场景。 |
| Topology Pool | 双侧本地状态和结构均有来源，完整 L2 路径及广告传播在现场未证实。A04 Containerlab 配置标准化仍有限。 | P0 查询存在；配置来源装配需独立核查。 |
| E–C–H | 真实认识仅在 Run 03 确立两条未评价候选，合法原子保存；其他案缺乏演化记录。 | P1 认知工具与表达仍需验证。 |
| Workbench | 单一角色投影，已区分目录、正文及交付；动态内容量仍大，部分观察状态重复。 | 先在 P1 界定模型真正使用的最小信息。 |
| Hybrid | 免费测试证明折叠后合法引用和归档重水合；真实案出现反复主动恢复及续呈。 | P0 机械连续性成立，真实认知连续性未稳定。 |
| Delivery | 126 次真实 SDK 尝试均可由 SHA-256 对账，六案均有受权确认的原文或正文记录。付费案未产生真实 REPORT 可作交付观察。 | P0 交付错误与 SQLite 恢复免费通过。 |
| Function Calling | Report Gate 正反例、绑定和本轮修复的 Skill 复用软件测试通过。真实出现两次范围及三次 Skill 章节错误，委派工具未被选。 | P1 简化公开参数并检验错误纠偏。 |
| Collaboration | 固定生产三角色链跑通；六次真实观察均未签发 Assignment。 | 优先观察能否形成首个实质委派，P2 改造交付后再验证深度。 |
| Host | 提供权限、版本、持久化、实际派发和停止保护。只记录 Agent 实际提交的 H。 | P3 仍需明确正式部分诊断与系统停止的独立状态。 |
| Safety | 所有观察为只读，归因边界及预算保留，零正式 complete；免费 Gate 拒绝局部、未送达、旧机制及反证绕过。 | 现有 C07 最终反证交付缺口留 P2。 |
| Engineering | A 旧机制退出，E 在既有 Trace 持久化 SDK 确认，实验工具独立记录传输。原有未提交文件未入新提交。 | 无新知识池、Manager、Agent 或运行时。记录工作台冗余和后续简化。 |

## 最终判断与剩余决策

1. **P0 工程完成。** 定向与全量免费验收达到现行合同。历史格式按原版本只读审计。
2. **生产软件在此次边界内稳定。** 六案完成运行、审计及停止，原始材料和权限保护可核查。真实 HVA 路径未被触发，生产认知链整体稳定性证据不足。
3. **真实调查不够顺畅。** 六案都能找到真实材料和症状；重复检索常压过保存候选和选择判别调查。
4. **独立认知闭环尚未证明。** 免费链路证明功能可用，六个真实 Case 无 Goal、Assignment、REPORT 或采纳。
5. **可信的配置级 RCA 尚未证明。** 异常匹配和候选机制有诊断价值，但案例级因果解释与独立 Gate 没有达成。
6. **未观察到架构走偏。** 修改聚焦 SDK 交付追溯、Tool/Skill 接口与通用角色指引。没有恢复旧工单、加入 Q1 专用提示、扩大额度或弱化安全门。
7. **建议先进入 P1 的最小认知原语及 Function Calling 消费闭包。** 在冻结输入中验证模型能否从已交付事实及时保存候选、区分竞争机制并发出一次可核验的 Goal。现有实测瓶颈出现在任何 HVA 调用之前。P2 仍需处理命题授权、首次交接 Read Gate 和 C07；P3 的正式部分诊断和终态不应提前替代当前停止语义。
8. **需人工决策。** 是否批准下一阶段 P1 的工具及工作台公开接口变更；是否另外建立能区分广告收发与地址归因的受控观测场景；是否为下一批真实验证另行授权固定输入、Provider 费用和成功边界。

## 版本、校验与实验索引

- 最后一次真实运行 Run 06 的提交为 `add9bc2d0b86ce4ea1bd3e033e0582636234ecf6`，实际包 SHA-256 为 `e458fc965edd90a8cc42149eb748d9a0605f9c48d35cd071e27904d691163ad2`。
- 最终代码提交为 `919d74aa1e0db6b1b63932974c8f0ca31978b024`，最终实际包 SHA-256 为 `4fe1c5df199c85e95edb3390568407b7db60100ea5d18d958d032bfc517a821a`。后续综合报告提交只添加文档。第三组后的 Skill 修复只通过免费验证。
- 实际包指纹来自保留用户既有 repair 文件删除的工作树。既有 `.gitignore`、repair 删除和未跟踪历史资料继续独立保留。
- 六案累计索引 SHA-256 为 `526feaa6901d31186e3c202fad49c418233fbb14daca192e06e759af60eb9481`。逐案含 Case ID、状态、SQLite 和 Trace 校验和、SDK 请求和响应索引、尝试及用量。所有原始目录仍独立保留。 [累计索引](../.anthill/ctbench/20261208-context-engineering/final-index.json) [实验目录](../.anthill/ctbench/20261208-context-engineering) [最终免费结果](../tmp/anthill-group-03/final.log)

六次真实运行已完成，后续阶段和付费运行均未启动。
