# CA-A Fix-A · 结构发现与拓扑查询语义

## 基线与问题

开工分支为 `feat/repair`，HEAD 为 `0f2e24eb8491e3feaef244004ded72c2ef53bc1b`。运行包 SHA-256 为 `c503c53a8429e8a6f7e497e0b5461c0f2fd0eec300847e4c72e6f5f7c42caa36`，工作树已含 Scoping v18 Prompt、工具说明和一项测试，也有独立的实验入口、Skill 测试、归档和 Repair 改动。

三份 CA-A 归档 SDK 均记录了对同一源端网关的空地址查询。相邻请求中的合法设备目录包含 47 台设备，已建立的拓扑设备只有两个端点。原 `FIND_ADDRESS` 对空列表仍使用候选地址说明，原 `FIND_PATH` 在发送时重查，对空结果也可能只给出“没有新增拓扑”的进展提示。三次历史运行随后停滞并交接。调用轨迹记录了所选动作，模型为何选择这些动作仍未知。

## 实施

| 决策 | 生产链与消费者 | 相对开工 HEAD 行数 |
| --- | --- | ---: |
| REPLACE | `EvidenceAccess._topology` 在原授权、版本、筛选和候选结果上给出明确的局部解释。解释随相同查询的复用结果及 SDK 发送前的重新核验保留。Scoping 消费实际工具反馈。 | +29 / −5 |
| REPLACE | Scoping v18 Prompt 利用缺口选择已有材料、新观测或合法交接。`scoping_native_tools` 说明六个操作的局部查询边界。这两项沿同一生产入口进入 SDK。 | +14 / −3 |
| RETAIN | 使用现有 `authorized_investigation.network_read_operations_by_device` 和可信元数据投影。根级非种子读取继续经 Task、Gateway 和归档链核定。保留拓扑候选、版本、权限、查询复用和停滞保护。 | 0 |
| RETAIN | `AGENTS.md` §3.1、§4.2 与认知原语规格 §4.3 同步局部拓扑与调查合同。 | +4 / −0 |
| INVESTIGATE | 生产 SDK 回放、原生工具测试和混合拓扑测试覆盖不同后续动作、版本变化和 IPv4/IPv6 路由上下文。 | +268 / −1 |
| DEFER | 真实模型能否自主转向由下一轮真实认知验收验证。终止投影、Skill 交付和提取接线各由后续工作包处理。 | 0 |

Fix-A 沿用原有字段、图遍历、关系目录、角色分工和资源配置。受控续演使用独立 SQLite，历史数据使用只读连接。

## 验收

| 验收项 | 实际测试与证据 |
| --- | --- |
| CAF-T01、T02、T03、T08 | `test_ca_a_archived_negative_prefix_reaches_production_wire` 从三份归档重放真实 SDK 响应和 HTTP 原文，验证新系统 Prompt、工具说明、47 台合法目录设备、2 台已建拓扑设备及网关地址的空结果。 |
| CAF-T04、T05、T06 | `test_scoping_refines_an_address_from_delivered_material_after_empty_query` 在 SDK 上验证关系空结果、路径未知、相同查询复用和停滞累加。随后 Mock 使用已交付原文补图，仅用一次物理读取即使相同查询重新执行并返回带来源的地址。 |
| CAF-T05、T07 | 真实前缀 Run 01 后的 Mock 读取了合法非种子设备 AGG_SW_01。原文来自独立历史 Q37 归档；在续演的 SDK 中确认收到该原文。Run 02、03 的 Mock 直接交接了有依据的部分结构和未知边界。 |
| §4.8 多候选、地址族和路由上下文 | `test_address_context_and_ambiguous_attribute_preserve_independent_sources` 保留跨上下文多候选，区分 IPv4 与 IPv4 映射的 IPv6 地址，并核对不同 routing context 不混合。 |
| §4.8 授权及版本 | `test_topology_reuse_requires_same_authority_and_visible_result` 和混合拓扑集成测试验证权限改变后的复核、HVA 越界地址查询拒绝，以及查询和工作台的可引用来源。 |

| Q37 回放 | 原始 SDK 响应前缀 | Mock 后续 | Scoping SDK 调用 | 回放读取 | 新确认原文字节 | 交接 |
| --- | ---: | --- | ---: | ---: | ---: | --- |
| Run 01 | 3 | 读取未调查的合法设备，随后交接 | 5 | 6 | 2,480 B | PARTIAL / AUTONOMOUS_RETURN |
| Run 02 | 4 | 保持网关和路径未知，直接交接 | 5 | 5 | 1,813 B | PARTIAL / AUTONOMOUS_RETURN |
| Run 03 | 4 | 保持网关和路径未知，直接交接 | 5 | 5 | 1,813 B | PARTIAL / AUTONOMOUS_RETURN |

实际测试命令

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python \
  .anthill/ctbench/ca-a/free-preflight/guard-sdk-transport.py \
  .anthill/ctbench/ca-a-fix/free/fix-a-http.json -q --tb=short \
  tests/integration/test_ca_a_structural_discovery.py \
  tests/diagnosis/scoping/test_scoping_native_tools.py \
  tests/integration/test_r1_hybrid_topology_construction.py \
  tests/integration/test_r1_cross_scope_authorization.py \
  tests/unit/test_evidence_access.py \
  tests/integration/test_r1_multihop_integration.py \
  tests/integration/test_p3_scoping_execution.py \
  tests/integration/test_unified_topology_acceptance.py \
  --basetemp=.anthill/ctbench/ca-a-fix/free/fix-a
```

74 项通过。OpenAI SDK 3.57.0 的同步和异步默认客户端均来自 HTTPX2。HTTPX 和 HTTPX2 外部尝试各 0 次，真实 Provider 请求 0 次，费用 USD 0。新测试文件通过 Ruff；修改文件与 HEAD 的 Ruff 诊断差集为零，现有文件仍有基线问题。Python 字节码编译与 Git diff 空白检查通过。回放仅验证生产工具合同允许这些选择，真实模型行为仍待验证。
