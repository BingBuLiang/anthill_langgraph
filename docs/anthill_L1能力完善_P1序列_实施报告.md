# anthill L1 能力完善 · P1 序列实施报告

- 报告日期：2026-11-24
- 工作目录：`/Users/bing/Projects/codewriting_docter/Huawei/anthill_langgraph`
- 分支/基线：git `main`（实施前基线 `a8457b8`，本序列改动已提交）
- 测试基线变化：**`966 passed, 4 skipped → 1003 passed, 4 skipped`**
- 实机环境：containerlab `ebgp-evidence-p0`（FRR 8.4_git，docker 端点
  `unix:///Users/bing/.colima/default/docker.sock`）

---

## 1. 目标与完成度总览

P1 序列共五条主线，全部落地并有可运行入口：

| # | 主线 | 结论 | 关键产物 |
| --- | --- | --- | --- |
| P1-1 | 结构化协议知识模型 | ✅ 已落地并接线 | `knowledge/protocols.py` 统一域/关键词/对象类型/发现需求模板 |
| P1-2 | 通用化 Query Scope | ✅ 已落地 | `compile_read` VRF + ipv4/ipv6 泛化；新增 14 用例 |
| P1-3 | LLDP / VRRP 观测纵向切片 | ✅ 已落地（实机含显式不支持） | `READ_LLDP_NEIGHBORS` / `READ_VRRP_STATUS` |
| P1-4 | 类型化网络关系派生（含 VLAN） | ✅ 已落地 | `VRRP_INSTANCE_ON_INTERFACE`、`VLAN_CONFIGURED_ON_INTERFACE` |
| P1-5 | Scoping Prior 完善 | ✅ 已落地（知识模型驱动） | `scoping_seed.py` 机制领域播种 + `UNCLASSIFIED` 保留 |

当前能力注册表共 **6 个只读操作**：

```
READ_BGP_ROUTE / READ_BGP_PEER_STATUS / READ_BGP_PEER / READ_DEVICE_CONFIG
READ_LLDP_NEIGHBORS / READ_VRRP_STATUS
```

全部能力的 `protocol_domains` 声明词汇表经 `CapabilityRegistry._validate_declared_protocol_domains`
用 `knowledge.validate_protocol_vocabulary` 统一校验，注册表白名单豁免 `config` / `qos`。

---

## 2. P1-3 LLDP / VRRP 纵向切片

### 2.1 能力装配

| 操作 | 命令模板 | 协议域 | `discovery_intents` | `negative_proof` | 作用域 |
| --- | --- | --- | --- | --- | --- |
| `READ_LLDP_NEIGHBORS` | `show lldp neighbor json` | `{"l2"}` | `ADJACENCY_LISTING` | `OPEN_WORLD` | `["LLDP_ADJACENCY", device]` |
| `READ_VRRP_STATUS` | `show vrrp json` | `{"vrrp"}` | `PROTOCOL_STATE_LISTING` + `LOGICAL_BINDING_LISTING` | `OPEN_WORLD` | `["VRRP_STATUS", device]` |

- 两者均**不接受 args**、无 VRF/AFI 维度（设备级观测）；传入任意参数即 `ContractViolation`。
- 版本常量：`LLDP_PARSER_VERSION="containerlab-frr-lldp-v1"`、
  `LLDP_SEMANTIC_MODEL_VERSION="lldp-adjacency-v1"`、
  `VRRP_PARSER_VERSION="containerlab-frr-vrrp-v1"`、
  `VRRP_SEMANTIC_MODEL_VERSION="vrrp-instance-v1"`。
- LLDP 解析归一化为 `{"adjacencies": [...]}`，复用既有观测派生规则（`ObservedAdjacency`
  四元组 → `PHYSICAL_LINK`），不新建一条重复物理链路规则。

### 2.2 回显形状的来源与置信度

- **VRRP**：形状取自 **2026-11-24 本镜像实机捕获**（临时在 eth0 配置 `vrrp 1` 后运行
  `show vrrp json`）。另核对 **FRR master `vrrpd/vrrp_vty.c::vrrp_build_json`** 源码确认：
  每个实例**恒有** `v4` / `v6` 两块，均含 `status`、`effectivePriority`（int）、
  `primaryAddress`（字符串，v6 未配置时强制为 `"::"`）、`addresses` 数组。解析器据此
  要求每个族块 `status` 非空、`effectivePriority` 为整数，缺一即整体失败——**不补角色、
  不猜族**。
- **LLDP**：FRR 主仓库**无 `lldpd`**（代码检索确认仅有 ldpd/vrrpd 等），本镜像
  `show lldp neighbor json` 回显 Unknown command。解析器按独立 `lldpd` 项目的
  `lldpctl -f json show neighbors` 布局校验，并在文档中明示“上线到自带 lldpd 的镜像前，
  须按 `lab_smoke` 纪律逐字段核对”。远端邻居缺 `chassis.name` 时**跳过该条**，绝不把
  chassis MAC 冒充设备名。

