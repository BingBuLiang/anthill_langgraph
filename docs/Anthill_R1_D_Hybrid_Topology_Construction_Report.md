# Anthill R1-D 混合拓扑构建

`structure_update` 已实际暴露于 Scoping SDK，并以已交付原文、合法事实和现有拓扑 ID 为结构依据。源码没有要求 Parser 先成功。测试确认两种生产者走同一规范身份及 SQLite Topology Pool。实际缺口是未被可信清单识别的报送邻居，先前也被当作已确认设备检查；另外原有 `GET_NODE` 依赖已知 ID，缺少精确 IP/MAC 反查。

- **RETAIN** — 原有原子 `structure_update`、精确来源、属性冲突语义、关系方向、路径算法和接收者自己的 Receipt。Scoping 的更新通过现有工具和交接保存，HVA 通过既有 Assignment 消费。
- **REPLACE** — 来源授权内的外部报送接口可用 `reporter/reported_device/name` 保持未解析身份。可信清单中的设备和任务显式拒绝对象仍受有效设备边界约束。现有路径结果保留候选来源及 `IDENTITY_GAP`。
- **ADD** — 在 `explore` 中增加 `FIND_ADDRESS`。它按实际可见接口的已报告或已配置 IP/MAC 返回候选和匹配字段的来源，支持显式路由上下文过滤。重复地址保留多个候选。正式拓扑引用仍使用 `GET_NODE` 的当前版本。地址匹配不会产生边。
- **SYNC** — Scoping Prompt 说明先复用已提交结构，再从已交付的未知或部分覆盖回显补充有用关系；未确认身份继续作为候选。

## 生产链证据

`test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` 通过原生 SDK 工具合同执行以下四种受控动作。三个辅助组共用合成原文、库存、任务、权限、命令和预算，只在测试注入处改变提取覆盖。未知格式为合成的邻居详情回显，保持 `RAW_CLI_UNPARSED`。

| 组别 | 确定性生产者 | Scoping 生产者 |
| --- | --- | --- |
| Full | 两个同名接口的地址，以及本地网关 | 从未知回显提交本地接口的候选邻居 |
| Partial | 另一设备的接口地址及本地网关 | 补本地地址及相同候选邻居 |
| None | 专项范围内关闭提取 | 从独立真实交付的捕获写入地址、网关和报送邻居 |
| Agent first | 后续读取补本地地址和网关 | 先建接口和报送邻居，后续提取沿用其规范 ID |

每组都保存 SDK 请求。Scoping 的结构提交经实际确认 Receipt，查询得同一有向 `NEIGHBOR_REPORTED` 边。GDA 在 handoff 收到该边，地址查询返回两个同地址的实际对象，路径查询返回 `PARTIAL` 及未解析身份边界。HVA 查询 Assignment 外的设备被拒，并在自身范围内查询到同一条边。SQLite 重开检验对象和边来源，实际恢复入口重建了 GDA 引用该边的中性依据。测试未用 Parser 造未知格式的拓扑，也未以地址匹配建立物理边。

针对重复地址和属性冲突，`test_address_context_and_ambiguous_attribute_preserve_independent_sources` 核对了不同上下文下的候选集合、未解决的冲突来源和已知设备边界。

定向命令由受保护 pytest 入口执行 `tests/integration/test_r1_hybrid_topology_construction.py tests/integration/test_scoping_topology_update.py tests/integration/test_unified_topology_acceptance.py tests/unit/test_topology_query.py tests/diagnosis/general_diagnosis/test_native_tools.py`，结果 62 passed。新增冲突专项单独得到 1 passed。证据在 `.anthill/ctbench/r1-free/d/`，对应审计 `d-http.json` 和 `d-conflict-http.json`。两批 External HTTP attempts 0、Real Provider requests 0、成本 USD 0。受控模型动作验证系统可执行混合构建，自主认知能力仍需真实实验。
