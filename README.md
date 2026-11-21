# anthill（证据驱动的网络 RCA 原型）

只读网络采集（L2）支持接入**已经部署并运行**的 Containerlab 实验：诊断程序通过目标
Docker Engine 发现节点，在目标容器内执行固定模板的 FRR 查询，再把结果接回现有
`GatekeepingReadGateway` / `ObservationRecord` / 能力解释链路。

## 接入已部署的 Containerlab 实验

诊断侧**不部署、不重建、不销毁**拓扑。顺序必须是：先在目标 Engine 上部署实验，
再让诊断入口连接到同一个 Engine。

```bash
# 1. 部署（拓扑由 Containerlab 负责；本仓库不执行这一步）
containerlab deploy -t configs/containerlab/ebgp-evidence-p0/topology_f1.clab.yml

# 2. 配置诊断侧
cp .env.example .env
# 编辑 .env：实验名、endpoint、可选的 Engine ID

# 3. 只读冒烟：核对 Engine / 实验名 / 节点清单
uv run python -m anthill.network.lab_smoke

# 4. 读取 BGP 邻居摘要（可选）
uv run python -m anthill.network.lab_smoke --summary
uv run python -m anthill.network.lab_smoke --device CE --route 10.10.10.0/24
```

### `.env` 与代码的对应关系

| 环境变量 | 代码 | 说明 |
| --- | --- | --- |
| `ANTHILL_NETWORK_MODE` | `LabEnvironment.from_env` | 目前只接受 `containerlab`，其他值明确报错 |
| `ANTHILL_CONTAINERLAB_NAME` | 同上 | 必须等于拓扑 YAML 顶层的 `name`，用于匹配 `containerlab=<实验名>` 标签 |
| `ANTHILL_DOCKER_ENDPOINT` | `DockerExecTransport` | `unix:///绝对路径`（含 Colima socket）或 `ssh://server4` |
| `ANTHILL_DOCKER_ENGINE_ID` | `LabEnvironment.connect` | 可选；设置后先 `docker info --format '{{json .ID}}'` 核对，不一致直接失败 |
| `ANTHILL_DOCKER_CLI` | `DockerExecTransport` | 可选；Docker CLI 路径，默认走 `PATH` |

启动时先读取仓库根目录 `.env`，再由进程环境变量覆盖同名键；不需要 `--env-file`。
解析交给 `python-dotenv`（支持 `export`、引号、`${VAR}` 展开）。

### 诊断入口（CLI）

入口只做“解析 → 校验 → 调用应用 → 展示”，不判断 RCA 语义、不读设备、不拼最终答案。

一次 `diagnose` 的初始化顺序是固定的：

```text
Question u
  -> DraftInterpretation  u -> (ĝ?, π̂_u, ω̂, η̂)    # 确定性规则，允许症状为空
  -> 连接已部署实验                                   # 可信节点清单
  -> ResolvePolicy        π = f(π_host, π̂_u, C_t)   # 真实授权，用户限制只能收窄
  -> [有缺口] ScopingAgent.interpret                 # 自然语言兜底（可选）
  -> TaskContract         K_core = (g, π, ω, η)
  -> InitializeScope      ρ_0 = f(g, η, π)           # 症状驱动，不读 Claim Plan
  -> CaseRecord
```

自然语言 Question **不要求确定性规则全部解释完**。规则只负责有明确标记的部分
（症状词、字段列表、原因闭集、`exclude / 不要查找故障`），剩下的缺口
（缺症状、对象名绑定不到实验设备、提到格式但没给字段、有约束措辞但没对象、
推断不出协议域）由 `detect_gaps()` 报告：

- 缺症状是**阻塞**缺口：没有配置 Agent 时直接拒绝，并给出缺口码；
- 其余是提示性缺口：没有 Agent 时只写进 `notes`，不阻止初始化。

Agent 的输出只能补候选，不能扩大授权：`ScopingAgentProposal` 里没有
`readable_devices` / `allowed_operations` 字段；合并规则对禁止项取并集、
对“只查哪些设备”取交集，所以它无法撤销用户已经声明的排除。
补齐后 Host 会**重新核定**一次策略，不会沿用 Agent 参与前的授权。

`--plan` 是可选的 **L3 开发测试入口**；不给它也能启动，此时只完成上面这条链路，
不会读取任何设备。

```bash
# 环境自检
uv run python -m anthill doctor          # 或安装后：anthill doctor

# 预览：打印启动请求 + 确定性解释 + 缺口，不连接任何 Engine
uv run python -m anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json \
  --request-device CE

# 执行（只初始化）：连接实验，核定授权并建立初始范围
uv run python -m anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json \
  --request-device CE --execute

# 执行（附带 L3 开发用验证计划）
uv run python -m anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json \
  --plan configs/scenarios/ebgp_evidence_p0_f1.plan.json \
  --request-device CE --execute
```

仓库里还没有内置模型适配器，因此默认不注入 Agent。需要兜底时用
`--scoping-agent module:factory` 指定一个返回 `ScopingAgent` 的工厂：

```bash
uv run python -m anthill diagnose \
  --input configs/scenarios/vrrp_dual_master.json \
  --request-device Core_SW_01 --request-device Core_SW_02 \
  --scoping-agent my_agents.vrrp:build --execute
```