### 2.3 实机运行入口与实测结果

新入口：`python -m anthill.network.lab_smoke --device CE --lldp --vrrp`。

实测（读 status 走传输层原样上报，**不把失败解释成空状态**）：

```json
{"operation": "READ_LLDP_NEIGHBORS", "status": "FAILED", "error_code": "COMMAND_FAILED",
 "payload": {"command": "show lldp neighbor json", "exit_code": 1,
             "stderr": "% Can't open configuration file /etc/frr/vtysh.conf ..."}}
{"operation": "READ_VRRP_STATUS", "status": "FAILED", "error_code": "CONNECTION_FAILED",
 "payload": {"command": "show vrrp json", "stderr": "... vrrpd is not running"}}
```

LLDP 归类 `COMMAND_FAILED`（Unknown command），VRRP “vrrpd is not running”命中传输层
`_CONNECTION_ERRORS` 的 `is not running` 标记归 `CONNECTION_FAILED`。两者都是**显式失败**
（`ObservationStatus.FAILED`），都不是“无邻接 / 无实例”的空结果。LLDP 在本镜像上属于
**真正不支持**（FRR 无 lldpd），报告为显式失败而非伪造空表；接入带 lldpd 的平台后
命令模板与解析器已就绪。

BGP 既有路径实测无回归：

```json
{"operation": "READ_BGP_PEER_STATUS", "status": "SUCCEEDED",
 "peers": [{"peer": "192.0.2.6", "remote_as": 65020, "state": "Established"}],
 "completeness": "COMPLETE"}
```

### 2.4 负向语义纪律

两个能力都固定 `negative_proof = OPEN_WORLD`：空邻接 / 空实例在能力层落回
`EvidenceReadStatus.INCOMPLETE`，能否构成“无链路 / 无 VRRP”由 `can_prove_absence` 的
闭域判定决定——**空表绝不自动成为负向事实**。这与 BGP `READ_BGP_PEER_STATUS` /
`READ_BGP_ROUTE` 的 `CLOSED_WORLD` 语义（枚举/路由表可成负向证明）形成区分，并有测试守护。

---

## 3. P1-4 类型化网络关系派生（含 VLAN）

### 3.1 新关系与对象类型

- `contracts/enums.py::ObjectType` 新增 **`VLAN`**（`device + vlan_id`，1..4094）。
- `contracts/relations.py` 新增 **`VLAN_CONFIGURED_ON_INTERFACE`**（`LOGICAL`、有向、
  VLAN → INTERFACE），`caveat` 明确“VLAN 绑定不证明接口 up / 链路承载该标签 / 有流量”。
  原“刻意未实现”注记改为正向实现说明（同时保留 `ROUTE_MAP_REFERENCES_PREFIX_LIST`
  因缺 `PREFIX_LIST` 对象类型而仍不声明的裁剪）。
- `verification/objects.py` 新增 **`VlanIdentity`** 并注册进 `_DEFAULT_SCHEMAS`，
  使派生端点可过对象注册表校验；`vlan_id` 沿用 `IdentityNumber`（接受十进制字符串）。

### 3.2 VRRP 关系派生

`derivation.py` 新增 `relations_from_vrrp_observation`，在
`relations_from_observation_evidence` 分派（`READ_VRRP_STATUS` 分支）产出
**`VRRP_INSTANCE_ON_INTERFACE`**：

- 实据点（source）用 **`VrrpInstanceIdentity` 四元键** `(device, interface, vrid, family)`；
  **角色不进身份**（Master/Backup 是 fact，不是对象）。
- `source_refs` 用真实 `evidence_id`；锚点取观测 config/state Epoch 与 `collected_at`；
- 载荷不合 `VrrpStatusResponse` Schema → `MALFORMED_VRRP` 缺口；空实例表派生零条关系；
- 双地址族各产一条（不合并）。

### 3.3 VLAN 关系派生（只从显式配置）

FRR **没有任何 VLAN 观测命令**（`show vlan` Unknown command），因此 VLAN 材料**只**从
`READ_DEVICE_CONFIG` 观测的 `raw_lines` **显式配置**派生：

- 新增 `relations_from_config_observation`（`READ_DEVICE_CONFIG` 分支）；
- `_explicit_vlan_bindings` 只认两类确定性写法：
  1. **子接口命名** `interface eth0.100` → VLAN 100 承载于 `eth0.100`；
  2. **块内封装** `encapsulation dot1q <vlan>` → 该接口承载该 VLAN；
- **显式封装优先于名字推断**：一块出现 `encapsulation dot1q` 时以显式声明为准，忽略
  名尾缀推断（`eth0.100` + `encapsulation dot1q 5` 只产 VLAN 5，不产 100 与 5 两条）；
