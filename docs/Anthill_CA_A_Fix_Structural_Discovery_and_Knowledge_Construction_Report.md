# CA-A-Fix · 结构发现与知识构建

## 结果

Fix-A、Fix-B、Fix-D、Fix-E 完成实现和生产链离线验证。Scoping 能区分已知拓扑与授权目录，只交接轮收到真实触发器和经过复核的材料。CTBench 使用可信平台清单接入既有 VRP 提取，确知格式的宽表仅产生带来源的局部结构。Fix-C 以定向回放和暂缓修改生产计数完成。

受控回放证明了负查询之后继续调查、解释已有材料、复查新结构和交接的可行性。真实 Scoping 是否会自主减少重复查询并作出更准确的交接，需要通过准备好的三个独立 Q37 运行检验。原文预览降低单轮发送量，定点恢复和再次核验也可能消耗归档扫描。真实 Token、停滞和成本差异待复验。

## 基线与指纹

开工 HEAD `0f2e24eb8491e3feaef244004ded72c2ef53bc1b`，实际包 SHA-256 `c503c53a8429e8a6f7e497e0b5461c0f2fd0eec300847e4c72e6f5f7c42caa36`。活跃工作区原有的实验入口、归档、Skill 测试和 Repair 改动仍保留在原处。Fix-A 将已有的部分 Prompt 和工具说明纳入当前阶段。

| 当前检查项 | 指纹或值 |
| --- | --- |
| 生产包 SHA-256 | `31e7d9930b4b38a39ec493b514c150503a78bd6307093922177d8f8bca4b4a8b` |
| Scoping 定义 | `diagnosis.scoping v19` |
| Scoping Prompt SHA-256 | `451e42540f8ea9d6b05c44d248d435971f458dbea6d73a711eb360db83f4c7d0` |
| 开场 SDK 工具定义 SHA-256 | `a74dc43c776b1544d6e1a5c5bd1a1d07bace16d462ac4963efa2e84053035ddd` |
| Skills 文件摘要 | `37ae21bb7833eabc71faea78f5a2976623fde22ccb08e1963fd6aa2fa5c164e3` |
| 当前入口 SHA-256 | `fd78db621f64b696c567b2e23d3a2c94ee0177d27e4c569ab25f98d215568be5` |
| Q37 目录和授权 | 47 台，题面及命令目录摘要与 CA-A 历史配置相同 |
| 初始 Scoping | 8 模型调用、8 读取、24 证据访问、24,576 B 首次交付、180 s |
| Case | 36 模型调用、24 读取、64 证据访问、131,072 B 首次交付、64 MiB 归档扫描、2 Scope Pivot、600 s |

指纹采用当前加载源码和实际 SDK 开场工具 JSON。复验前核对冻结配置中的运行包、入口、Prompt、工具、Skills、平台清单和回放目录。原始 CA-A 三次运行及较早 Q37 档案保持只读。历史验收参考为 CA-A 预检 46 项、R2-Closure 全量 1374 通过和 1 跳过。 [复验冻结配置](../.anthill/ctbench/ca-a-retest/plan/frozen.json)

## 各工作包

| 工作包 | 实施及验收 | 阶段报告 |
| --- | --- | --- |
| Fix-A | REPLACE 查询解释与 Scoping 调查措辞。原 `FIND_ADDRESS` 空结果仍使用地址候选解释。现在明确当前权限、适用投影及路由上下文内无已知拥有者。`LIST_DEVICES` 明示局部拓扑设备。候选、授权、版本和复用沿用。 | [结构发现](Anthill_CA_A_Fix_A_Structural_Discovery_Report.md) |
| Fix-B | REPLACE 只交接 SDK 投影。三份历史终轮均为 0 B，修复后均携带 1,813 B 和 NO_PROGRESS，至少还有 2 次模型调用及 3 次读取。较早 Q37 的 MODEL_BUDGET 关闭轮保留有界接口表和空检索。 | [终止投影](Anthill_CA_A_Fix_B_Return_Only_Knowledge_Projection_Report.md) |
| Fix-C | DEFER 计数变更。Run 01、03 第四、五轮 INCREMENT，首次 Skill 正文在第六轮才确认。模拟容量裁剪证实 LOADED 无法保证交付，多个不同正文可连续产生纯 Skill RESET。 | [Skill 时序](Anthill_CA_A_Fix_C_Knowledge_Delivery_and_Progress_Report.md) |
| Fix-D | EXTRACT 真实接口表和 VRRP 材料。有可信配置的 CORE 复用 VRP 提取，通用 AGG 宽表只记录本地状态及已报属性。沿用原始 Evidence 和字节定位。 | [拓扑提取](Anthill_CA_A_Fix_D_Deterministic_Topology_Extraction_Report.md) |
| Fix-E | REPLACE 交接 Prompt。Scoping 表达已报属性、候选解释、已建立结构及未决边界，保留合法 PARTIAL。共享工作台的交接预览选项限 Scoping，HVA 原终止投影通过回归。 | [联合生产链](Anthill_CA_A_Fix_E_Grounded_Handoff_and_Integration_Report.md) |

历史 Q37 的 20,589 B AGG 接口表原生产提取为零，并曾一次全量投影。修复后相同完整归档各得 252 个带字节来源的接口节点，地址列没有有效地址。自动投影每份 4,096 B，Mock 另恢复表尾 80 B。CORE 的 `10.1.110.253` 复查返回 `Vlanif110` 并保留相应原文行，VRRP 运行状态和虚拟地址由各自已读材料支持。合成补图分支演示了未知 CLI 中可合法提交接口和 `NEIGHBOR_REPORTED`，真实 Q37 未观测到的跨设备路径依然开放。

