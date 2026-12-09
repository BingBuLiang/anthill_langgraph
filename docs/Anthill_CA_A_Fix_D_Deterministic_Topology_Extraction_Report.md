# CA-A Fix-D · 确定性拓扑提取

## 平台身份与真实格式

Q37 回放原来把 CORE 和 AGG 同样投影成 `ctbench-display`。`CTBenchSession.read` 和 `vrp_stdout` 只接收可信 VRP 平台标签，历史 CORE 回显因而走了通用归档路径。两份 CORE 的原始配置头记录相同的 V800R023C10 发行系列及各自设备名。Q37 回放清单据此加入两个显式平台条目，由 `CTBenchEnvironment.from_captures` 校验并传给适配器。该清单只提供平台身份，诊断入口仍只读取公开题面。 [Huawei 产品版本目录](https://info.support.huawei.com/info-finder/vue/en/enterprise/openSearch?keyword=NetEngine+8000+F1A-8H20Q)

两个 AGG 同时具有 `display` 命令和不同的实际配置版本头。其宽表明确包含 Physical、Protocol、IP address/Mask、VPN instance、Description 列。两份 20,589 B 归档中，地址列都为 `--`。真实 AGG 样本支持接口身份和状态，带地址、VPN、IPv6、多候选和未完成续行由合成表格补充验证。

## 变更

- **REPLACE**　CTBench CLI 用回放目录中的平台清单接入现有 VRP 提取，目录外设备及未知标签拒绝装载。Linux 和 IOS 保留现有判定，未知设备可继续归档和调查。Q1 默认平台合同沿用。
- **EXTRACT**　`extract_cli_topology` 识别已授权的静态接口宽表，写同一 Topology Pool。地址列表保留接口、地址族及已报告 VPN。未识别行继续留在原文中，缺失地址保持为空。VRP 原有接口、VRRP 绑定和宽表属性统一使用归档字节定位符。
- **RETAIN**　归档及拓扑提交走现有生产读路径。Scoping 对已返回结构更新的读操作使用现有 4 KiB 窗口上限做自动预览，仍可用 `look` 获取指定范围。既有只读、版本、Receipt、关系目录及 GDA/HVA 权限沿用。
- **INVESTIGATE**　通过实际 CTBench 环境工厂、归档 HTTP 回复、SDK Mock 和 SQLite 验证。保留独立的两个 AGG 接口候选，未从接口表推断跨设备邻接。

相对 Fix-C，生产代码与入口增加 113 行、删除 26 行，测试增加 205 行、删除 2 行。入口文件仅暂存本工作包的两处接线变更。

## 生产验收

| 样本 | 原生产拓扑结果 | 新生产拓扑结果 |
| --- | --- | --- |
| CORE_SW_01 接口表 1,353 B | 未进入 VRP 提取，原解析器离线 11 项 | 11 份接口局部属性，`FIND_ADDRESS 10.1.110.253` 返回 `Vlanif110`，保留原始行定位 |
| CORE_SW_01 VRRP 2,832 B | 未进入 VRP 提取，原解析器离线 24 项 | 六条既有 VRRP 实例与接口绑定，各属性保留来源 |
| AGG_SW_01 和 AGG_SW_02 接口宽表各 20,589 B | 0 | 各 252 个接口，例 `MGE0/0/0` 物理及协议均为 up，地址候选为空。两份归档分别按各自设备和字节定位 |

五次实际回放读取各保存一份 `raw_cli` Evidence。两个 AGG 宽表均完整校验，首次各投影 4,096 B，随后通过 `look` 定点恢复 AGG_SW_01 的表尾 80 B。Receipt 只覆盖实际发送的范围。工作台各轮线上的原文字节为 0、12,377、12,457、12,514 B，累计新交付 12,514 B，归档扫描 243,333 B。四次 SDK Mock，五次归档读取。

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python \
  .anthill/ctbench/ca-a/free-preflight/guard-sdk-transport.py \
  .anthill/ctbench/ca-a-fix/free/fix-d-http.json -q --tb=short \
  tests/integration/test_ca_a_vrp_extraction_integration.py \
  tests/integration/test_r1_topology_extraction.py tests/integration/test_p4_e3_vrp_topology.py \
  tests/integration/test_ca_a_return_only_projection.py tests/integration/test_ctbench_replay.py \
  tests/integration/test_ctbench_runner.py tests/integration/test_r1_hybrid_topology_construction.py \
  tests/integration/test_r1_cross_scope_authorization.py \
  tests/integration/test_unified_topology_acceptance.py tests/unit/test_topology_query.py \
  --basetemp=.anthill/ctbench/ca-a-fix/free/fix-d
```

60 项通过。HTTPX 与 HTTPX2 外部尝试各 0 次，真实 Provider 请求 0 次、费用 USD 0。