预览输出里 `effective_policy` 固定是 `PENDING_HOST_RESOLUTION`：$\pi$ 只能在连接实验、
取得可信节点清单后核定，预览阶段不会假装已经授权。`interpretation_state` 固定是
`DETERMINISTIC_ONLY`，`gaps` 列出预览阶段可判定的缺口。

`examples/vrrp_dual_master.json` 只是 **Question 写作示例**，目前没有配套的仿真环境：
它适合用来看任务解释与缺口判定，`--execute` 必须换成一个真有这些节点的实验，
否则 Host 会按“请求了未部署设备”拒绝。


`--exclude-fault-target Core_SW_02` 表示“可以读它作对照，但不能把故障归因到它”。
它与禁止读取是两个维度：`excluded_fault_targets` 只影响故障归因，
`denied_read_devices` 才影响读取。

`--plan` 是验证提案文件（单个提案对象或提案数组），形状等于 `VerificationPlanProposal`：

```json
{"goal_id": "goal:pending",
 "claims": [{"role": "DECISIVE", "relevance": "…",
   "claim": {"predicate": "EXISTS",
     "subject": {"object_type": "BGP_ROUTE",
       "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                    "table": "loc_rib", "prefix": "10.10.10.0/24"}},
     "scope": {"device": "CE"}}}]}
```

提案里的设备与目标只是**请求**：Host 先把它和运行时发现的节点清单求交，
再冻结 `TaskContract` 与 `InvestigationScope`，随后才签发 `VerificationAssignment`。
设备不在已部署实验中会直接报错，不会探测任何容器。

计划里的精确目标只能落在已初始化的活动范围 $\rho_t$ 内：如果计划的设备不在症状指向的
范围内，或者检查器不可用，Host 会拒绝签发委派，而不是悄悄扩大范围。

`--execute` 的输出是 `CaseRunResult`（`case_id` / `status` / `diagnosis_ref` /
`rendered_answer`）：

- 不带 `--plan`：`status = CREATED`，`diagnosis_ref = null`，`rendered_answer`
  是 $K^{\mathrm{core}}$ 与 $\rho_0$ 的摘要（症状、策略、输出规格、报告上下文、范围）；
- 带 `--plan`：`status = ABSTAINED`，因为还没有 L5 决策层，只能保留已提交的
  Finding 与缺口；它不是 `COMPLETED`，也不是“假设被证伪”。

#### 观测快照（config / state epoch）

`connect()` 会固定一个 `LabSnapshot`：`config_epoch = clab:<实验名>:<Engine>`，
`state_epoch = 上述值@<接入时刻>`，成功回显会带上这两个标签。它们让同一个 Case 内的
证据通过 L2 适用性检查，并让不同接入之间的证据因 epoch 不同而不可复用。
它们**不是**从设备读出的配置版本——真实环境若能从设备读到版本，应替换为设备侧版本。

### 三种 endpoint 的部署位置

```bash
# 本机 Linux
ANTHILL_DOCKER_ENDPOINT=unix:///var/run/docker.sock

# 本机 Colima
ANTHILL_DOCKER_ENDPOINT=unix:///Users/YOUR_USER/.colima/default/docker.sock

# 远端：先在 server4 上部署实验，再用 Docker 原生 SSH 传输接入
ANTHILL_DOCKER_ENDPOINT=ssh://server4
```

## 执行链路

```text
ReadRequest
  -> 设备必须在 docker ps 的 containerlab 标签清单中
  -> 固定模板编译 FRR 命令（不接受任意 CLI 文本）
  -> docker inspect：核对实验标签、节点标签、运行状态 -> 容器 ID
  -> docker --host <endpoint> exec <容器 ID> vtysh -d bgpd -c '<固定命令>'
  -> 回显归一化 -> ObservationRecord -> 现有能力解释 / 证据链路
```

只读命令白名单（`src/anthill/network/frr.py`）：

| operation | 容器内命令 |
| --- | --- |
| `READ_BGP_PEER_STATUS` | `show bgp vrf default ipv4 unicast summary json` |
| `READ_BGP_ROUTE` | `show bgp vrf default ipv4 unicast <prefix> longer-prefixes json` |

超时、连接失败、命令失败、回显不可识别都记录为执行层失败（`TIMED_OUT` / `FAILED`），
不会被解释为“没有该路由”或“邻居不存在”。

## 测试

```bash
# 单元测试：endpoint 校验、argv 组装、inspect 身份核对、FRR 回显解析
uv run pytest tests/unit/test_containerlab_transport.py

# 入口层：doctor / 预览 / 输入校验 / 提案解析（不需要 Docker 与模型）
uv run pytest tests/unit/test_entrypoints.py

# 集成测试：假 Docker CLI 驱动完整链路（.env -> 发现 -> inspect -> exec -> 证据）
uv run pytest tests/integration/test_containerlab_gateway.py

# 诊断入口端到端：CLI -> Case Application -> Verification Agent -> 证据 -> Finding
uv run pytest tests/integration/test_diagnose_entry.py

# 真实环境：默认跳过，需先部署实验并配置 .env
ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_live_containerlab.py
```

假 Docker CLI 只替换 `docker` 进程本身，argv 组装、超时、状态分类和解析仍然走真实代码。
