# Anthill P4-A · CTBench Q1 Scoping 前置检查

2026-12-06 · **P4-A 检查完成** · **P4-C 准入 HOLD** · 真实 Provider 请求 **0**

## 冻结基线

P4 唯一代码基线为 `eaf8f98eab51187916f356d5f1bd1cb688900a8b`。该提交冻结 P3 规格、实施报告和仓库职责。生产代码、运行时 Prompt、测试与实验脚本沿用 `adb9d2959f83c0a24c8c4397c5b9ab2028518ade`。P3 软件验收合并覆盖 2,181 通过、7 历史失败、1 跳过，新增失败 0。真实 Agent 验收留待 P4。 [P3 实施报告](Anthill_P3_Scoping_Agent_Execution_Realignment_and_Simplification_Implementation_Report.md) · [冻结清单](../.anthill/p3-finalization/frozen/manifest.json)

## 环境、授权和身份

2026-12-06 20:14（UTC+8），已运行的本机静态回放服务 `http://127.0.0.1:8030` 的健康与 Q1 清单接口均返回 HTTP 200，后者报告 **47 台**，规范化后无重名。唯一经过现场回放 HTTP 的 CLI 正例是本次 Mock 轨迹中的一条接口读取。环境提供预采集 CLI，结论限于该静态采样。 [健康与完整设备清单](../.anthill/ctbench-scoping/p4-a-preflight/loopback-health-inventory.json)

| Case 规范设备 | API 原始名称 | 观察 | 故障归因范围 |
| --- | --- | --- | --- |
| `CORE_SW_01` | `Core_SW_01` | Q1 目录的 `READ_CLI` | 在范围内 |
| `CORE_SW_02` | `Core_SW_02` | 同上 | 用户排除 |
| 其余 45 台清单设备 | 见清单 | 无 Case 读取授权 | 无 |

两个授权设备各有七条命令，`display vrrp verbose`、`display ip interface brief`、`display interface brief`、`display vlan`、`display ospf peer`、`display ospf lsdb`、`display current-configuration interface Vlanif120`。仓库的静态服务代码与捕获文件在进程内逐条验证 14 项，全部返回成功，两个接口配置块各能唯一定位。Case 的结构化操作仅 `READ_CLI`，`allowed_config_sections` 为空。网关对获准的接口配置命令提取原捕获中 Vlanif120 段，完整 HTTP body 只在受限审计归档。 [进程内命令核对](../.anthill/ctbench-scoping/p4-a-preflight/repository-server-command-matrix.json) · [Gateway 和配置投影](../src/anthill/ctbench/session.py)

