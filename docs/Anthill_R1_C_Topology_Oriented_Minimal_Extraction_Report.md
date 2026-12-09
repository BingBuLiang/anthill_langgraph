# Anthill R1-C 面向拓扑的最小 CLI 提取

Q37 的 Linux 地址、路由和邻居回显，以及中间设备的 Huawei/Cisco 路由表，原先均以原文归档。现有 VRP 五类结构解释覆盖了另一组命令，与这些输入无重叠。新增提取发生在 `DiagnosisReadCoordinator.commit_read` 的原文归档之后，并随同一事务写入现有 Topology Pool。

| 命令 | 可提取的拓扑线索 | 原文继续承担的内容 |
| --- | --- | --- |
| Linux `ip addr` | 本地接口、MAC、多 IPv4/IPv6 地址和地址作用域 | Flags、生命周期和统计 |
| Linux `ip route` | 默认网关、直连前缀、出接口和按表归类的下一跳线索 | 策略规则、权重和实际转发 |
| Linux `ip neigh` | 本地接口上报告的 IP/MAC 映射及状态，支持 Q37 的 `show dev` 选择器 | 邻居状态演化，失败及未完成项留在原文 |
| Huawei `display ip routing-table` | 前缀、出接口、已有路由上下文和支持的续行下一跳 | 完整协议偏好、递归选路和黑洞行为 |
| Cisco `show ip route` | 有来源的前缀、可选出接口、下一跳及显式路由表上下文 | 所有 IOS 输出变体、路由计算和转发验证 |

- **ADD** — 新属性使用同一 `TopologyPool.ingest`、规范对象身份、版本比较和属性来源。每个来源定位实际 Observation、stdout SHA-256 和字节范围。多下一跳和声明了表的行保留其前缀和表头来源。可见视图和恢复会验证源归档、权限及版本。
- **RETAIN** — 现有 VRP 五类解释及独立结构化读取。原始 CLI 保持权威，未知格式及部分覆盖仍可交付原文。Q37 回放的 9 条 Observation 对应 9 条 Evidence，未创建路由节点或物理边。
- **REPLACE** — 原先仅有原文的已支持格式可提供少量局部结构。每份回显最多提取 32 条路由线索和 24 条邻居映射。已选前缀的识别到的多下一跳整组保留。输入检查上限为 256 KiB。超过字节上限、格式未知及不具备合格原文的观察继续走原文链。尾行捕获不完整时只采纳清楚的完整行。
- **DEFER** — 完整 RIB/FIB、全量 CLI 解析、路由对象持久化、转发模拟以及推断下一跳设备身份。

真实 Q37 前缀回放的 SQLite 和请求 13 表明，客户端 `eth0` 有本地地址、默认网关及两个报告邻居条目，Huawei Core 的 `Vlanif202` 有默认路由线索，Cisco 设备的默认路由保留下一跳和未知出接口。原文可定位，结构中没有凭地址匹配建立的链路。撤权投影检查排除了受影响设备及其衍生节点。

在同步及异步外部 HTTP 保护下执行 `tests/integration/test_r1_topology_extraction.py tests/integration/test_r1_cross_scope_authorization.py tests/integration/test_p4_e3_vrp_topology.py tests/integration/test_ctbench_replay.py tests/unit/test_topology_query.py`，得到 34 passed。测试包括两个地址族、多个地址、重复 IP、无效邻居、不同 VRF、ECMP 续行、部分输出、原文来源及未知格式回退。审计位于 `.anthill/ctbench/r1-free/c-http.json`，回放证据在同目录的 `c/`。External HTTP attempts 0，Real Provider requests 0，成本 USD 0。
