# Anthill P3.0 Resource Budget Realignment — 实施报告

## 1. 基线与保护

- 实施分支 `refactor/resource-budget-realignment`，独立 worktree；基础提交 `7a73e7d3855c6861ed6bfe527e6866a5926098c9`。从 `feat/repair` 复制先前已经验证的 CTBench 配置与宽拓扑改动作为基线，未复制用户的 HVA Prompt 实验改动、`.gitignore`、未跟踪 GDA 研究材料或真实 `.env`。此隔离基线 package SHA-256：`29885b9fec50d68b8e6194866114d349c135a8e751e8652e509eb0e8a399f9ad`。
- P3.0 生产候选 package SHA-256：`40731050e378190a09e66953c980ea4f34bddd2647c33a69f382abf3a1672096`。全仓清单/源码与测试 SHA 独立记录于 `.anthill/p30/p30-release-manifest.json` 及结果文件。
- 原 `feat/repair` 状态 SHA `563b5af103670af3f77934b665b1ff41e257af5bddb0c3670b11e8cb49d1daab`，追踪差异 SHA `b68b3f5175cdd554d606f73253b00748cdedd83b9f1e983633e17e56e7064031`，实施前后复核一致。历史夹具从 P2.7 已核定的本地副本读取/复制；未修改原始网络、模型或 CTBench 运行档案。按 P2.7 原清单复验 3,937 个原始归档文件均匹配。

## 2. 生效策略与消费者

| 项目 | 新默认 / 保留值 |
| --- | --- |
| Case `NETWORK_READ` / `EVIDENCE_ACCESS` | `None` / `None`，仍逐项记录实际消耗。Initial/Directed Scoping 也不再默认设置旧的读/访问次数上限；仍可显式设有限角色上限。 |
| Case `LLM_CALL` | 36；保留收尾保护、初始和嵌套模型调用边界及 GDA 后继决策。 |
| HVA | 端到端默认无独立规划轮次/调用次数硬门；按有限 Case 余额签发实际租约并至少给 GDA 保留一次决策机会。历史有限 HVA 策略可显式选用。 |
| 字节 | Case 归档扫描 64 MiB、累计首度原文交付 128 KiB、Anthill 默认输入门 2,000,000 B 不变。旧显式 Scoping-only 研究路径的专用资源合同不扩展到端到端。 |

- `application.py` / `evidence_access.py`：默认资源策略、证据资源类别 `ACCESS_RESOURCES` 与实际计量分离；下游不再使用默认值字典推导资源种类。Case 构造仍支持显式有限额度。
- `contracts/goals.py` / `budget.py` / `verification_admission.py` / `verification_host.py`：`ResourceQuota.limit` 原生使用 `int | None`；分配时按父级可分配余额约束子申请。现有 ledger/SQLite JSON 支持已分配不限额的空值，结算仍为整数。普通单项预留仍要求正整数；资源未分配拒绝，不把 `None` 用作权限授权。无新表、Manager 或通信原语。
- `scoping_runner.py` / `verification_runner.py` / `planner.py`：子账本保留 `None`，HVA 和嵌套 Scoping 共用现有租约，不能重复向 Case 提交同一执行。未分配的资源不能打开工具，额度为零时保留真实拒绝。显示和工具判断不用真假值把 `null` 当耗尽。
- `context_pack.py` / `context_projector.py` / `epistemic_history.py` / `diagnosis_read.py` / `dynamic_scoping.py` / `read_coordinator.py` / `turn_admission.py` / `session.py`：余额、读准入、工作台、确认及认识记录携带 JSON `null` 而不是 Infinity。变化仅限资源字段与门控，不改认识评价合同。旧代码中原有 `available()` 数学适配仍供历史受限字节/调用操作等使用；P3.0 新的读/访问额度及租约不用浮点或大数充当不限额。
- `scripts/run_ctbench.py` / `.env.example`：端到端消费目标默认，不把宽拓扑、Scoping 调查额度或 HVA 研究开关串成一个模式。不向用户本地运行环境写任何新设置。
- 旧测试迁移：CA-A 原始切点显式声明历史有限配置；实时默认断言改验 `null` 及真实第九读；C3 测试继续校验正式 HVA REPORT、RCA 与恢复。未修改 Prompt、E–C–H 结构、SCP 或认知策略。

