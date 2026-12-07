# Anthill Q1 Group 01 复盘与整改

## 冻结条件与结果

两次真实 Case 均从 P0-F 提交 `121d49c43661b406c92d69cbeb46592961806afa` 启动，实际包 SHA-256 为 `69e3f610aac5471f3bdc6be61be51e0028fd0b7df426e211252adc0b91488d2d`。Q1 公开任务、静态捕获、读域和预算一致。DeepSeek `deepseek-flash`，temperature 0，thinking disabled，最大输出 6000，沿用 P0-F 核对的现有预算和时限。GDA 角色版本 39。两次 Case 的 SQLite、Trace 和 SDK 样本相互独立。 [运行索引](../.anthill/ctbench/20261208-context-engineering/group-01-index.json) [基线验收](Anthill_Context_Engineering_P0_F_Integration_Validation_Report.md)

| 指标 | Run 01 | Run 02 |
| --- | ---: | ---: |
| Case ID | `case:ctbench-q1:2e2b6f6e7e954696a3ad1803ef057a30` | `case:ctbench-q1:918d2b7f606b40ea9b291e2c3acf8ba1` |
| 上海时间（12 月 8 日） | 01:43:51–01:45:04 | 01:45:29–01:46:32 |
| Scoping / GDA / HVA 实际请求 | 13 / 9 / 0 | 7 / 12 / 0 |
| 输入 / 输出 / 缓存命中 Token | 785309 / 6660 / 289024 | 697421 / 6021 / 328320 |
| 估算 USD | 0.079305822 | 0.059962710 |
| NETWORK_READ / EVIDENCE_ACCESS / ARCHIVE_SCAN_BYTES | 9 / 40 / 199537 | 9 / 39 / 258392 |
| Scoping 结果 | PARTIAL / RETURN_RESULT_ASSISTED | PARTIAL / RETURN_RESULT_ASSISTED |
| H 提交 / GDA 修订 / HVA 启动 / REPORT 保存 / 送达 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| GDA 动作及结案准入拒绝 / 归档范围工具拒绝 | 0 / 2 | 0 / 0 |
| 正式结果 / 终止 | ABSTAINED / NO_PROGRESS | ABSTAINED / NO_PROGRESS |