磁盘上两端都有 LLDP 原始捕获。两份 brief 回显的名称可与清单的 `Core_SW_01/02` 做大小写规范化对照，并各自报告相同的对端端口标识 `GE1/0/1`、`GE1/0/2`。这是预检人员离线比对的结果。正式工具目录不含 LLDP，CTBench 只提供 `READ_CLI`，Case 的 `endpoint_aliases` 为空。当前 P2 的受信别名要求匹配已提交的 `READ_LLDP_NEIGHBORS` Observation、报告方、远端设备与端口、配置 epoch 和有效期。名称可对应的目录与离线两个回显无法在当前 Case 中建立该见证。正式验收应允许相应互联身份、VLAN 承载路径及实际转发条件保持未知。若以可信物理链路为硬性验收项，需另外授权提供正式的 LLDP 采集和 alias 来源。 [离线 LLDP 与身份核对](../.anthill/ctbench-scoping/p4-a-preflight/preflight-checks.json) · [P2 身份适用性](../src/anthill/network/topology_query.py#L182)

## 正式入口和免费回放

本次以 `--offline` 运行现有实验入口。它替换模型 HTTP transport，保留生产 Application、Host、CTBench Gateway、Evidence、Topology 与 SQLite。三次 Mock SDK 请求依次选择读取、提交和返回。一条 1,353 B stdout 在只读重开后与归档摘要、确认 receipt、仓库捕获经服务器规定前缀后的内容一致。状态库持久化一条 Observation、一个拓扑节点和 `PARTIAL / RETURN_RESULT`，Case 状态 `ABSTAINED`。实际计量为 1 次静态 CLI 读取、1 次 Evidence Access、4,059 B Archive Scan 和 2,706 B Model Raw。GDA、HVA、Repair 及外部 Provider 均未启动。 [Mock SDK 请求与工件](../.anthill/ctbench-scoping/p4-a-preflight/offline-production-wire) · [核验记录](../.anthill/ctbench-scoping/p4-a-preflight/preflight-checks.json)

以下命令仅供 P4-C 另行授权后使用。运行目录须尚不存在，使用新的 Case 和 SQLite，保留预检与正式实验的初始状态隔离。

```sh
git diff --exit-code eaf8f98eab51187916f356d5f1bd1cb688900a8b -- src scripts tests CTBench_question pyproject.toml uv.lock
.venv/bin/python tests/integration/run_scoping_experiment.py \
  --approved-q1-live \
  --server http://127.0.0.1:8030 \
  --run-dir .anthill/ctbench-scoping/p4-c/q1-scoping-once
```

每次派发前和收到响应后，脚本写入编号 `wire-*.json`，记录实际请求、响应、字节、摘要和调用阶段。正常退出保存 `trace.json`、`final.json`、`topology-pool.json`、`handoff.json` 及 v10 SQLite 和哈希归档。若进程提前中断，已有逐请求文件和已提交的 SQLite 状态仍可审计。此时不能指望正常退出后生成的汇总文件。

## 初始模型输入和盲测

冻结生产入口的首个 SDK 请求为 **26,880 B**。包含 Scoping 系统提示、通用静态回放说明、原始公开 Q1 题干、一个 VRRP dual-master 症状、两台设备种子和已核定约束。初始图为空，初始无 Observation、已交付原文及 Skill 正文。Skill 目录列出 `diagnostic.vrrp`、`diagnostic.l2_adjacency`、`diagnostic.l3_reachability`、`diagnostic.routing`、`diagnostic.ospf` 和标记 PLATFORM_MISMATCH 的 `vendor.frr`。可用工具为 `read_cli`、`load_skill`、`submit_topology_update`、`return_result`、`inspect_evidence`、`query_topology`。确定性解释足够，三个 SDK 请求均属调查阶段。

实际请求逐一核查，未出现标准答案完整行、Benchmark 评估字段、历史输出、LLDP 预检材料或凭证。公开题干原样保留，其中的最终 RCA 格式、类别和示例也在模型可见的 `question` 字段里。这与 A2 角色投影实验的输入有差异。若 P4 准备沿用同一公开题干，验收解释应保留这个变量。如果要求角色专用任务文本，需在 P4 契约中另行冻结并复核实际请求。 [首轮 SDK 请求](../.anthill/ctbench-scoping/p4-a-preflight/offline-production-wire/wire-001.json)

## 建议配置和计费边界

建议沿用同一 DeepSeek 端点和 `deepseek-flash`、Thinking disabled、temperature 0、每请求最多 6,000 输出 token。检查确认本地所需凭据和端点配置存在。认证、余额、实际计价及服务端是否接受该模型仍需在授权时核定。本轮未访问 Provider。可沿用现有独立入口的保守资源配置：

| 资源 | 当前入口的值及实际含义 |
| --- | --- |
| Provider 派发 | Case 总计最多 10，含可能的解释和重试。记录钩子额外拦截越界请求。SDK `max_retries=0`，生产 Scoping Runtime 单轮可对可重试传输故障补发 1 次，照常计量。同场景确定性解释未发起模型调用。 |
| 请求大小与输出 | 实验钩子上限 200,000 B HTTP body。累计请求的输出上限为 60,000 token。可选 `ANTHILL_MODEL_CONTEXT_TOKENS` 控制本地上下文估算，线上真实输入 token 随实际请求与 Provider 分词变化。 |
| 读取与证据 | 10 次 CLI、24 次 Evidence Access、Archive Scan 和累计 Model Raw 各 192 KiB。单个原文窗口上限 4,096 B。`experiment.json` 的 8 KiB working-set 字段仅为历史元数据，脚本未将其传作可执行限制。 |
| 时间 | Case 与局部配置 480 s，SDK 使用剩余时间与单次限额的较小值。回放 HTTP timeout 默认为 10 s。 |
| 费用 | 当前脚本限制请求、字节、输出 token 与时间。它没有按货币实时拒绝派发的能力。建议按确认后的模型单价和缓存未命中口径计算运行上限，并使用 Provider 项目硬限额（如适用），或在 P4 契约中明确接受当前资源限额下的费用估算。 |

历史同模型的一次独立生产实验用了 5 次请求，输入 101,054 token（其中 27,136 缓存命中），输出 5,635 token。这是历史计量样本，正式 P4 的输入体积与实际费用仍需逐次记录。 [既有 SDK 请求](../.anthill/ctbench-scoping/q1-cleanup-live-20261206-provider/)

## 准入判断

**生产链路可以承载一次受控的 Q1 Scoping-only 真实验收，当前仍为 HOLD。** P4-C 需要设计者确认正式题干、有限覆盖下的验收标准、模型、重试与费用上限，并单独授权一次运行。用现有命令和权限时，未确认互联应作为未知计入验收。若完整的可信物理连接是硬性门槛，当前 Gateway 与 alias 来源构成具体阻塞。若费用必须通过脚本实时按货币封顶，当前执行入口也需要单独确认的解决办法。P4-A 累计真实付费 LLM 请求为 **0**。
