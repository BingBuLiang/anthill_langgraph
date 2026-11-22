# Step 2 配置证据纵向切片：2-0 契约冻结与 2-a / 2-b 设计定稿

> **v2，2026-11-22**。相对 v1 吸收了用户《Step 2 设计评审》的五处收紧、七项决定、
> 七检查点顺序与 Level A/B/C 证明层级，并新增**编码前源码核查**（§1）。
>
> 本轮是 **2-0 检查点**：冻结契约边界，不实现 `READ_DEVICE_CONFIG`、不实现 Parser、
> 不新增 Checker。按用户最终建议：*"先完成 2-0 的契约微调，然后分开开发 2-a、2-b，
> 不要一开始就将配置读取、AST、EvidenceSpan、关系派生和 Checker 放在同一个提交中。"*
>
> 设计输入有两类，都不可省略：
>
> 1. **真实 Containerlab FRR 回显**（`clab-ebgp-evidence-p0-ce`，`frr 8.4_git`）；
> 2. **Step 1 之后的最新 Runtime / Ledger / 适用性源码核查**（§1）。
>
> Step 1 的 `lastResetDueTo` 教训在这里同样适用：单靠 Fake Docker 无法提前发现配置
> 文本的真实形态；单靠设计推演也无法发现"Evidence 已产生但 L3 永远查不到"的接口断点。

---

## 0. v2 修订摘要

| 评审条目 | v1 状态 | v2 处置 | 落点 |
| --- | --- | --- | --- |
| 修正 1 Digest 只审计不参与裁决 | 只把 `source_config_digest` 存进 Span | **新增独立组合判据** `config_facts_can_be_combined`，并落到代码 | §4.5、§5.7、2-0 代码 |
| 修正 2 `BGP_PEER` 双语义模型 | 把 T11 留到"所有配置 Checker 之后" | **T11 最小接线提前到 2-e 第一个 Finding 之前**，列为独立检查点 | §8、开发规范 §2 |
| 修正 3 `ConfigContext` 类型矛盾 | `peer: IPvAnyAddress` 同时写"Peer Group 时是组名" | **拆成块继承上下文 + 当前语句属性** | §6.1 |
| 修正 4 `EvidenceSpan` 复制权威字段 | 新建持久化 `EvidenceSpan`（13 字段） | **取消该类型**，改为 `EvidenceRecord` 加两个可选字段 | §4.2、2-0 代码 |
| 修正 5 语句存在 ≠ 有效绑定 | `DIRECT` 直接进 `ProofTRUE` | **增加有效性闸门**，未支持形式一律 `UNKNOWN`/缺口 | §7 |
| 决定 1 `section` 默认值 | 默认 `ALL` | **必填**，F1 首次显式 `BGP` | §5.1 |
| 决定 1b `view` | 待确认是否进 domain | 不进事实身份，**参与来源与联合适用性审查** | §4.5、§5.4 |
| 决定 2 `ISP` → Peer IP | 建议身份层 | 冻结：身份绑定层，解析器不处理别名 | §2.3 |
| 决定 3 Route-map / Prefix-list | 2-b 事实、2-c 是否提升待定 | **2-c 不提升为可裁决 Evidence** | §6.5 |
| 决定 4 Peer Group | 只记缺口 | 冻结：只记成员关系与未决条件，**不做继承裁决** | §7.1 |
| 决定 5 `raw_excerpt` | 待确认 | **不进 `fact`**，仅复核材料 | §4.3 |
| 决定 6 `evidence_id` | `ev:{obs}:{kind}:{subject_hash}` | 改为 `H(obs, factKind, sourceLocator, normalizedFact)` | §4.6 |
| 第四节 接口断点 | 未展开 | **列为 2-d 前置验收项**，已源码核查 | §1.1、§4.7 |
| 顺序 | 五提交 | **七检查点**（新增 2-0、T11 最小接线） | §8 |
| 证明层级 | L1/L2/L3 | 改称 **Level A/B/C**，与既有 L1/L2/L3 隔离 | §9 |

---

## 1. 编码前源码核查（v2 新增，共 8 条）

第四节评审明确写道*"因为我没有看到你 Step 1 之后的最新 Runtime 源码，所以这是依据
之前的 Ledger 查询设计提出的重点核查项，不是断言现在一定存在 Bug"*。本轮逐条读了
最新代码，结论如下。**其中 3 条推翻或收紧了 v1 的设计假设。**

### 1.1 关系 Evidence 能否被 L3 Checker 找到？——断点不是必然 Bug，但约束是硬的

| 事实 | 位置 |
| --- | --- |
| `VerificationRuntime.verify` 取 `domain = getattr(subject, "domain", None)`，再 `records = self.ledger.find(case_id, domain)` | `verification/checkers/runtime.py:223-224` |
| `InMemoryEvidenceLedger.find` 是 **`record.subject_key == subject_key` 精确相等** | `evidence/ledger.py:114-121` |
| `EvidenceRecord.subject_key` 由能力层 `EvidenceDraft` 给出，现有三处能力统一写 `subject_key=scope.domain` | `network/capabilities.py:706, 1134, 1350` |
| `assess_applicability` 内部再次用 `record.subject_key != subject_key → NOT_APPLICABLE` | `evidence/applicability.py:85`；调用点 `checkers/policy.py:184`、`route_support.py:240`、`peer_support.py:106` |
| `coverage.domain` 是 **`Coverage` 里的独立字段**，不是 `subject_key` 的别名 | `contracts/evidence.py:232` |

**结论**：Step 1 之所以能工作，是因为 `BgpPeerIdentity.domain`（五段会话域）恰好等于
能力写入的 `subject_key`。配置关系 Evidence 若把含 `direction` / `policy` 的**关系域**
写进 `subject_key`，`find()` 就精确匹配不上 Claim 主体域 → 确实会出现"Evidence 已写入
但 Checker 拿到空集 → 永远 UNKNOWN"。但由于 `subject_key` 与 `coverage.domain` 本就是
两个字段，**不必改 `Ledger.find` 的查询契约**即可满足评审建议：

- `EvidenceRecord.subject_key` ← **Claim 主体身份**（`BgpPeerIdentity.domain`，五段）；
- `EvidenceRecord.coverage.domain` ← **精确关系覆盖域**（含 direction / policy）；
- `Relation Identity` ← args 里的完整关系键（type + 端点 + direction + vrf + afi_safi + policy）；
- Checker 在候选集内按 Relation Identity **严格筛选**，缺失维度不得解释为通配。

三者映射冻结在 §4.7，列为 **2-d 前置验收项**。不需要通用 Graph Query Engine。

### 1.2 Digest 与联合适用性现状——修正 1 确认为真，且不能复用现有函数

- `VersionAnchor` 只有 `observed_at / config_epoch / state_epoch`，**没有内容 Digest 位置**
  （`contracts/evidence.py:7`）。
- `assess_applicability` 与 `assess_joint_applicability` 的 `_compare_versions` 只比较
  `config_epoch / state_epoch / semantic_model_version`（`applicability.py:92-96, 141-145`）。
- **更关键**：`assess_joint_applicability` 第一步就要求
  `left.subject_key == right.subject_key`（`applicability.py:133-139`）。而配置组合恰恰要
  把 **Peer 配置 / Route-map 定义 / Prefix-list** 这些不同主体的事实放在一起。