## CAF 验收矩阵

共同生产者为 CTBench/Gateway、Host 归档及 Scoping 生产工作台，实际消费者为 SDK、SQLite 恢复及获授权的后续角色。各阶段报告列出源码入口、测试命令和 Trace 断言。

| CAF-T | 验证与结果 |
| --- | --- |
| 01–04 | 历史负查询和 `test_scoping_refines_an_address_from_delivered_material_after_empty_query` 核对 SDK 工具语义、局部未知、关系列表和结构路径反馈。通过。 |
| 05–08 | 历史受控续演、同一地址的新结构复查、非种子 AGG 读取、v19 Prompt 进入 SDK。通过。 |
| 09–14 | `test_archived_scoping_closing_request` 和回执权限用例核对真实触发器、扣费前余额、活跃原文、空搜索与邻接结果、允许动作。通过。 |
| 15–18 | `test_scoping_skill_delivery_and_progress` 区分搜索、加载、容量裁剪、实际交付与继续行动。当前有限资源和计数行为验证通过，新 FREEZE 暂缓。 |
| 19–25 | `test_q37_attested_vrp_and_wide_tables_with_exact_sources`、已有 VRP 回归及宽表部分提取用例，覆盖可信平台、未知平台原文、CORE/AGG 样本、上下文、多地址及来源。通过。 |
| 26–28 | AGG 完整归档、预览和尾部定点恢复，核对实际字节及确认范围。通过。 |
| 29–32 | 未知格式补图，共享合法关系目录，v19 Prompt 结构证据边界及 PARTIAL 持久化。通过。 |
| 33 | 三次实录前缀分别重建负查询和终止轮。通过。 |
| 34 | R1/R2/R2-Closure 和 S5/S6 联合回归。通过。 |
| 35 | 冻结配置与历史实际账本比对，GDA/HVA 权限、收尾和独立报告回归。通过。 |
| 36 | HTTPX 和 HTTPX2 审计均为零外部尝试。真实 Provider 0 请求，费用 USD 0。通过。 |

首轮全量回归发现 14 例 HVA 收尾原文被意外保留，以及 1 例 Scoping 配置成员关系提示被改写后不够明确。Fix-E 将 Scoping 回显行为限定到对应调用，恢复原 HVA 语义和 Scoping 证据边界。修正后的 81 项定向联合验收通过，另有 8 项历史续演及终止轮验收通过。

## 回归与 checkpoint

| 批次 | 结果 |
| --- | --- |
| Fix-A | 74 通过 |
| Fix-B | 148 通过 |
| Fix-C | 24 通过 |
| Fix-D | 60 通过 |
| Fix-E 联合定向 | 81 通过，补测 8 通过 |
| CA-A 原预检九组 | 47 通过 |
| R1/R2/R2-Closure、S5/S6 | 59 通过 |
| 全量免费回归 | 1391 通过，1 跳过，0 失败，耗时 281.49 s |

唯一跳过项是需要实际 Containerlab 的 `test_live_lab_discovery`。全量复测启用历史 Q37/Q1 回放，HTTPX 与 HTTPX2 外部尝试各 0 次。 [请求审计](../.anthill/ctbench/ca-a-fix/free/regression-final-http.json) · [JUnit 明细](../.anthill/ctbench/ca-a-fix/free/regression-final.xml)

```bash
ANTHILL_STABILIZATION_Q1_REPLAY=1 \
ANTHILL_R1_Q37_ARCHIVE=.anthill/ctbench/20261209-082017-Q37 \
ANTHILL_R1_Q1_ARCHIVE=.anthill/ctbench/20261209-005213-Q1 \
OPENAI_API_KEY=anthill-free-regression .venv/bin/python \
  .anthill/ctbench/ca-a/free-preflight/guard-sdk-transport.py \
  .anthill/ctbench/ca-a-fix/free/regression-final-http.json -q --tb=short \
  -o junit_family=legacy --junitxml=.anthill/ctbench/ca-a-fix/free/regression-final.xml \
  --basetemp=.anthill/ctbench/ca-a-fix/free/regression-final
```

Git checkpoint 按工作包依次为 `18a9765`、`834766a`、`dedf7f2`、`f6940c0`，以及包含本报告的 Fix-E 提交。Git diff 空白检查、修改文件编译和新增集成测试的 Ruff 通过。既有 `test_scoping_topology_update.py` 的四项 F401 在开工 HEAD 和当前版本均复现。

## CA-A-Retest 准备

已准备三组命令及冻结配置。保持 Q37、生产 Scoping-only、`deepseek-flash`、temperature 0、thinking disabled、输出上限 6,000 tokens 和原资源保护。三组目录为 `.anthill/ctbench/ca-a-retest/run-01` 至 `run-03`，保留给 CLI 独立创建。实际 CLI 预检用 Mock 走生产只交接保存和 HTTPX2 审计，单次上限 8 个 Scoping 发送，三次合计最多 24 个。 [运行 01](../.anthill/ctbench/ca-a-retest/plan/run-01-command.txt) · [运行 02](../.anthill/ctbench/ca-a-retest/plan/run-02-command.txt) · [运行 03](../.anthill/ctbench/ca-a-retest/plan/run-03-command.txt)

真实复验重点记录首次负查询后的选择、非种子调查轮次、结构增长与后续重用、交接的证据强度，以及任务手头仍未建立的边界。结案分别比较真实触发器、剩余预算、原文交付、归档扫描、Token 和费用。三次均独立执行和复盘。当前只准备配置，实际运行待授权。