41 次尝试均有 Provider 用量，全部 SDK 请求都有对应审计样本。本组估算 **USD 0.139268532**。请求、响应和归档均存于各自运行目录。SDK 样本逐个检查未出现配置的 API Key 字面量。完整索引 SHA-256 为 `a469ea12878d86e17338f7ace748a01d718179061d103550ff4eb0b021147036`。 [Run 01](../.anthill/ctbench/20261208-context-engineering/run-01) [Run 02](../.anthill/ctbench/20261208-context-engineering/run-02) [公开费率](https://api-docs.deepseek.com/quick_start/pricing/)

| 原始档案 SHA-256 | Run 01 | Run 02 |
| --- | --- | --- |
| SQLite | `fa01a651c93770197ff5cc43aad18ee0ed6681d7fc5ed9ac82408e607da3d954` | `17e1bff421d370a104b4b1d7548770d0b750e3a50c39e21bf38e743481981ccc` |
| 结果及完整 Trace JSON | `fd6d4747b07f0c0ffc5216cad36e35939149bb7a9f590bca3f829b166a02f0ba` | `6025755abd5a2cf5d24b22fcb5f141ce802e820b1ec58c2cfbfef2b92058c3dc` |

## 两次调查

- **Scoping。** Run 01 在 seq 263 交接 9 份观测和 16 个拓扑引用，列出两侧运行状态、重复实地址和数据缺口。seq 106、150、156、244、250 的重复请求复用归档，均未多做物理读取。Run 02 在 seq 159 交接 8 份观测和 16 个拓扑引用，缺少对照侧条目的正文，明确标为未解。两者把 CORE_SW_02 作为对照，均未提交正式假设或因果结论。
- **GDA。** Run 01 seq 276 加载 Skill，随后多批次取得两侧配置、VRRP 输出和其他材料。SDK 请求 0016 同时呈现两份核心运行捕获和 217、181 字节的配置。之后 seq 371、392、411、435 连续无新增认识，seq 417 曾获得重规划机会。Run 02 seq 238 使用允许的只读入口取得对照侧配置，一次 GDA 实际网络读取纳入 9 次 Case 总读取。SDK 请求 0014 已呈现两侧短配置。seq 337、359、378、399 连续停滞，seq 381 曾重规划。两次在关闭前的正常轮次均实际暴露 `propose_hypotheses` 和 `verify_open`，无相关动作准入失败。
- **HVA 及协作。** 两次均未发起 Goal。工作台与工具实际可用，不能从这两次得出独立 HVA 运行、REPORT 消费或 D4 行为改善的结论。
- **最终诊断。** 两案均确认双 Master。Run 01 指出相同实地址是具体异常并保留传播未证实的限制。Run 02 认为待验证的路径或广告条件仍无法区分，未选择该配置。事后与本地标准答案比对，目标是 `Core_SW_01;Vlanif120;interface IP error`。Run 01 触及共同配置异常，但没有通过独立验证及完整 Gate。Run 02 仅完成症状和约束定位。两次均无可信的正式配置级 RCA。Run 01 对分类缺失的描述与公开题目实际含有 `interface IP error` 不符。它没有提交动作，无法归因于 Host 的标签校验。

## 实际上下文摩擦

| 角色与运行 | HTTP bytes | System | Tools | 静态 | 近期 | 动态 | 原文 / 已覆盖重发 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Run 01 Scoping | 1079446 | 40443 | 191512 | 10374 | 40983 | 733238 | 64306 / 44108 |
| Run 01 GDA | 1032495 | 34425 | 250739 | 102906 | 19787 | 576595 | 46068 / 29966 |
| Run 02 Scoping | 536471 | 21777 | 96238 | 5586 | 23420 | 358237 | 34321 / 18897 |
| Run 02 GDA | 1396212 | 45900 | 344570 | 128308 | 29171 | 783258 | 94902 / 71961 |

原文是消息组件的子集。重复范围按主体、来源和已确认覆盖计算。动态视图在两次实际 GDA 运行均大于 Tools。重复原文集中在 Agent 主动取相同窗口和紧接着的缓存续呈。近期互动保留了请求结果，连续读取仍未转成可持久化的候选或判别性问题。Run 01 seq 342、410 是归档范围拒绝，两次均请求 `[0,4785)`，超过现有 4096 字节单窗上限。拒绝时已有 `max_window_bytes` 与默认范围反馈，但 read 的参数描述只提示半开区间。未发现合法范围或版本被拒绝的反例。D1 的固定输入成员稳定性取自免费测试，两次自主 Scoping 的足迹和初始投影不相同。D3 的目录到原文访问在两次均真实发生，D4 仍需实际委派才可观察。

## 分类及整改

| 问题 | 分类 | 处置 |
| --- | --- | --- |
| 在拥有具体配置异常和可区分条件后仍重复取原文，两次未创建可委派候选 | C，伴随 B 类检索摩擦 | 将 GDA 角色指引从 39 更新为 40。已有可解释机制和授权候选对象时可保存未评价 H，明确可检查的必要条件。复读对应具体缺失细节。整体未决时，仍可发起有判别价值的局部验证。 |
| Run 01 的归档范围拒绝 | B/E | 保持区间保护。只在一案重复出现，且工具已返回上限和恢复范围。为单独观察本轮角色指引的效果，暂保留参数描述。 |
| Run 01 误读题目评价分类 | C/E | 保留证据，当前只调整通用调查指引。公开分类和诊断准入保持既有合同。 |
| 独立验证没有启动，当前 Read Gate 与 P2 能力仍存在 | D | 本组未发现合法 Goal 被阻断。保留现有可读授权、完整 Gate、终态及停止条件。 |

`diagnosis.md` 的三处措辞替换着重于已观察到的跨运行行为，未加入设备、命令、根因、固定步骤或假设数量。Host、材料工作台、Scoping、HVA、预算和既有证据保护保留。新增持久化对象及新认知路径均为零。变更后包 SHA-256 为 `1f27bfc4935bbb43de9ceec920f5f35aa84f470f24819fff8a4817bd20ec6b06`。

## 免费回归

```sh
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider \
  tests/integration/test_p0_c_knowledge_access.py tests/integration/test_p0_d_hybrid_context.py \
  tests/integration/test_c3_report_authority.py tests/integration/test_ctbench_runner.py \
  --basetemp tmp/anthill-group-01/targeted
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider
git diff --check
git diff --cached --check
```

[定向日志](../tmp/anthill-group-01/targeted.log) [全量日志](../tmp/anthill-group-01/full.log)

定向回归 **63 passed**，包含折叠引用、原生 `verify_open` 和独立 REPORT 准入。全量 **1497 passed, 1 skipped**。软件保护检查通过，可进入 Group 02。角色指引能否使真实 Agent 转向判别调查，仍待 Group 02 观察。