**结论**：`config_facts_can_be_combined` 必须是**独立函数**，不能复用
`assess_joint_applicability`；`source_config_digest` 必须进 `EvidenceRecord`。
同 `config_epoch` 不同 Digest 的两份证据，在现有判据下确实可能被当成兼容。

### 1.3 μ 装配现状——修正 2 是确定性会发生的，不是理论风险

- `_SEMANTIC_MODEL_BY_OBJECT[ObjectType.BGP_PEER] = PEER_SESSION_SEMANTIC_MODEL_VERSION`
  （`case/application.py:174-178`）。
- `EvidenceRequirementResolver` 在 **两处**（`verification/requirements.py:708`、`:935`）
  用 `capability.semantic_model_version != evaluation.checker_model_version` 过滤能力。

**结论**：`RELATION_EXISTS` 若以 `BGP_PEER` 为主体，μ 被固定为 `bgp-peer-session-v1`；
配置绑定能力一旦声明自己的模型版本（如 `frr-config-binding-v1`），会在需求层被
直接过滤 → 无可用读取路径 → 2-e 必然 UNKNOWN。这正是 Step 1 出现过的故障模式。
**T11 最小接线必须在 2-e 之前**（§8）。

同时核查到基础设施已具备大半：`SemanticsProfile` / `SemanticModelDescriptor` /
`SemanticsProfileRegistry.resolve()` 均已实现并有单测，但其 docstring 明确写
**"已实现，但尚无生产装配点"**、"装配、来源目录选择与 `EvaluationContext` 的 pin 校验
属于 **T11**"（`verification/semantics/profiles.py:177-204`）。所以 T11 最小接线缺的是
**装配点**，不是重新造一套 Profile 机制。

### 1.4 `EvidenceRef` 能否复用承载片段选择器？——**不能**，评审的条件不成立

修正 4 写"已有 `EvidenceRef` 如果正好可以承载片段选择器，就优先复用它"。实测其
docstring 明确声明：