## 3. 父子租约及真实执行

| 父可分配 | 子申请 | 实际签发 |
| ---: | ---: | ---: |
| None | None | None |
| None | 10 | 10 |
| 20 | None | 20 |
| 20 | 10 | 10 |
| 0 | None | 0 |

缺少资源键不签发，直接尝试预留该键会拒绝；零与不限额在 Assignment、Case ledger、SQLite 重读和 Wire 保持区别。受控矩阵验证幂等结算。

真实生产 Host + Mock SDK + 合成 CTBench read gateway + 独立 SQLite（专项提高 Initial 角色的模型轮数至 30，未改变整个 Case 的 36 次调用额度、默认读/访问配置或字节额度），`test_p30_resource_crossing.py`：

| 运行 | 模型实际调用 | 真实 Mock 读取派发 | 证据账本 | 其中不同显式归档搜索 |
| --- | ---: | ---: | ---: | ---: |
| 默认不限次 | 28 | 26 | 101 | 75 |
| 显式 Case 24/64 | 27 | 24 | 64 | 47 |
| 显式角色 4/8 | 7 | 4 | 8 | 5 |

默认 101 次包含 75 个不同、实际执行的显式归档搜索与 26 个材料恢复；不把证据工作台展示误计为搜索。显式 Case 历史额度实际产生 `NETWORK_READ_BUDGET_EXHAUSTED` 与 `SKIPPED_BUDGET_EXHAUSTED`，角色门产生 `SCOPING_NETWORK_READ_LIMIT`；均不派发或扣减越额动作。模型 Wire 显示 `NETWORK_READ:null`、`EVIDENCE_ACCESS:null`，正式 PARTIAL、本地提交与 SQLite 一致。

`test_p30_nested_resource_budget.py` 生产路径从 GDA 到 HVA，再到 Directed Scoping。越权读取被拒且不扣减；随后合法读只进 Case 账本一次；重复证据查询显示 `REUSED_QUERY`，消耗一个证据访问计量、零额外归档扫描和零额外设备读取。子 REPORT 送达真实 HVA、HVA REPORT 送达 GDA。零读且无合法证据时是 `NO_AUTHORIZED_VERIFICATION_PATH` 的 Host STATUS，不伪造 Assignment、REPORT 或 Receipt。

## 4. 字节资源专项（未改限制）

