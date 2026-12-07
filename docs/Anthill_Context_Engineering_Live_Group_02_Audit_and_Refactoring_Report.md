# Anthill Q1 Group 02 复盘与整改

## 冻结条件与结果

Run 03 和 Run 04 使用 Group 01 提交 `5d2f404265bf94128e395221064b27d3c3d37fdd`、包 SHA-256 `1f27bfc4935bbb43de9ceec920f5f35aa84f470f24819fff8a4817bd20ec6b06`、GDA 角色版本 40。同一 Q1、静态环境、模型及预算。DeepSeek `deepseek-flash`、temperature 0、thinking disabled、输出 6000。各角色和报告的预算、时限及权限沿用 P0-F。 [运行索引](../.anthill/ctbench/20261208-context-engineering/group-02-index.json) [基线条件](Anthill_Context_Engineering_P0_F_Integration_Validation_Report.md)

| 指标 | Run 03 | Run 04 |
| --- | ---: | ---: |
| Case ID | `case:ctbench-q1:a13de1818a7940398fc02e60fa7ce235` | `case:ctbench-q1:c496972c23ee41a5af07211b664431a2` |
| 上海时间（12 月 8 日） | 01:52:45–01:54:00 | 01:54:15–01:55:17 |
| Scoping / GDA / HVA 实际请求 | 9 / 15 / 0 | 11 / 9 / 0 |
| 输入 / 输出 / 缓存命中 Token | 832616 / 7077 / 391680 | 651171 / 6160 / 264704 |
| 估算 USD | 0.071561640 | 0.062460162 |
| NETWORK_READ / EVIDENCE_ACCESS / ARCHIVE_SCAN_BYTES | 8 / 43 / 211109 | 8 / 35 / 168305 |
| Scoping 结果 | PARTIAL / RETURN_RESULT_ASSISTED | PARTIAL / RETURN_RESULT_ASSISTED |
| H 提交 / 认识修订 / HVA 启动 / REPORT 保存 / 送达 | 2 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| 动作准入拒绝 / 归档工具拒绝 | 0 / 0 | 0 / 0 |
| 正式结果 / 终止 | ABSTAINED / NO_PROGRESS | ABSTAINED / NO_PROGRESS |