- "**它不包含内容选择器**、完整 Provenance、Validity 或 Lineage"（`contracts/evidence.py:375`）；
- "本类目前**没有任何生产实例化点**……`grep "EvidenceRef("` 仅命中本类定义"；
- "从一份配置回显派生出多条带位置/范围的 `EvidenceRef` 需要片段选择器……
  属于 **T12（最小 EvidenceSpan）** 的范围"。

**结论**：不能复用 `EvidenceRef` 承载 `ConfigPath`。2-0 采用评审给出的备选方案——
**扩展 `EvidenceRecord` 两个可选字段**，`EvidenceRef` 保持轻量引用契约不动（其 T12
标注同步说明"源片段选择器已落在 EvidenceRecord"）。这也避免同时维护
`EvidenceSpan.coverage` 与 `EvidenceRecord.coverage` 两份权威值。

### 1.5 多 Span ID 碰撞——2-c 的硬约束已确认

`ObservationInterpreter.interpret_result` 用
`evidence_id=f"ev:{observation.observation_id}:{capability.evidence_kind}"` 且返回
**单元素** `records=(record,)`（`evidence/interpreter.py:160-181`）。一份 Observation
目前只能产出一条 Evidence。2-c 必须同时改 ID 公式与产出基数（§4.6）。

（契约层文档其实早已写明"一次原始回显，多条逻辑证据"（`EvidenceRecord` 不变量 2）
与 `source_observation_ids()` 的 INV-10 谱系去重（`ledger.py:177`）——**契约已支持，
解释器实现未跟上**。）

### 1.6 权限策略粒度——`section` 差异当前无法表达

评审决定 1 要求"若不同 section 对应不同数据暴露范围，还应检查现有权限策略能否表达
该差异，而不能只依赖设备可读"。实测 `ReadPermissionPolicy.check` 只检查
`request.device` 与 `request.operation` 四个条件（`case/policies/permissions.py`），
**完全不读 `request.args`**，其"当前实现边界"也把 "`args` 是否符合 Operation Schema"
明确交给 Host / Capability Registry。

**结论**：当前策略**不能**区分 `section=all` 与 `section=bgp` 的数据暴露范围。2-a
必须给出处置（§5.3）：或把 section 提升为独立 operation，或在 Host Admission 增加
按 args 的显式授权检查；不得只依赖"设备可读"。

### 1.7 `argv()` 固定 `-d` —— 2-a 的真实代码改动点

`FrrCommand.argv()` 恒为 `("vtysh", "-d", self.daemon, "-c", self.command)`，
`daemon: str` 是必填（`network/frr.py:109-135`）。v1 §3.3 的"daemon 可选"结论成立，
且需补测试守护 `ALL` 的 argv 不含 `-d`。

### 1.8 `ConfigSection` 在代码中尚不存在

`grep "ConfigSection|READ_DEVICE_CONFIG"` 在 `src/` 内无命中。2-0 冻结的是契约形状，
2-a 才落地常量与能力注册。

---

## 2. 真实 FRR 回显实测（设计基线，v1 保留）

### 2.1 命令与形态

| 实测项 | 结果 |
| --- | --- |
| `show running-config bgp` | 被接受，**纯文本 41 行**（不是 JSON） |
| `show running-config bgp json` | `% Unknown command` —— 配置不能走 `json.loads` 路径 |
| `show running-config`（不带 `-d`） | **集成 vtysh 视图 51 行**，含 `no ipv6 forwarding` 与 `interface eth1/eth2` |
| `show running-config` **带 `-d bgpd`** | **daemon 视图仅 41 行**，丢掉上述接口层 |
| `show running-config bgp` 带/不带 `-d` | 都是 41 行（即 bgpd 视图本身） |
| 输出尾部 / 分隔 | `end`；`!` 为块分隔符 |
| 输出头部 | `Building configuration...` / `Current configuration:`（stdout banner） |
| 错误前缀 | `% Can't open configuration file /etc/frr/vtysh.conf ...`（stderr，混入捕获） |
| 缩进 | **1 空格 = 1 层**；`router bgp` 顶格，`address-family` 内 2 空格 |

**这不是"从整机配置里截取一个 BGP 字符串区间"**：FRR vtysh 有跨 daemon 组合配置的
机制，`-d` 改变的是视图而非范围。`READ_DEVICE_CONFIG` 必须有独立的**文本解析通道**，
不能复用 `parse_read`，也不能把配置文本塞进 JSON 字符串字段造隐式契约。

### 2.2 `show running-config bgp` 真实输出（CE，节选）

```text
!
frr version 8.4_git
frr defaults traditional
hostname ce
!
router bgp 65010
 bgp router-id 192.0.2.5
 no bgp ebgp-requires-policy
 neighbor 192.0.2.6 remote-as 65020
 !
 address-family ipv4 unicast
  network 192.0.2.0/30
  neighbor 192.0.2.6 route-map FROM-ISP in
  neighbor 192.0.2.6 route-map TO-ISP out
 exit-address-family
exit
!
ip prefix-list CLIENT seq 5 permit 192.0.2.0/30
ip prefix-list P seq 5 permit 10.10.10.0/24
ip prefix-list Q seq 5 permit 10.20.20.0/24
!
route-map FROM-ISP deny 5
 match ip address prefix-list P
exit
!
route-map FROM-ISP permit 10
 match ip address prefix-list P
exit
!
route-map FROM-ISP permit 20
 match ip address prefix-list Q
exit
!
route-map TO-ISP permit 10
 match ip address prefix-list CLIENT
exit
!
end
```

### 2.3 三条会改变设计的实测结论

**(A) `section=bgp` 不等于「只有 BGP 段」，也不等于全文。** 实测 41 行同时含
`ip prefix-list` 与 `route-map` 定义，却不含 `interface`。这个 FRR 版本把引用对象
一起带出来，是**版本行为，不是契约**。因此：

- `section` 只作为**命令选择子**，不作为覆盖域声明；
- 视图来源（集成 vtysh / bgpd）显式进 Snapshot，两者**不可混用**；
- 覆盖域由**解析结果里实际出现哪些块**决定，不由 `section` 反推；
- 即使带出了 route-map 定义，也**不得**据此推出「策略依赖闭包完整」——daemon 视图
  差异（实测已证实）、默认值省略、Peer Group 间接绑定都可能让闭包不完整（Q14）。

**(B) 运行配置 ≠ 仓库启动文件；且两个版本维度必须分开。**
`configs/ce/frr.conf` 只有 `FROM-ISP permit 10/20`，运行中的 CE（挂载
`configs_f1/ce/frr.conf`）多了 `deny 5`。这直接证明**运行配置观测不能被实验文件代替**。

`config_epoch = clab:<实验名>:<Engine>` 是**部署级接入标识**（README §观测快照明确
"不是从设备读出的配置版本"）。同一部署里改配置它**不会变**。这正是修正 1 的场景：

| 维度 | 载体 | 回答 |
| --- | --- | --- |
| 部署级版本 | `VersionAnchor.config_epoch`（沿用 `LabSnapshot`） | 这次 Case 接的是哪次部署 |
| 配置内容版本 | `EvidenceRecord.source_config_digest`（`sha256:<64hex>`，对齐 `PolicySnapshot`） | 读到的是不是同一份配置文本 |
| 运行状态版本 | `VersionAnchor.state_epoch` | 配置证据恒 `None`；配置→状态的因果关系另查 |

**(C) `peer = ISP` 是逻辑设备名**，设备上与 `evidence_scope.toml` 里都是
`192.0.2.6`。冻结决定 2：**逻辑名 → 规范 IP 的映射由身份绑定层完成**，作为 2-d 之前
的独立前置需求（`UNRESOLVED_BINDING`）；配置解析器不处理别名、不猜 `ISP` 是谁。

---

## 3. 三种结论的证明义务（Level A / B / C）

> **命名隔离**：以下 Level A/B/C 是**配置证明层级**；anthill 既有的
> **L1 Scoping / L2 Evidence / L3 Verification** 是流水线分层。两套命名不得混用
> （评审 §6）。v1 里误用的 "L1/L2/L3" 已全部改写。

| 层 | 结论 | 所需证明 | 产出阶段 |
| --- | --- | --- | --- |
| **Level A**<br>Syntactic | 配置文本中存在 `neighbor 192.0.2.6 route-map FROM-ISP in` | 配置片段 + 解析上下文（`ConfigPath`、双行号、块头链） | 2-b / 2-c |
| **Level B**<br>Configuration-Semantic | 该 Peer 在明确 VRF/AFI-SAFI/方向下**有效绑定** `FROM-ISP` | Level A + Peer/Peer Group、VRF、AFI/SAFI、方向、配置语义、Config Epoch + Digest | 2-d / 2-e |
| **Level C**<br>Behavioral | `FROM-ISP` 拒绝 `10.10.10.0/24` | Level B + 策略快照（全部 entry + prefix-list）+ 路由输入 + Checker + Semantics Profile | **T11 / BGP-15，本阶段不做** |

\[
\text{A 文本存在} \;\not\Rightarrow\; \text{B 有效绑定}
\;\not\Rightarrow\; \text{C 前缀被拒绝}
\]

评审给的完整链条，每一步都要对应更强的 Proof Obligation：

```text
已读取到绑定语句        ≠ 已确认最终有效绑定
已确认有效绑定          ≠ 已证明策略拒绝了目标路由
已证明策略会拒绝输入    ≠ 已证明当前网络故障唯一由该策略造成
```

**F1 首个验收目标只到 Level B**：

```text
RELATION_EXISTS(
    type      = ROUTE_MAP_BOUND_TO_PEER,
    device    = CE,
    peer      = 192.0.2.6,      # ISP 经身份层解析后的规范地址
    direction = IMPORT,
    policy    = FROM-ISP
)
→ Predicate Truth = TRUE, Assertion Truth = TRUE
  Evidence Origin = EXPLICIT_CONFIG
  Negative Proof  = OPEN_WORLD
  Evidence: Source Span / Config Epoch / Config Digest / Parser Version
```

且**只有**在证据满足 §7.2 的「有效直接绑定」条件时才可标 TRUE。
暂时不能推出 `FROM-ISP rejects 10.10.10.0/24`。

---

## 4. 2-0：冻结三个类型边界（本轮交付）

### 4.1 三层类型，两个权威存储

评审 §5「2-0」要求不新增 `ConfigSnapshotStore` / `ConfigEvidenceGraph` 等独立模块，
复用现有基础类型：

```text
ObservationRecord          ← 唯一权威原文（append-only，只保存一次）
  │ 原始字节 / 时间 / 设备 / 操作 / 执行状态 / stdout+stderr
  ▼ parse
ConfigurationSnapshot      ← 结构化解析视图（解析材料，不是权威事实存储）
  │ source observation / view / parser contract / digest
  │ config blocks / structured facts / diagnostics
  ▼ derive
EvidenceRecord #1 + source_span     ← 唯一权威证据（进 Ledger）
EvidenceRecord #2 + source_span
EvidenceRecord #3 + source_span
```

三条不变量：

1. **Snapshot ≠ Evidence**：不存在从 `ConfigurationSnapshot` 直接提升到
   `EvidenceRecord` 的路径；禁止把整份配置当一条 Evidence。
2. **原文只存一份**：Snapshot 不再复制整份原始配置成为第二个权威原文仓库；
   它通过 `observation_id` + `ConfigPath` 回指 Observation。
3. **多个 Evidence 共享 Observation 血缘**：按 INV-10，不得算成三份独立来源的
   交叉印证（`source_observation_ids()` 已在 `ledger.py:177` 提供谱系去重）。

### 4.2 单一 EvidenceRecord 权威存储（修正 4）

**取消 v1 的持久化 `EvidenceSpan` 类型**。它复制了 `evidence_id` / `observation_id` /
`coverage` / `version` / `origin` / `capability` / `parser_version` 等权威字段，会导致
`EvidenceSpan.coverage` 与 `EvidenceRecord.coverage` 两份值需同步维护。

改为给 `EvidenceRecord` 增加两个**可选**字段（2-0 已落地）：

```python
class EvidenceRecord(StrictModel):
    # 原有 11 个字段全部保持不变
    ...
    source_span: ConfigPath | None = None            # 来源片段定位
    source_config_digest: str | None = None          # "sha256:<64hex>"
```

- 两个字段默认 `None` → **历史 BGP Route / Peer 证据反序列化后完全兼容**，不重算 ID、
  不重解释 payload（开发规范 §1.4）。
- `None` 的语义是"这条证据不是配置片段"，**不是**"任意配置都兼容"。
- `EvidenceRef` 保持轻量引用契约不动；实测其不含内容选择器、无生产实例化点
  （§1.4），因此不能拿它承载 `ConfigPath`。

### 4.3 `ConfigPath`：来源片段与双行号映射（决定 5、决定 6）

```python
class ConfigPath(StrictModel):
    blocks: tuple[str, ...]      # 块头链，原样保留（含 ASN / AFI / VRF）
    section: str                 # 命令选择子；不参与事实身份
    view: str                    # 实测视图；参与来源与联合适用性审查，不进事实身份
    line_start: int              # 1-based，相对剥离 banner 后的规范化配置正文
    line_end: int
    raw_line_start: int          # 1-based，相对原始 Observation 输出（含 banner）
    raw_line_end: int
```

评审指出 "`line_start` / `line_end` 相对剥离 Banner 后的 `raw_lines`，需同时保留指向
原始 Observation 的行号映射，确保人工复核能准确定位原始采集内容"。据此冻结：

- **双行号 + 恒定偏移不变量**：
  `raw_line_start - line_start == raw_line_end - line_end`（同一片段的 banner 偏移必须
  一致），且两个区间都非空、`end >= start`。这保证人工复核能无歧义回到原始回显。
- `section` / `view` 是**来源元数据**，按决定 1b **不进入通用事实身份**；它们参与
  证据来源记录与联合适用性审查（§4.5）。
- `raw_excerpt`（最小原文片段）按决定 5 **不进 `fact`**，只作为复核材料挂在证据引用侧；
  Checker 不得对原文做字符串判断。

### 4.4 版本关系冻结

| 概念 | 载体 | 是否参与裁决 |
| --- | --- | --- |
| 部署 Epoch | `VersionAnchor.config_epoch` | 是（`_compare_versions`），但**同部署内改配置不会变** |
| 配置内容 Digest | `EvidenceRecord.source_config_digest` | **是（新增，§4.5）** |
| 运行状态 Epoch | `VersionAnchor.state_epoch` | 配置证据恒 `None`；**不能由 Digest 代替**，配置→状态因果关系单独检查时间与状态适用性 |
| 解析契约版本 | `EvidenceRecord.parser_version` ($\nu_p$) | 是；语义见开发规范 §1 |
| 语义模型版本 | `EvidenceRecord.semantic_model_version` ($\mu$) | 是；装配见 §8 / 开发规范 §2 |
| 视图 | `ConfigPath.view` | 不进事实身份；参与来源与联合适用性审查 |

### 4.5 配置 Digest 必须参与适用性判断（修正 1）

**保存 Digest ≠ 检查 Digest。** 2-0 落地第一版保守组合规则（独立函数，不复用
`assess_joint_applicability`）：

```python
def config_facts_can_be_combined(left: EvidenceRecord, right: EvidenceRecord) -> bool:
    return (
        left.case_id == right.case_id
        and left.observation_id == right.observation_id
        and left.source_config_digest is not None
        and left.source_config_digest == right.source_config_digest
    )
```

四条语义边界，逐条对应评审：

1. **适用范围**：这是**配置事实组合**的判据，不是所有 Evidence 适用性的通用函数。
   - 判断一条独立的直接绑定是否存在：可以**单独**使用它的完整正向见证，不调用本函数；
   - 把 Peer 配置 / Peer Group / Route-map 定义 / Prefix-list **组合**成有效配置语义时：
     必须证明这些材料处于兼容的配置状态。
2. **与 `assess_joint_applicability` 的区别**：后者要求同 `subject_key`（实测
   §1.2），而组合对象天然是不同主体；后者也无 Digest 维度。两者**不可互相替代**。
3. **`view` 的处理**：同 `observation_id` 已隐含同视图（§5.2 规定一次读取只发一条
   命令、不同视图不合并成一份 Snapshot），所以第一版无需再比 `view`。跨 Snapshot
   组合时 `view` 必须显式参与完整性审查。
4. **Digest 不等 ≠ `INCONSISTENT`**：Digest 是**来源快照身份**，不是任意两份配置的全局
   等价判据。不同视图的全文 Digest 不等，不表示其中相同的配置事实必然冲突。本函数
   返回 `False` 的含义只有"**不可组合**"，绝不签发冲突结论。将来跨 Snapshot 组合
   需按配置版本、读取时间窗口、视图完整性与设备配置变更记录建立兼容规则。
5. **`None` 不是通配**：任一 digest 为 `None` → 不可组合（不猜"大概是同一份"）。
6. **不代替 State Epoch**：本函数只管配置材料之间的兼容性；配置与运行状态之间的
   因果关系仍由 `assess_applicability` 的时间 / Epoch / μ 判据单独检查。

### 4.6 事实身份与 `evidence_id`（决定 6）

v1 的 `ev:{obs}:{fact_kind}:{subject_key_hash}` 仍会碰撞：同一份配置里出现两条涉及
相同 Peer、相同 Fact Kind 但来源位置或内容不同的绑定候选。冻结为：

\[
\operatorname{EvidenceId}
= H(\text{observationId},\ \text{factKind},\ \text{sourceLocator},\
\text{normalizedFact})
\]

- `sourceLocator` 至少含 `ConfigPath.blocks` + `line_start/line_end`（含 `raw_line_*`
  映射），能唯一定位该 Observation 中的配置片段；
- 同一 Observation 重复解释同一片段 → 相同 ID（幂等）；
- 不同片段即使描述同一主体 → 不碰撞；
- **历史 BGP Route / Peer Evidence ID 不修改**（`ObservationInterpreter` 现有公式对
  非配置能力保持不变）；
- **语义去重靠 Fact 身份与关系键，不靠 ID 碰撞**——绝不能让"两条事实撞成同一个 ID"
  充当去重手段。`InMemoryEvidenceLedger.append_once` 的"同 ID 不同内容即冲突"继续生效。

2-c 必须同时改 `ObservationInterpreter` 的 ID 公式与 `records=(record,)` 单元素基数
（§1.5 实测）。

### 4.7 Subject / Relation / Coverage 三者映射（2-d 前置验收项）

评审 §4 要求明确：

\[
\text{Subject Identity} \neq \text{Relation Identity} \neq \text{Coverage Domain}
\]

| 概念 | 载体 | 取值（F1） | 用途 |
| --- | --- | --- | --- |
| **Subject Identity** | `BgpPeerIdentity.domain` = `EvidenceRecord.subject_key` | `["BGP_PEER","CE","default","ipv4-unicast","192.0.2.6"]` | `Ledger.find` 精确主体索引、`assess_applicability` 主体闸 |
| **Relation Identity** | `RelationExistsArgs` 的关系键 | `type=ROUTE_MAP_BOUND_TO_PEER` + 端点 + `direction=IMPORT` + `vrf` + `afi_safi` + `policy=FROM-ISP` + 版本 | Checker 在候选集内**严格筛选** |
| **Coverage Domain** | `EvidenceRecord.coverage.domain` | `CE/default/ipv4-unicast/192.0.2.6/import/route-map-binding` | 声明该事实被观测覆盖的精确目标域 |

冻结规则：

- 2-d 派生关系 Evidence 时，`subject_key` **写 Subject Identity**（否则 §1.1 的
  `find()` 精确匹配必然落空），`coverage.domain` **保留精确关系域**；
- 绝不为让 Checker 查到证据而去掉 `direction` / `policy` / `vrf` / `afi_safi` 等
  匹配条件；任何缺失维度**不得默认解释为通配**；
- 不新增通用 Graph Query Engine：先复用现有 `find(case_id, subject_key)` 作主体候选
  检索，由 Checker 完成关系语义判断；
- `coverage.domain` 精确 ≠ `CE/running-config`，这直接阻止"整份配置一条 Evidence"
  满足精确需求（域不相等 → 适用性不通过）。

### 4.8 2-0 交付物与验收

| 交付物 | 位置 |
| --- | --- |
| `ConfigPath`（双行号 + 恒定偏移不变量） | `contracts/evidence.py` |
| `EvidenceRecord.source_span` / `source_config_digest` | `contracts/evidence.py` |
| `config_facts_can_be_combined` | `evidence/applicability.py` |
| 形式化 docstring 同步（十一元组 → 十三元组）、`EvidenceRef` 边界说明 | `contracts/evidence.py` |
| 单元测试 | `tests/unit/test_config_evidence_contract.py` |
| 本设计文档 v2 + 开发规范 v2 | `docs/` |

**完成条件**：Snapshot、来源片段、事实身份、版本关系四类边界冻结；**不新增独立存储
模块**；不为配置读取、Parser、关系派生、Checker 写任何实现代码。

---

## 5. 2-a：`READ_DEVICE_CONFIG`（下一检查点，本轮不实现）

### 5.1 `section` 必填（决定 1，推翻 v1 默认 `ALL`）

```python
class ConfigSection(StrEnum):
    ALL = "all"        # show running-config       → 集成视图 51 行
    BGP = "bgp"        # show running-config bgp   → bgpd 视图 41 行

class ConfigSectionArgs(StrictModel):
    section: ConfigSection          # 必填，无默认值
```

理由（评审原文口径）：Step 2 已明确承诺全部配置 Evidence 恒 `OPEN_WORLD`，本阶段不做
负向闭域证明，**没有必要为未来能力而默认扩大每次读取范围**；整机配置可能含认证信息、
管理服务和其他不属于当前故障域的内容。F1 首次显式请求 `READ_DEVICE_CONFIG(device="CE",
section="bgp")`；需要跨 daemon 关系或明确授权的完整上下文时才显式 `section="all"`。
两者都经过现有 Host Admission。`section=invalid` 由 Schema 拒绝，**不执行**。

### 5.2 命令编译：`daemon` 必须可选

```text
ALL → vtysh         -c "show running-config"       # 集成视图，51 行
BGP → vtysh -d bgpd -c "show running-config bgp"   # daemon 视图，41 行
```

- `FrrCommand.daemon` 允许 `None`；`argv()` 在 `daemon is None` 时省略 `-d`（§1.7）。
- `view` 由**实测 argv** 得到（`integrated-vtysh` / `bgpd`），不由 `section` 反推。
- 无 shell、无外部自由文本；`section` 是封闭枚举、命令是固定模板。
- **一次读取只发一条命令**，不同视图不合并成一份来路不清的 Snapshot；需要拼接时
  作为两次 Observation 分别留痕。
- 三个最小真实测试：`section=bgp` → `vtysh -d bgpd -c "show running-config bgp"`；
  `section=all` → `vtysh -c "show running-config"`；`invalid` → Schema 拒绝不执行。

### 5.3 权限面：`section` 的数据暴露差异必须显式处理

实测（§1.6）当前 `ReadPermissionPolicy.check` 只看 `device` + `operation`，不读
`args`，**无法表达 `all` 与 `bgp` 的暴露范围差异**。2-a 必须二选一并在验收里说明：

- 把 `section` 提升为两个独立 operation（授权面仍由 `supported_operations` 表达）；或
- 在 Host Admission 增加按 `args.section` 的显式授权检查（并补 `TaskContract` 的
  可读配置范围）。

**不得**只依赖"设备可读 + 操作已注册"就放行 `section=all`。

### 5.4 原始输出记录与摘要基准

- `ObservationRecord` 保留**真实 stdout/stderr 或等效的完整原始输出**；Gateway 若合并
  二者，必须明确定义警告 / Banner / 配置正文的**分隔规则**（不能靠"跳过前 N 行"）。
- `source_config_digest` **只能有一种稳定定义**。冻结为：**剥离 banner 后的规范化
  配置正文**的 `sha256:<64hex>`（与 `PolicySnapshot.source_config_digest` 同格式）。
  原始采集正文的哈希如需审计，另设字段记录，**不得**与 `source_config_digest` 混用。
- `ConfigPath.raw_line_*` 指向含 banner 的原始输出；`line_*` 指向规范化正文。

### 5.5 分页、失败、截断

沿用 `ObservationRecord` 已有三态分离，不新建状态类型：

| 情况 | `status` | `truncated` | `completeness` | 语义 |
| --- | --- | --- | --- | --- |
| 正常全文 | `SUCCEEDED` | `False` | `COMPLETE`（相对本次输出） | 仍 `OPEN_WORLD` |
| 传输层截断 | `SUCCEEDED` | `True` | `PARTIAL` | 只作有界正向见证 |
| banner 无法识别 | `FAILED` + `DEVICE_OUTPUT_UNRECOGNISED` | — | — | 失败关闭 |
| 超时 / 权限 / 连接失败 | `TIMED_OUT` / `PERMISSION_DENIED` / `FAILED` | — | — | 绝不解释成"没有配置" |

- **分页**：实测 51 行单次完整输出、无 `--More--`。第一版不支持分页续读；未来出现
  分页标记必须显式 `PAGINATION_UNSUPPORTED`，不得把第一页当全文。
- **截断打捞**：只保留**完整闭合的配置块**（块头到 `exit` / `end` 都在保留文本内），
  未闭合块一律丢弃并标 `PARTIAL`。绝不能从半行里打捞 `route-map ... in` 当绑定见证。
- **`negative_proof` 恒 `OPEN_WORLD`**，能力上为不可配 `ClassVar`（同 Step 1）。
  `COMPLETE + OPEN_WORLD` 不是矛盾，正是 Q14 的冻结组合。

### 5.6 `ConfigSnapshotResponse`

```python
class ConfigSnapshotResponse(StrictModel):
    section: ConfigSection
    view: Literal["integrated-vtysh", "bgpd"]
    daemon: str | None
    command: str                    # 实际 argv，复核用，不进 fact
    raw_lines: tuple[str, ...]      # 剥离 banner 后的规范化配置正文
    banner_offset: int              # 原始输出 → 规范化正文的行偏移
    source_config_digest: str       # "sha256:<64hex>"，定义见 §5.4
    completeness: CoverageCompleteness
    config_epoch: str | None        # 部署级，不是配置内容版本
    platform_version: str | None
    diagnostics: tuple[str, ...]
```

---

## 6. 2-b：受控语法子集与结构化解析（本轮不实现）

### 6.1 `ConfigContext` 拆分（修正 3）

v1 把 `peer: IPvAnyAddress | None` 写进 `ConfigContext`，又写"Peer Group 时是组名"
（`ISP-GROUP` 不是 IP），类型与语义自相矛盾；且 `neighbor` 目标与 `IMPORT/EXPORT`
方向来自**当前语句**，不是祖先块的固有属性。冻结为职责分离：

```python
class ConfigContext(StrictModel):
    """仅块继承上下文：由缩进栈 push 时确定，与当前语句无关。"""
    vrf: str                        # "default"；router bgp <asn> vrf <name> 时覆盖
    afi_safi: str | None            # 仅在 address-family 内非 None
    local_as: int | None
    blocks: tuple[str, ...]         # 块头链（原在 ConfigPath 内，现归上下文）

class RouteMapBindingFact(StrictModel):
    """当前语句属性：由该行解析得到，不塞进块上下文。"""
    context: ConfigContext
    neighbor_target: str            # 原始 token，按 target_kind 再校验
    target_kind: Literal["PEER_ADDRESS", "PEER_GROUP"]
    direction: Literal["IMPORT", "EXPORT"]
    policy_name: str
```

- `target_kind == PEER_ADDRESS` → `neighbor_target` 必须是**合法规范 IP**（拒绝
  `a.b.c.d/32`、多值、非规范写法，沿用 Step 1 的 `_exact_ip_address` 口径）；
- `target_kind == PEER_GROUP` → `neighbor_target` 必须满足已定义的组名规则；
- `direction` 只由 `in` / `out` 得到，不由上下文继承；
- `stage` 从 `ConfigContext` 移除（v1 里语义含混），需要时由 `direction` 显式映射。

这不是增加模型，而是避免 `ConfigContext` 同时承担"块继承上下文"与"当前语句属性"。

### 6.2 上下文栈解析

```text
router bgp 65010                    stack: ["router bgp 65010"]
 address-family ipv4 unicast        stack: [..., "address-family ipv4 unicast"]
  neighbor 192.0.2.6 route-map FROM-ISP in
 exit-address-family                pop
exit                                pop
```

四条不可放宽的规则：

1. **缩进即层级**：1 空格 = 1 层；tab 或不规则缩进 → 失败关闭。
2. **上下文只能由栈继承**：绑定行里没有 VRF / AFI-SAFI / ASN，全部来自祖先块头。
   "文本里出现这行"与"该 Peer 在 ipv4-unicast 的 IMPORT 方向绑定"是两个事实。
3. **未知块/命令显式留痕**：`diagnostics` 记录，不静默跳过（否则"没解析到"看起来
   像"配置里没有"）。
4. **缺省必须显式**：`vrf` 缺省 `default` 是**已确认的解析约定**，不是
   `DEFAULT_DERIVED` 证据推断；`afi_safi` 在 `router bgp` 直接子层级下为 `None`，
   **不得**补成 `ipv4-unicast`。

`ConfigPath` 的 `blocks` 与 `ConfigContext.blocks` 同源，避免两处维护块头链。

### 6.3 受控语法子集（第一版只支持 F1 必需）

```text
router bgp
  neighbor <ip|group> remote-as
  address-family
    neighbor <ip|group> route-map <policy> in|out

route-map
  permit|deny <sequence>
  match ip address prefix-list

ip prefix-list
  permit|deny <prefix>
```

不开发通用 FRR 配置语言解析器。其余语句**显式保留解析缺口**。

### 6.4 未知命令按「与目标语义相关」组织

评审的关键区别，第一版就必须体现在测试里：

- 无法解析**无关的**日志/管理配置 → **不推翻**已正确解析的 BGP Peer 配置语句的
  正向见证价值；
- 无法解析**同一 Peer 的策略覆盖命令 / 影响绑定生效性的配置** → **阻断**有效绑定
  的完全确认，返回 `UNKNOWN` 或缺口（§7.2）。

因此测试按"未知配置是否与目标语义相关"组织，而非只测"解析器是否遇到未知命令"。

### 6.5 结构化事实与提升边界（决定 3、决定 4）

| 事实 | 身份键 | 2-b | 2-c |
| --- | --- | --- | --- |
| `BgpPeerConfigFact` | `(device, vrf, peer)` | 解析 | 提升为 Evidence |
| `RouteMapBindingFact` | `(device, vrf, afi_safi, peer, direction, policy)` | 解析 | 提升为 Evidence |
| `PeerGroupFact` | `(device, vrf, group)` | **只记录成员关系与未决条件** | 不提升，不做继承裁决 |
| `RouteMapEntryFact` | `(device, policy, sequence)` | 解析为结构化事实 | **暂不提升为可裁决 Evidence** |
| `PrefixListEntryFact` | `(device, name, sequence)` | 解析为结构化事实 | **暂不提升为可裁决 Evidence** |

后两项不提升的理由：不制造没有 Checker 的 Evidence Producer；
`POLICY_EVALUATES_TO` 需要 `PolicySnapshot.normalization_complete` 与 Profile（T11），
现在还没有。

---

## 7. 配置语句存在 ≠ 有效绑定（修正 5）

### 7.1 四种形态与 `BindingKind` 的语义边界

```text
# (1) DIRECT —— 第一版唯一可裁决的候选形态
router bgp 65010
 address-family ipv4 unicast
  neighbor 192.0.2.6 route-map FROM-ISP in

# (2) VIA_PEER_GROUP —— 绑定挂在组上，成员继承
neighbor 192.0.2.6 peer-group ISP-GROUP
neighbor ISP-GROUP route-map FROM-ISP in

# (3) 全局/其他 AFI 层级的同名绑定（语义不同）
router bgp 65010
 neighbor 192.0.2.6 route-map OTHER in

# (4) 否定形式 / 覆盖关系
 no neighbor 192.0.2.6 route-map FROM-ISP in
 neighbor 192.0.2.6 route-map FROM-ISP in
```

| 事实 | 第一版能否产生可信正向证据 |
| --- | --- |
| 指定 AFI/SAFI 下存在**直接配置的绑定语句** | **可以**，前提是上下文完整且无解析歧义 |
| 该直接绑定在**有效配置中确实作用于 Peer** | **仅在**已支持的继承、覆盖及配置语义条件得到满足时可以 |
| Peer Group 间接继承的最终有效绑定 | **暂不支持**，保留缺口 |
| 该绑定导致某个前缀被拒绝 | **留给策略求值与因果分析**（Level C） |

**`BindingKind.DIRECT` 不得理解为 "已证明 Effective Binding"**：它只表示"这是一条
直接配置的绑定语句"。直接绑定语句被正确解析，不必然证明最终生效的配置语义——
同一 Peer 可能还有 Peer Group 配置、其他地址族上下文或尚未识别的覆盖关系。

### 7.2 有效性闸门

第一版只支持**明确的、无已知歧义的直接绑定**。一旦发现会影响其生效性的未支持配置
形式，必须返回 `UNKNOWN` 或明确缺口，**不得**强行提升为 `RELATION_EXISTS = TRUE`：

| 触发条件 | 处置 |
| --- | --- |
| 同一 Peer 存在 `peer-group` 成员关系 | `UNRESOLVED_PEER_GROUP` 缺口 → `UNKNOWN` |
| 同一 `(peer, vrf, afi_safi, direction)` 出现多次绑定 / `no` 覆盖 | `AMBIGUOUS_BINDING` 缺口 → `UNKNOWN`（不猜"最后一条生效"） |
| 影响该 Peer 绑定生效性的命令无法解析 | `UNSUPPORTED_CONFIG_SEMANTICS` 缺口 → `UNKNOWN` |
| 与绑定无关的未知命令 | 只记 `diagnostics`，不推翻已有正向见证 |
| 配置输出截断在 Route-map 块中间 | 保留可复核原文；未完成语义解析的块**不得**生成有效绑定 Finding |

这不是要求现在实现完整 FRR 配置语义，而是**明确 Checker 到底证明到了哪一层**。

### 7.3 判定规则（顺序不可交换）

1. 解析 `ConfigContext`（§6.1）：`vrf` 来自 `router bgp [vrf]` 头，`afi_safi` 来自
   最近 `address-family`（无则 `None`）。`afi_safi is None` → `UNSUPPORTED`，
   **不补** `ipv4-unicast`。
2. `direction = IMPORT if in else EXPORT`，来自当前语句。
3. 识别 `target_kind`：规范 IP → `DIRECT` 候选；已声明组名 → `VIA_PEER_GROUP`；
   否则 `UNSUPPORTED`。
4. 身份对齐：`neighbor_target` 必须等于 Claim 经身份层解析后的规范 IP。
5. 方向与 AFI/SAFI 严格对齐；`TO-ISP out` 不能证明 `FROM-ISP` 的 IMPORT 绑定。
6. 应用 §7.2 有效性闸门。
7. 策略定义存在性：绑定事实只证明"绑到了 `FROM-ISP` 这个名字"，**不要求** Snapshot
   里存在定义即可成立 Level B；但定义缺失必须记
   `POLICY_DEFINITION_NOT_IN_SNAPSHOT`，在 Level C 作为显式缺口。

### 7.4 ProofTRUE 与负向（Q15）

\[
\begin{aligned}
\operatorname{ProofTRUE}(\text{RELATION\_EXISTS}) \iff&
\ \exists\, e \in \text{Evidence}: e.\text{fact\_kind}=\text{route\_map\_binding}\\
&\land e.\text{target\_kind}=\text{PEER\_ADDRESS}
\land e.\text{binding\_kind}=\text{DIRECT}\\
&\land e.\text{context} \equiv (\text{CE},\text{default},\text{ipv4-unicast},
  192.0.2.6,\text{IMPORT})\\
&\land e.\text{policy\_name}=\text{FROM-ISP}\\
&\land \text{§7.2 有效性闸门通过}\\
&\land \operatorname{Applicable}(e,\chi)\ \text{（版本 / Digest / 来源 / 覆盖 / 能力）}
\end{aligned}
\]

**第一版没有 `Predicate Truth = FALSE` 的证明路径**：`can_prove_absence()` 要求
`COMPLETE ∧ CLOSED_WORLD`，配置读取恒 `OPEN_WORLD`。

| 证据情况 | Predicate Truth |
| --- | --- |
| 上述正向见证存在且闸门通过 | `TRUE` |
| 完整配置里没找到绑定 | `UNKNOWN`（不是 `FALSE`） |
| 截断 / 失败 / 权限不足 | `UNKNOWN` |
| 只有 Peer Group 间接绑定 | `UNKNOWN` + `UNRESOLVED_PEER_GROUP` |
| 只有用户报告 | `UNKNOWN` |

**负极性 Claim 仍可被正向证据反驳**（Q15 后半）：
`NOT RELATION_EXISTS(...)` 找到可信 DIRECT 绑定 → Predicate Truth `TRUE`、
Assertion Truth `FALSE`。极性仍由 Runtime 用 `assertion_truth(predicate, polarity)`
叠加**一次**，Checker 不翻极性（Step 1 已冻结）。

---

## 8. 实施顺序：七个独立检查点

| 顺序 | 工作 | 主要改动位置 | 完成条件 |
| --- | --- | --- | --- |
| **2-0** ✅ | 收紧配置证据契约 | `contracts/evidence.py`、`evidence/applicability.py`、本设计文档 | 冻结 Snapshot / 来源片段 / 事实身份 / 版本关系；**本轮已完成** |
| **2-a** | 实现配置只读能力 | `network/capabilities.py`、`network/frr.py`、Adapter、Host Admission | 真实 FRR 命令正确；View、失败、截断、权限留痕；§5.2 三个最小真实测试 |
| **2-b** | 结构化配置 Parser | 建议 `network/` 内 FRR 解析子包 | 正确解析 F1 的 BGP / Route-map / Prefix-list 上下文；`ConfigContext` 职责分离；未知命令按语义相关性留缺口 |
| **2-c** | 一份 Observation 生成多个 Evidence | `evidence/interpreter.py`、Ledger | 多片段无 ID 冲突、共享 Observation 血缘；`records` 基数与 ID 公式同时改；**2-b 的 Route-map / Prefix-list 事实暂不提升** |
| **2-d** | 派生配置关系、接入需求规则 | `network/derivation.py`、`verification/requirements.py` | 可定位有效的直接绑定候选；**§4.7 三者映射通过前置验收**；未支持形态保留缺口 |
| **T11 最小接线** | 为配置关系提供正确的 μ | 现有 Semantics Profile / Application 装配 | 不再依赖 `ObjectType` 把配置绑定错配到会话状态模型；**必须在 2-e 第一个配置 Finding 之前** |
| **2-e** | 实现 `RELATION_EXISTS` Checker | Predicate / Checker / Runtime | F1 正向 TRUE、负向 Claim 可被反驳、覆盖不足 UNKNOWN；Finding→Evidence→ConfigPath→Snapshot→Observation→真实回显链路完整 |

### T11 最小接线的范围（不是完整 T11）

按评审要求，不要求在 2-a 之前实现完整 T11，但**在 2-e 第一次产生配置绑定 Finding
之前**，μ 必须能依据 $(\text{PredicateSpec},\ \text{Checker},\ \text{Semantic Profile})$
选择正确模型：

- 现有 `SemanticsProfileRegistry.resolve()` 已实现（§1.3），缺的是**生产装配点**与
  `EvaluationContext` 的 pin 校验；
- 最小接线 = 把 `_evaluation_for` 的静态 `_SEMANTIC_MODEL_BY_OBJECT` 查表替换为
  按 `(predicate, checker_id, profile)` 解析出的 `model_version`，并让配置绑定能力
  声明的 μ 与之匹配；
- **不允许**把会话模型与配置绑定模型统一成 `bgp-peer-session-v1` 来绕过，
  **也不允许**放宽 `requirements.py:708/935` 的版本比较；
- 顺序理由：若 2-e 先上线而 μ 仍按 `ObjectType` 固定，配置绑定能力会在需求层被
  过滤，重演 Step 1「Evidence 已产生但 μ 不匹配导致永远无法裁决」。

**2-c 严格先于 2-d**：先把整份配置当一条 Evidence 再靠字符串搜索验证关系，接
`ROUTE_MAP_ENTRY` / `POLICY_EVALUATES_TO` 时必然返工。`Snapshot ≠ EvidenceRecord`、
`coverage.domain` 精确、"事实是结构化对象而非原文"三条把返工面封住。

---

## 9. 证明层级与 Proof Obligation（评审 §6）

Level A / B / C（§3）是配置证明层级，不与 anthill 既有 L1 Scoping / L2 Evidence /
L3 Verification 混用。对每一层：

\[
\operatorname{ProofTRUE}(p) \Rightarrow M,\ \kappa \models p
\]

- $M$：明确的**受支持语义模型**（第一版是"受控语法子集 + 直接绑定语义"）；
- $\kappa$：来源、时间、覆盖与版本上下文（`ConfigPath` / `config_epoch` /
  `source_config_digest` / $\nu_p$ / $\mu$ / `view`）。

这是 soundness 方向：**在给定模型与明确假设下，Checker 的 TRUE/FALSE 结论有可以
审查的依据**。它不意味着系统在部分可观测、配置语义尚未覆盖的情况下仍对真实网络
拥有绝对正确性。每一次提升（A→B→C、以及 B→"根因唯一"）都对应更强的
Proof Obligation，而不是让 LLM 从上一项自然语言说明直接"理解"出下一项。

---

## 10. 验收：F1 正向 + 三个故障注入

### 10.1 基础正向用例

```text
CE Peer = 192.0.2.6 / AFI-SAFI = ipv4-unicast / Direction = IMPORT / Policy = FROM-ISP
Expected: Predicate Truth = TRUE
          Evidence Origin = EXPLICIT_CONFIG
          Negative Proof  = OPEN_WORLD
```
**仅当**证据确实满足 §7.2 "有效直接绑定"条件时才可标 TRUE。

### 10.2 三个故障注入场景（评审 §7）

| 场景 | 预期行为 | 检查什么 |
| --- | --- | --- |
| **同一部署内修改配置**：增加/移除 `FROM-ISP deny 5`，不重启 Containerlab | `config_epoch` 不变但 `source_config_digest` 不同；旧 Evidence **不得**未经适用性确认参与新配置裁决 | 版本有效性（修正 1） |
| **同一 Peer 同时出现直接绑定与 Peer Group 相关配置** | 不自动推断不存在，也不在未解析覆盖规则时宣称有效绑定 → `UNKNOWN` + 缺口 | 配置语义完整性（修正 5） |
| **配置输出截断在 Route-map 块中间** | 保留可复核原文（`raw_line_*` 可定位）；未完成语义解析的块不得生成有效绑定 Finding | 部分观测与正向见证边界 |

---

## 11. 测试清单（更新）

```text
# 2-0（本轮已落地）
test_config_path_requires_consistent_banner_offset
test_config_path_raw_lines_point_into_original_observation
test_historical_evidence_without_source_span_stays_valid
test_source_config_digest_format_is_fixed
test_config_facts_from_one_observation_and_digest_can_be_combined
test_config_facts_from_different_observations_cannot_be_combined
test_config_facts_with_different_digest_cannot_be_combined
test_missing_digest_is_not_a_wildcard
test_combination_does_not_require_same_subject_key
test_digest_inequality_is_not_inconsistency

# 2-a
test_config_read_uses_text_parser_not_json
test_section_is_required_and_invalid_section_never_executes
test_full_config_read_omits_daemon_flag                  # 实测：带 -d 只有 41 行
test_bgp_section_read_is_daemon_view_and_41_lines
test_view_is_recorded_from_argv_not_inferred_from_section
test_section_all_requires_explicit_authorization        # §5.3 权限面
test_digest_is_over_normalized_body_not_raw_banner_text
test_config_banner_is_stripped_and_diagnosed
test_unknown_banner_fails_closed
test_truncated_config_keeps_only_closed_blocks
test_pagination_marker_is_unsupported_not_first_page
test_command_failure_never_becomes_absent_config
test_section_bgp_does_not_declare_policy_dependency_closure
test_config_epoch_is_bound_to_this_read_not_repo_file

# 2-b
test_indented_context_stack_resolves_vrf_afi_and_direction
test_config_context_does_not_carry_neighbor_target_or_direction
test_peer_group_name_is_not_validated_as_ip_address
test_binding_without_address_family_is_not_ipv4_unicast
test_direct_binding_yields_route_map_binding_fact
test_wrong_direction_binding_does_not_match_import_claim
test_wrong_peer_binding_does_not_match_requested_peer
test_no_prefixed_binding_is_not_a_binding
test_ambiguous_duplicate_binding_is_a_gap
test_unrelated_unknown_command_does_not_invalidate_peer_fact
test_target_related_unknown_command_blocks_effective_binding
test_snapshot_is_not_promotable_to_evidence_record

# 2-c
test_one_observation_yields_three_distinct_evidence_ids
test_same_fragment_reinterpretation_is_idempotent
test_same_subject_different_fragments_do_not_collide
test_multiple_spans_share_one_observation_lineage
test_route_map_and_prefix_list_facts_are_not_promoted

# 2-d（前置验收）
test_relation_evidence_subject_key_matches_claim_identity
test_relation_evidence_coverage_domain_keeps_direction_and_policy
test_checker_rejects_missing_direction_as_no_wildcard
test_enumeration_or_whole_config_cannot_satisfy_exact_relation

# 2-e
test_direct_binding_returns_true_only_when_effectiveness_gate_passes
test_negative_binding_claim_is_refuted_by_positive_evidence
test_unknown_peer_group_binding_does_not_prove_absence
test_config_digest_change_in_same_epoch_does_not_reuse_old_evidence
test_truncated_route_map_block_yields_unknown_with_raw_locator
```

（Step 2 全局清单另见 `docs/BGP原子谓词体系设计评审.md` §8.6。）

---

## 12. 决策状态：全部已冻结

v1 §8 的待确认项已按评审决定全部收口，**本轮不再有待拍板事项**：

| 决策 | 冻结结论 |
| --- | --- |
| 1. `section` | **必填**，F1 首次显式 `BGP`；`ALL` 需显式请求 |
| 1b. `view` | 不进通用事实身份；参与来源与联合适用性审查 |
| 2. `ISP` → Peer IP | 身份绑定层处理，作为 2-d 前置需求 |
| 3. Route-map / Prefix-list | 2-b 解析为结构化事实；**2-c 暂不提升**为可裁决 Evidence |
| 4. Peer Group | 只记录成员关系与未决条件，不做有效绑定继承裁决 |
| 5. `raw_excerpt` | 不进 `fact` |
| 6. `evidence_id` | $H(\text{obs}, \text{factKind}, \text{sourceLocator}, \text{normalizedFact})$；历史 ID 不改 |

另新增三项冻结（源码核查得出）：`EvidenceRef` **不复用**（§1.4）；
`config_facts_can_be_combined` **独立于** `assess_joint_applicability`（§1.2）；
`subject_key` 写 Subject Identity 而 `coverage.domain` 保留关系域（§1.1、§4.7）。

---

## 13. 明确不做的事

- **本轮（2-0）之外**：不实现 `READ_DEVICE_CONFIG`、配置 Parser、关系派生、
  `RELATION_EXISTS` Checker、T11 装配、Profile YAML。
- 不新增 `ConfigSnapshotStore` / `ConfigEvidenceGraph` / 持久化 `EvidenceSpan` 等独立模块。
- 不注册 `RELATION_EXISTS` 到 `PredicateRegistry`。
- 不推断 `FROM-ISP rejects 10.10.10.0/24`（T11 / BGP-15）。
- 不为配置读取声明 `CLOSED_WORLD`。
- 不改 Q12–Q15 冻结结论；不改 Step 1 的 `parser_version` 语义与已有代码。
- 不改动用户已修改/未提交的文件（`.env.example`、`pyproject.toml`、`uv.lock`、
  `docs/BGP原子谓词体系设计评审.md` 等）。
- 不把 `section=ALL` 设为默认，不为未来闭域能力扩大当前读取范围。