- `ARCHIVE_SCAN_BYTES` 以字节计，对受计量的归档读取按实际扫描量计。为了校验一个局部片段，常需要读及校验整块捕获；不要拿返回窗口长度估算扫描成本。它不是所有磁盘 I/O 的总和，某些有单独界限的完整性检查不在本计量内。
- `MODEL_RAW_BYTES` 以字节计，每个独立主体首次确认交付的有效非损失范围取并集，另计首次交付的路由投影。Scoping、GDA 与各 HVA Assignment 的交付身份不同；因此同一份原文首次交付给另一主体仍会扣 Case 额度。GDA 在同一主体下重投已确认范围不重复扣首度交付；恢复虽可能是零首度字节，仍可能需要扫描。缓存命中且无后端执行的搜索不重复扫描。
- Case 字节余额由角色共享；HVA 分配是对 Case 字节额度的租约，嵌套 Scoping 在同一 HVA 租约内执行，另留父级 2 MiB 扫描及 4 KiB 原文。单轮在场原文（通常 32 KiB）和 HTTP 输入门另行核算，不等于上述累计额度。
- 有实际反例：历史 Q37 `20261211-223926-Q37` 的原文首度交付达到 **131,072 B**，扫描只用 **2,409,382 B**。GDA 部分 RIB/接口，新向 HVA 交付的 OSPF [0,1842) 被标 `MODEL_RAW_BYTES_EXHAUSTED`。部分已确认材料仍可零首度字节重投，HVA 仍提交了 REPORT；不能把整案结果归咎于字节门。
- 嵌套离线算例：父 HVA 剩 1.5 MiB 扫描／3 KiB 首投，本可负担两个 250,000 B 扫描及 1,024 B 切片；当前 2 MiB／4 KiB 父级预留让子两项实际可用都为零。它是资源分配门槛，不是授权变更。子层确有提前失去合法材料机会；本轮按指令只记录，建议另议自适应预留和恢复成本。
- 扫描不足可在读取归档前拒绝；首投额度不足拒绝新增窗口，已确认窗口在授权和扫描/工作集允许时仍可恢复。HVA 入场无足够原文字节或无可执行调查路径时，生产可返回有原因的 STATUS，不视为机制证伪。授权、来源校验、真实 SDK/Provider 容量都是安全边界；累计首投限额及上下游切分是独立策略，不等于正确性保证。

## 5. T01–T12 与交付状态

| 编号 | 状态与证据 |
| --- | --- |
| T01 | 通过：默认次数策略实际 26 次 Mock 网络读取。 |
| T02 | 通过：75 次真实后端归档搜索，含自动材料恢复账本记 101 次。 |
| T03–T04 | 通过：五种签发矩阵，包括有限→不限请求夹为有限、父不限→有限／不限、显式零。 |
| T05 | 通过：HVA 和嵌套 Directed Scoping 的实际 Wire、独立正式 REPORT、SQLite 一次结算。 |
| T06 | 通过：Case 24/64 与更小的角色限制保留，各自实际拒绝反馈独立。 |
| T07 | 通过：缺键拒绝、零不签发调查或无合规路径 STATUS、None 可执行并计量；SQLite 验证签发、重读、实际用量和幂等提交。 |
| T08 | 通过：不限额嵌套实际拒绝越权且零扣；同版撤权、旧版本、不合格来源和证据分割/接收者校验继续通过。 |
| T09 | 通过：默认 Case 的 36 次上限断言、既有收尾预留与父接续负控通过；有限 32 次 Case 的 23 轮 HVA 生产 Mock 仍按期提交 REPORT 并回到 GDA。 |
| T10 | 通过：按实际派发计网络读取；缓存复用不重复设备读取/扫描；实际访问记一笔，HVA 和嵌套不对同一次执行重复结算。 |
| T11 | 通过：正式 HANDOFF/REQUEST/REPORT、原 C07/C09/RCA，低归档前后边界及历史准入回归。 |
| T12 | 通过：最终同版默认全仓，完整清单 1,977；**1,914 通过、63 跳过、0 失败、0 错误**。 |

最终全仓按测试模块拆为七份互不重叠的集合，在同一生产与测试指纹下运行。指纹前后均为 `fef89171f980aa9f14590c4415d3c80b5983fe24126bc866e0ea375587cc1b28`；七份均返回 0，见 `.anthill/p30/p30-release-{manifest,result}.json`、各份 XML 与日志。前序候选的失败未计入最终统计：识别并修复了 nullable 余额的比较/加法（包括历史限额后端），旧有限回放显式固定旧策略，Receipt 安全测试改验实际账本增量。一次高并发候选超时已保留；未放宽 600 秒 Case 时限，最终同版 23 次 HVA 回归和独立复测均通过。63 项跳过均仍来自既有可选私有回放、测试矩阵不适用组合及需真实 Containerlab 的用例，无新增 skip 或 xfail。专项与全仓有重叠，不相加。

没有启动真实模型、真实设备、Cognitive Reasoning 新整改；不推送、不合并。保留独立工作树和测试证据，等待确认。