- 数字越界/多段点号/无标记 → 不产绑定；配置无接口块 → 派生零条关系；
  载荷不合 `ConfigSnapshotResponse` Schema → `MALFORMED_CONFIG` 缺口；
- **查询失败 ≠ 无 VLAN**：失败观测在 `relations_from_observation_evidence` 已按
  `OBSERVATION_NOT_SUCCEEDED` 短路；配置无显式绑定只派生零条，不构成负向证明。

---

## 4. P1-5 Scoping Prior 完善（复核结论）

`case/scoping_seed.py` 已按知识模型驱动完成，本序列复核确认三条要求全部满足：

1. **一症状多候选机制域**：`ROUTE_ABSENCE` → `ROUTE_PROPAGATION /
   ROUTE_SELECTION_INSTALLATION / ROUTING_POLICY`；`NEIGHBORSHIP_FAILURE` →
   `CONNECTIVITY / INTERFACE_STATE`；`INTERFACE_DOWN` → `INTERFACE_STATE /
   L2_CONNECTIVITY`；`VRRP_DUAL_MASTER` → `FIRST_HOP_REDUNDANCY / L2_CONNECTIVITY`；
2. **故障类别不反向决定故障机制**：播种只给机制领域与开放问句，**绝不设置
   `protocol_domains`**（协议域只能由 `infer_protocol_domains` 从文本证据来）；未知故障
   不硬编码排除——`UNCLASSIFIED` 也保留一条 `OBJECT_IDENTITY` 缺口，避免范围退化成
   “可读全部设备”；
3. **外置知识与协议知识模型统一**：协议域确立后的发现需求模板由
   `knowledge.protocols.discovery_templates_for` 按 `(symptom_type, protocol)` 供给，
   `scoping_seed.py` 不在播种层维护第二份映射，避免“知识模型改、播种层忘改”的漂移。

---

## 5. 测试证据

| 切片 | 新测试文件 | 用例数 | 覆盖要点 |
| --- | --- | --- | --- |
| Query Scope 泛化 | `tests/unit/test_query_scope_generalization.py` | 14 | 任意合法 VRF + ipv4/ipv6；回显复核 “回显给出才复核” |
| LLDP/VRRP | `tests/unit/test_lldp_vrrp_capabilities.py` | 30 | 命令模板、回显解析、空表 INCOMPLETE、开域、设备错配拒绝 |
| VLAN/VRRP 派生 | `tests/unit/test_vlan_vrrp_derivation.py` | 12 | 关系派生、缺口、显式绑定保守性、`VlanIdentity` 注册 |

新增用例合计 **37**，全量回归 **1003 passed, 4 skipped**（4 个 skip 与序列前一致）。

此外 `tests/unit/test_scoping_seed.py` 的已安装操作集合断言同步为 6 个操作，
防“新操作悄悄混进来而不自知”。

---

## 6. 未支持能力的如实状态

| 能力 | 状态 | 依据 | 系统行为 |
| --- | --- | --- | --- |
| `READ_LLDP_NEIGHBORS` | 具备能力，但**本镜像不支持**（FRR 无 lldpd） | FRR master 无 `lldpd` 目录 + 实测 Unknown command | 注册/模板/解析器就绪；实机以 `COMMAND_FAILED` 显式失败，不伪造空表 |
| `READ_VRRP_STATUS` | 具备能力；vrrpd 未运行 | 实测 “vrrpd is not running” | 显式失败（`CONNECTION_FAILED`），不伪造空实例表 |
| `READ_VLAN_*` | **无任何 VLAN 观测命令**（`show vlan` Unknown command） | 实机勘测 | VLAN 材料只从显式配置派生，观测层无 VLAN 操作 |
| `ROUTE_MAP_REFERENCES_PREFIX_LIST` | 明确裁剪 | 缺 `PREFIX_LIST` 对象类型 | 不在关系注册表声明空壳类型 |

---

## 7. 实施纪律核对

- 授权与预算纪律无回归：新操作均需注册能力后才能被规划/授权，注册表
  `operations` 集合至少有 6 个操作；
- 工具失败不作正常网络状态：LLDP/VRRP 失败均记录 `FAILED` + `error_code`，绝不解释为
  “没有链路/没有实例”；
- 关系派生保守：LLDP 无结果 ≠ 无链路；VLAN 查询失败 ≠ 无 VLAN；VRRP 角色不进身份；
- 用户报告 / Agent 推测 / 工具观测不互相静默覆盖：LLDP（观测）、VRRP（观测）、
  VLAN（配置观测）与既有用户报告 `REPORTED_CONNECTIVITY` 端点类型不同，语义键天然隔离；
- 不重实现既有 Predicate/Checker 注册表；未确立作用域明确报告，不伪造空状态；
  无大量无消费者抽象（VLAN 对象类型虽有关系消费者与 Schema 校验，但不在
  `_TARGET_SELECTOR_FIELDS` 里硬塞无人消费的投影）。