44 次真实请求有完整用量，实际请求全部能与 SDK 摘要对账。SDK 样本均未出现配置的 API Key 字面量。本组估算 **USD 0.134021802**，两组累计 **USD 0.273290334**。运行索引 SHA-256 为 `a8fbdd6593f62bfae61a0d1d1fe2426a13545d61309c4b880728100f98c0d774`。 [Run 03](../.anthill/ctbench/20261208-context-engineering/run-03) [Run 04](../.anthill/ctbench/20261208-context-engineering/run-04) [公开费率](https://api-docs.deepseek.com/quick_start/pricing/)

| 原始档案 SHA-256 | Run 03 | Run 04 |
| --- | --- | --- |
| SQLite | `6e1539022c0d688336d65e7ecb6a7a4f93de241980708474d4b09ff9e1477161` | `0e0dd95863add9c925360a74932cd8ac8d717a29e99aabc0f23c914340e5c3a1` |
| 结果及完整 Trace JSON | `273f7871b5a7946ff511e61c3a1f3c29f81db5a32f64d5dfffa3a9f6cd0b9b9f` | `31c0b337b3cf85a762629d8c67b2dbb557d19b17bdd79a8d7ee1a7ecf3cdddf5` |

## 两次调查与职责检查

- **Scoping。** seq 190 和 seq 231 分别交接 8 份观测及 16 个拓扑引用。均交付两侧状态和阅读限制，区分对照对象和归因对象。在相同静态网中两次选择的只读命令和复读顺序不同。两案物理读取 8 次，GDA 后续调查走已存归档。
- **Run 03 GDA。** 多轮复读后，seq 408 保留重规划机会。真实请求 0020 处理候选提交，seq 415 原子保存两个未评价 H。候选一是重复实地址导致 VRRP 广告处理失败，候选二是 VLAN 120 没有经过核心间 L2 路径。两者都会导致双 Master，预测和待查条件不同。seq 416 新认识使 no-progress 清零。SDK 请求 0021–0023 继续同时展示已提交 H 和可用 `verify_open`，Agent 选择查询和重复加载，三轮之后重新触发停滞。无 Host 拒绝委派事件。
- **Run 04 GDA。** 提取两侧配置与运行回显，反复恢复原文。seq 383 重规划之后继续读取，正常 SDK 菜单始终包含候选提交及验证。没有可读材料、精确引用或机械格式问题阻止 H 提交。终态总结知道重复地址冲突，尚未建立广告传播机制。
- **HVA。** 无真实 Goal、Assignment 或 REPORT，本组无法评估工作台独立材料选择、反证和反馈采纳。Run 03 在最后只允许弃权时明确识别缺少独立报告，但当工具仍开放时没有发起。
- **结案。** 标准答案与 Run 03 主候选及两案的异常描述相关，不能替代当前 Case 的独立因果证据。两案都误以为公开分类缺少相应接口 IP 类别。题目实际包含 `interface IP error`，现有输出器可解析该分类。两案没有调用结案工具，无新增门槛错误证据。

## Context Engineering 数据

| 角色与运行 | HTTP bytes | System | Tools | 静态 | 近期 | 动态 | 原文 / 已覆盖重发 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Run 03 Scoping | 659094 | 27999 | 127996 | 7182 | 25969 | 431882 | 40718 / 24616 |
| Run 03 GDA | 1633814 | 62940 | 436067 | 160770 | 30130 | 872824 | 89877 / 73775 |
| Run 04 Scoping | 842714 | 34221 | 159754 | 8778 | 32082 | 558541 | 48493 / 32391 |
| Run 04 GDA | 935324 | 37764 | 250739 | 92520 | 18032 | 494216 | 48383 / 32281 |

Run 03 GDA 的重发覆盖最高，约占其原文的 82%。实际包同时显示 `ACCESS` 的主动读取和 `REPROJECT` 的有界续呈。两者都属于发送量，重叠统计以真正已确认的范围为准。Run 04 GDA 重发约 67%。Group 01 后，首次看到一案从重复检索进入竞争假设形成。另案依旧停滞，完整协作及原文缩减均未观察到稳定改善。任务相同且调查路径不同，此比较用于定位工程问题。

## 分类与整改

| 观察 | 分类 | 本轮处置 |
| --- | --- | --- |
| `verify_open` 的实际外层说明要求使用历史 Host-issued hyp ID，嵌套 `premise.related_hypotheses` 实际是可选字段 | B。SDK 请求 Run 03 0021–0023 与 Run 04 正常轮可复查 | 外层说明明确两模式。局部 `premise` 用一个可观测且会改变判断的条件，相关 H 引用可选。完整机制仍使用已提交的 Host 假设引用。 |
| Run 03 建 H 后继续复读，Run 04 未建 H | C/E | 保留第 40 版角色指引，观察修正工具误导后的行为。Host 不选择需要验证的命题，未添加强制派发。 |
| 重复原文与 Workbench 大 | B/E | 保留精确引用、范围及已确认状态。主动复读与必要续呈的权衡需要真实验证，不据两案削减已授权视图。 |
| 分类误读与现有 Read Gate、P2、P3 缺口 | C/D | 保留现有题目、分类、预算和结案合同。两案没有因调用合法 Goal 或标签错误被 Host 拒绝。 |

**REPLACE** `VerifyOpenAction` 对外工具说明及 `VerificationPremise.question` 字段说明。**RETAIN** 现行 premise/full_mechanism 的字段结构、目标权限、实际生产 dispatch、E–C–H、REPORT 完整 Gate。**DELETE** 外层要求一律使用历史 H ID 的笼统措辞。Schema 回归检查两个模式的字段集合和所有既有真实授权路径。最终包 SHA-256 为 `e458fc965edd90a8cc42149eb748d9a0605f9c48d35cd071e27904d691163ad2`。

## 免费回归

```sh
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider \
  tests/diagnosis/general_diagnosis/test_native_tools.py tests/integration/test_p0_c_knowledge_access.py \
  tests/integration/test_verify_open_controlled.py tests/integration/test_c3_report_authority.py \
  tests/integration/test_ctbench_runner.py --basetemp tmp/anthill-group-02/targeted
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider
git diff --check
git diff --cached --check
```

[定向日志](../tmp/anthill-group-02/targeted.log) [全量日志](../tmp/anthill-group-02/full.log)

定向 **73 passed**，全量 **1497 passed, 1 skipped**。两个模式保持既有真实核定和持久化，低风险修改通过本阶段免费回归。允许用此提交进入最后两次实验。新版说明能否帮助真实模型选择独立判别问题，留待 Group 03 观察。
