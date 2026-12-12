# Anthill Workbench Q37 验收

## 2026-12-12 原文首交与跨角色证据整改（离线）

**取消默认 Case 原文累计首交上限。** 三次录制中的 GDA 都在首个请求拿到了更多原文。计量仍按执行主体和未交付字节区间进行，显式配额照常生效。未设上限时余额为 JSON null。保留扫描上限 64 MiB、独立任务局部限制、实际 Provider 输入容量和归档校验。首交量是单独计量的原文字节，不等于模型输入 tokens 或单轮 Workbench 大小。

[逐请求对照](Workbench_Q37_handoff.json) · [变更索引](Workbench_changes.md) · [回放脚本](../scripts/replay_workbench_handoffs.py) · [验收脚本](../scripts/audit_workbench_handoffs.py)

### 三份 Trace 的原样段

用 17:05:48 这组三次实验的 SDK 响应和 SQLite 归档重建独立 Case。走生产 Host、静态设备回显和 SDK MockTransport，无外部模型调用，新增费用为零。按设备、命令与原文摘要匹配观测，精确区间和摘要匹配 span，重绑新 Case 的引用。逐条核对角色、模型参数、调用 ID、工具名和工具结果配对。模型为 deepseek-flash，thinking disabled，temperature 0，max_tokens 6,000，Scoping 研究模式 24 次，Case 不限调用与墙钟。

| 运行 | 录制响应执行数 | GDA 首轮 Workbench 字节，原 → 新 | GDA 首轮原文字节，原 → 新 | 原样段结果 |
|---|---:|---:|---:|---|
| 01 | 23 / 35 | 103,512 → 117,996 | 43,914 → 65,118 | 重复搜索后触发 NO_PROGRESS，第 23 次只允许 respond，录制的 look 被拒，STOPPED |
| 02 | 37 / 37 | 119,759 → 156,388 | 52,689 → 94,733 | 原 complete 仍被拒，以下单列受控续接 |
| 03 | 28 / 28 | 112,391 → 119,582 | 56,269 → 66,720 | partial，未产生 REPORT |

基线取 SDK 归档中脱敏前的 components，回放按同一算法计量。下文历史付费审计基于脱敏后的 body，01 的 GDA 首轮文本少计 82 字节。Workbench 还受拓扑、历史与反馈变化影响。只对比同序号输入，不能把总字节差全部归因于额度。新默认配置按原序执行 88 / 100 个录制响应。提前停止和对照分支分别计数。

**01 · 区分可用证据和调查进展。** 原样段的 GDA 发生一次 ALREADY_IN_CONTEXT、两次 OK 和两次 REUSED_QUERY。原来的额度拒绝会冻结无进展计数，现在重复查询没有新增认识。第 23 次的 look 在终结阶段不可用，未继续派发 HVA。未修改进展或停止规则。

- 显式恢复原 131,072 字节上限后，35 / 35 个响应全部执行，首交 122,599 字节，GDA 6 次 MODEL_RAW_BYTES_EXHAUSTED。第 34 次 partial 仍因 EVIDENCE_SPAN_NOT_DELIVERED 被拒，第 35 次 partial 获准。
- 另一独立对照只跳过原第 21–23 次重复搜索，使用新默认配置。执行 31 个录制响应后，原第 34 次 partial 直接获准，无须第 35 次重提。首交 143,803 字节。两条对照中前提报告均已交付、适用、由部分诊断采用，不具备完整 RCA 资格。不能把跳过搜索解释成模型自主调整。

**02 · 配置范围与结案分别核验。** 原始录制中，网关 show running-config 共 10,144 字节。GDA 只有 [8192,10144)，HVA 在第 29 次已看到全文，但第 35 次 REPORT 也只引用了这份配置的尾段。报告所述结论不赋予 GDA 其他范围的引用权。

整改后，GDA 从第 25 次已收到 [0,4096)、[4096,8192)、[8192,10144)。第 36 次接收报告和第 37 次结案时仍保留全文。GigabitEthernet1 下独立的 ip nat inside 位于中段。两个主体都有该范围的独立实质交付记录。

本次录制因首交上限解除，早于 REPORT 就补齐了配置。跨角色补交另由端到端测试隔离验证。测试限制 GDA 的常规交接只给尾段，HVA 恢复全文后仍只引用尾段。Host 取已提交报告涉及的观测，在 HVA 当前有效且实际确认的 stdout 范围内提供定位。GDA 重新经过自身权限、归档和发送确认取得缺失片段。正式 REPORT 的依据仍只有尾段。未确认、失权、摘要不符或未独立交付的范围不能借用对方资格。

| 02 的请求 | 唯一变动 | Host 结果 |
|---|---|---|
| 37，录制 | 原始参数仅重绑同源引用 | 同时报 CONFIGURATION_ANCHOR_RANGE_MISMATCH 和 SELECTED_HYPOTHESIS_IS_ALTERNATIVE |
| 38，受控 | 只把 selected[0].anchor.evidence 换成 GDA 已确认收到的 [4096,8192) 引用 | 范围错误消失，仍拒绝把选中的同一假设当备选 |
| 39，受控 | 在第 38 次基础上仅清空这条自我比较 | complete 获准。保持原 destination、设备、配置条目、机制、依据列表和 REPORT 不变 |

第 36–39 次每次仅出现一份完整 REPORT，已交付、适用、具备完整机制资格，修订和正式响应均采用。前 37 次 Workbench 累计 2,723,397 → 2,779,112 字节，两个受控请求未计入该对比。首交 168,648 字节。第 39 次输出为 `BJHQ_CSR1000V_GW_01;114.114.114.114;NAT external interface attribute misconfiguration or missing configuration`。**该结果只验证 Host 对这项 RCA 的准入，不能证明模型自主纠错、覆盖 Q37 的全部故障或补填 destination。** 录制中的 destination 本就存在。

**T08 恢复复核。** 首次只读恢复发现 REPORT 仍适用但结案资格丢失。递归交付来源中有一条 FW_02 失败调用，它没有输出流，也没有生成 Evidence。旧恢复逻辑要求该执行记录具备原文归档。修正只适用于通信来源中的 FAILED、UNAVAILABLE、无原始流且无任何关联 Evidence 的失败事实，仍检查任务、请求匹配、权限、时效、epoch 和记录摘要。原文、Topology 和 Evidence 校验不使用此例外。

仅重跑只读恢复，未重写 Case、交付或诊断。相同 SQLite 在原权限下恢复的诊断对象和 REPORT 审计字段与执行终态一致，无失效引用。状态为 HISTORICAL_NETWORK_STATE_UNCHECKED，表示历史结果可追溯，未重新查验现网。撤销失败调用涉及设备的读取权限后，原报告进入失效引用，结果为 INVALIDATED。

**03 · 未改变验证准入。** 28 个录制响应完整执行，首交 116,947 字节。第 25 次同时提交两个 verify，随后两次以多个目标申请完整机制验证，均被拒。未启动 HVA，未生成独立报告，最终仍为部分诊断。

### 验收边界

三条默认回放的 GDA 首交余额均为 null，MODEL_RAW_BYTES_EXHAUSTED 为零。五条路径逐请求检查同一主体的已见区间连续性、重复材料、重叠原文、重复完整 REPORT / HANDOFF、旧视图、内部管理字段和工具历史配对，未发现违规。23 / 37 / 28 个录制响应分别含 53 / 75 / 50 个工具调用。T12 的 01 原样路径仍有无进展早停，不能宣称三条录制都完整执行或都获得完整诊断。

回归分两批执行。首交和交接调整后的单元、诊断与选定集成测试 1,232 项通过。恢复修正后再次执行单元、诊断、SQLite 恢复、证据完整性、配置锚点、REPORT 权限、跨角色交接及结案相关测试，1,230 项通过。两批覆盖重叠，不相加。最终同库离线审计与 git diff --check 通过。

### 离线复现

在仓库根目录使用新的输出路径。回放目录包含原始材料，仅将汇总 JSON 用于交付。

```sh
export PYTHONPATH=.:src:scripts
d=.anthill/ctbench/q37-handoff-check
mkdir -p "$d" "$d-control" "$d-cap"
for i in 1 2 3; do
  .venv/bin/python scripts/replay_workbench_handoffs.py "$i" --output "$d"
done
.venv/bin/python scripts/replay_workbench_handoffs.py 1 --output "$d-control" --omit-repeated-searches
.venv/bin/python scripts/replay_workbench_handoffs.py 1 --output "$d-cap" --original-cap
.venv/bin/python scripts/audit_workbench_handoffs.py "$d" > docs/Workbench_Q37_handoff.json
```

## 2026-12-12 真实 Agent 付费实验（整改前）

**三次独立启动，两个正式部分诊断，一个中断，没有通过结案准入的完整 RCA。** 共 100 次已结算调用。仅第 2 次尝试完整结案，首次提交已填写 `destination=114.114.114.114`。三次都没有收到缺少 destination 的反馈。**自主补填能力未验证，不能从一次首填正确推断纠错成功。** 下文 T01–T13 是离线合同验收，不能当作真实诊断成功率。

[真实请求逐轮数据](Workbench_Q37_live.json) · [只读复核脚本](../scripts/audit_workbench_live.py) · [离线对照数据](Workbench_Q37_offline.json)

### 方法与成本

原始基线为 `20261212-125220-Q37`。三次按顺序使用生产 Host、真实模型和本地 CTBench 静态设备回显。每次创建独立 Case、SQLite、原文归档和 SDK 历史，未给 Agent 注入标准答案、之前运行的材料或纠错提示。三次启动记录的代码包摘要相同（f4ad5b96 开头），均为 1a2518e 上的未提交工作树。第 3 次启动前本地模拟服务恢复，使用同一 CTBench_question 目录。原始归档与本轮代码不同，不能将跨运行差异直接归因于某一项整改。

固定 deepseek-flash，temperature 0，thinking disabled，max_tokens 6,000。Scoping 研究模式、宽拓扑、24 次调用，首轮显示 600 秒及 73,728 字节原文额度。GDA 入口均显示 20 次调用和 20 个监督轮次。Case 无总调用次数和墙钟限制，原文首交 131,072 字节、扫描 67,108,864 字节、SCOPE_PIVOT 2。每次费用上限 3 美元。按本地账本每百万输入 0.30 美元、输出 1.20 美元计算，未扣缓存优惠，实际扣款以服务商账单为准。

| 运行 | Scoping / GDA / HVA 请求 | 输入 tokens | 输出 tokens | 估算美元 | 正式结果 |
|---|---:|---:|---:|---:|---|
| 01 | 17 / 12 / 6 | 1,773,719 | 36,448 | 0.5758533 | partial |
| 02 | 24 / 5 / 8 | 1,830,780 | 26,436 | 0.5809572 | 中断，最后的 complete 被拒 |
| 03 | 23 / 5 / 0 | 1,364,906 | 19,136 | 0.4324350 | partial |
| 合计 | 64 / 22 / 14 | 4,969,405 | 82,020 | 1.5892455 | 0 次完整结案 |

第 2 次中断后未再启动替补实验。其只读审计使用 SQLite 已提交事件、最后实际出站的资格视图及 SDK 响应，缺少正式终态的字段保留 null。归档根目录为 `.anthill/ctbench/20261212-170548-Q37-workbench/`，各次目录为 run-01 至 run-03。每次使用以下生产参数。第二条命令只读，不产生模型费用。

```sh
export PYTHONPATH=.:src:scripts
# 付费启动参数。RUN_DIR 必须是新的独立目录。
.venv/bin/python -u scripts/run_ctbench.py --question 37 --model deepseek-flash --no-case-call-limit --no-case-deadline --archive-sdk --run-dir "$RUN_DIR"
.venv/bin/python scripts/audit_workbench_live.py .anthill/ctbench/20261212-170548-Q37-workbench/run-0{1,2,3} --output /tmp/Workbench_Q37_live.json
```

### Workbench 与驻留

按下文离线审计的相同字节口径统计。三次合计 Workbench 7,535,452 字节，SDK 14,943,000 字节，跨请求累计可见原文 3,359,049 字节。计算同一执行主体相邻两次输入时，按 Observation、流和字节区间比较。跨主体交接不算淘汰。逐轮 JSON 的 resident 用本次运行内的观测序号、流和半开区间记录，不导出原文。

| 运行 | Workbench 累计 | Workbench 中位数，Scoping / GDA / HVA | 原文峰值，Scoping / GDA / HVA | Case 已计费原文字节 |
|---|---:|---:|---:|---:|
| 01 | 2,748,405 | 80,119 / 103,837 / 39,477.5 | 62,418 / 43,832 / 16,103 | 122,599 |
| 02 | 2,723,397 | 80,184 / 123,729 / 52,622.5 | 53,807 / 52,689 / 20,108 | 126,604 |
| 03 | 2,063,650 | 70,230 / 120,294 / 无 | 49,916 / 56,269 / 无 | 106,496 |

100 个请求中，旧三视图、全量命令字段、六项内部管理字段、同请求重复材料及重叠字节、多余完整 REPORT 和 HANDOFF 均为零。历史调用和工具结果 ID 逐个配对。未发现同一执行主体已经看到的原文字节在下一次输入中消失。**跨角色交接存在实际缺口。** 三次 GDA 首次投影后可用 MODEL_RAW_BYTES 均为零，Case 仍可能有为其他角色预留的额度。前两次 GDA 均有 look 被 MODEL_RAW_BYTES_EXHAUSTED 拒绝。材料可定位不等于当轮有额度恢复。

### 逐次复盘

**01 · 前提反证被采用，证据引用纠正成功。** Scoping 进行了 22 次物理读取，第 17 轮因无进展交接。CORE_SW_01 路由表在第 5 轮显示 [0,4096)，第 6 轮补齐至 6,428 字节。第 18 轮 GDA 收到 22 份材料索引，但该表只有 [4096,6428)。网关配置同样只交付 [8192,10144)。HVA 从 5 份相关材料起步，第 28 轮已看到完整网关配置。

第 32 轮 HVA 反驳了“接口属性配置正确”这一前提，报告为 REFUTED / PREMISE_ONLY。第 33–35 轮每轮只出现一次完整报告。终态确认已交付、适用、被部分诊断采用，未记为修订采用，无完整 RCA 资格。第 34 轮提交 partial 因 basis[0] 的 span 未交付而被拒，第 35 轮改用已交付依据后通过。GDA 指出 BJHQ_CSR1000V_GW_01 的 GigabitEthernet1 被配置为 NAT inside，符合标准答案中的网关故障项。未验证实际流量转换，未给出另外两项标准根因。没有 destination 缺失反馈。

**02 · 完整机制通过独立验证，配置行引用失败。** Scoping 进行了 27 次物理读取，第 24 轮因模型额度交接。路由表第 9–10 轮补齐，第 25 轮 GDA 只收到尾段和 27 份材料索引。第 26 轮可见两次 look 额度拒绝。第 28 轮 HVA 初始视图为 5 份材料，下一轮恢复完整网关配置。第 35 轮报告 SUPPORTED / FULL_MECHANISM，保留未采集实际转换表的限制。第 36 轮 GDA 收到正文并提交 revise，提交记录含报告引用。第 37 轮正文仍只出现一次，conclusion_readiness 将其列为 eligible，e_gate 为 SATISFIED。

第 37 轮 complete 选择网关 NAT 外部接口属性异常，destination 已正确填写，引用了该报告。但所选配置范围 [8192,10144) 只有包含 NAT 相关词的其他命令，未覆盖 GigabitEthernet1 下独立的 ip nat inside 配置行。HVA 可见的 [4096,8192) 中有该行。Host 返回的首项错误为 CONFIGURATION_ANCHOR_RANGE_MISMATCH，字段为 selected[0].anchor.entry。完整错误列表还包含 SELECTED_HYPOTHESIS_IS_ALTERNATIVE。中断时已记录拒绝与纠错状态，无第 38 个请求，不能声称 GDA 已收到该反馈或完成纠正。该候选对应一项标准根因，未形成正式 RCA。

**03 · 验证请求未获准入，未产生 REPORT。** Scoping 进行了 18 次物理读取，第 23 轮因无进展辅助交接。路由表第 7–8 轮补齐，第 24 轮 GDA 收到完整 [0,6428)。第 25 轮并发提交两个 verify 被 SINGLE_ACTION_REQUIRED 拒绝。第 26、27 轮改成单个 verify，但均为两个目标、distinguish 和 full_mechanism。Verify.check_coverage 要求完整机制只绑定一个目标，多目标区分需使用 premise。实际反馈为 INVALID_TOOL_ARGUMENTS，仅提示检查根路径字段组合。无 HVA 调用、无报告、无独立验证资格。

第 28 轮在纠错额度耗尽后提交 partial，提出 FW_01 缺省路由缺失、核心与防火墙之间可能形成环路、上游缺少回程路由等解释。诊断摘要把环路说得较确定，未决项又承认仍需验证，不能据此确认转发环路。未命中标准答案中的设备与机制组合，未进入 destination 校验。

### 真实验收结论

- **destination 自主纠错未覆盖。** 100 个请求中无缺失拒绝，也没有反馈后重提样本。一次首填正确、一次证据引用纠正都不计入该指标。历史固定回放的六次拒绝也不能作为真实自主纠错样本。
- **REPORT 消费有正例，完整 RCA 未通过。** 两份报告均有交付和消费记录。前提反证用于 partial，完整机制报告用于 revise 和一次未通过的 complete 尝试。第 3 次没有报告可消费。离线 T08 的位置变化对照仍独立成立。
- **标准答案只用于事后核对。** 三项为网关 NAT 外部接口属性、FW_01 安全策略用户放行和 FW_02 全局 VRRP 热备。第 1 次部分诊断和第 2 次被拒候选各涉及第一项，三次均未给出完整集合。未把同设备的不同故障机制记作命中。
- **后续排查重点** 是 GDA 首交额度分配与关键配置原文缺口，以及 verify 字段组合错误提示。实验期间未修改生产准入、额度和模型提示词，未额外制造错误答案诱发纠错。

## 离线验收与原始 Q37 对照

### 离线复现条件

使用本地归档 `.anthill/ctbench/20261212-125220-Q37`、原始设备回显、SQLite 记录及 SDK 请求响应。原始 40 个请求中，前 38 个有可回放响应，最后两个只有请求。使用生产 Host、StaticReplay、OpenAI SDK 和 httpx MockTransport，使用独立临时库。按原始观测身份、字节区间和切片内容重绑定引用。只在角色相同的连续前缀内比较。没有向设备或模型服务发送新请求，无付费调用。该对照仅评估固定响应下的 Host 行为。

```sh
export PYTHONPATH=.:src:scripts:tests
.venv/bin/python scripts/audit_workbench_replay.py --replay --run-dir "$(mktemp -d)/q37" --output /tmp/workbench-q37.json
```

预算取自原始 termination.verification_budget_limits 和首轮 SDK。Case 无总时限，LLM_CALL、NETWORK_READ、EVIDENCE_ACCESS 无总次数上限，ARCHIVE_SCAN_BYTES 为 67,108,864，MODEL_RAW_BYTES 为 131,072，SCOPE_PIVOT 为 2。初始 Scoping 使用宽拓扑、24 次调用、600 秒、50,331,648 字节扫描额度和 73,728 字节原文首交额度。第 22 个请求进入 GDA，两边均剩 20 次调用和 20 个监督轮次。各阶段实际消耗由 Host 计算。审计脚本遇到预算不符、未收到全部 38 个响应或调用身份错位会报错。去掉 `--replay` 可对已有运行目录单独统计。

## SDK 对比

[逐轮 JSON](Workbench_Q37_offline.json) 保留每个请求的角色、字段字节数、可见区间、管理字段及重复次数，不包含原文。Workbench 沿用 CTBench SDK 审计口径，从最后一条 user 消息移出静态任务字段。last_user 是该消息完整 UTF-8 字节数，sdk 是完整请求体按紧凑 JSON 重编码的字节数。fields 分别计量字段值，包含静态字段，不含字段名和外层分隔符，不能直接相加代替整包。raw 是每次请求中原文 UTF-8 字节总量，跨请求保留会重复计入。overlap 仅统计单个请求内按 Observation 和流归组的重叠字节。

38 个原始响应全部由 Host 接收，覆盖 21 个 Scoping、10 个 GDA、7 个 HVA 请求。75 次工具调用的 ID、名称和请求角色均匹配。38 轮原生历史工具顺序一致，调用与结果均配对。运行时引用按新 Case 重绑定。回放状态为 ABSTAINED，停止码为 ABSTAIN。第 39 个请求使用受控弃权收尾，未纳入以下统计。动态余额、标识和时间戳会使复跑字节数略有波动。

| 同一前缀累计 | 归档 | 回放 | 变化 |
|---|---:|---:|---:|
| Workbench 字节 | 3,943,451 | 2,663,387 | -32.5% |
| 最后一条 user 字节 | 4,079,884 | 2,780,290 | -31.9% |
| SDK 请求体字节 | 7,182,027 | 5,529,204 | -23.0% |
| 原文字节 | 851,616 | 1,067,742 | +25.4% |
| 原文重叠字节 | 0 | 0 | 持平 |
| 全量命令字段次数 | 7 | 0 | -100.0% |
| 三种旧字段总次数 | 108 | 0 | -100.0% |
| 三视图同时出现的观测次数 | 416 | 0 | -100.0% |
| 抽查的六种管理字段总次数 | 2,458 | 0 | -100.0% |
| 多余完整 REPORT 数 | 6 | 0 | -100.0% |
| 多余完整 HANDOFF 数 | 0 | 0 | 持平 |

| Workbench 中位字节数 | 归档 | 回放 | 变化 |
|---|---:|---:|---:|
| gda | 143,643.0 | 123,727.0 | -13.9% |
| hva | 147,251 | 38,549 | -73.8% |
| scoping | 91,763 | 73,206 | -20.2% |

| 请求 | 归档 Workbench | 回放 Workbench | 观测数 | 原文字节 | 完整 REPORT 数 |
|---|---:|---:|---|---|---|
| 6 scoping | 58,295 | 40,244 | 8 → 8 | 15,530 → 15,530 | 0 → 0 |
| 7 scoping | 64,621 | 45,531 | 8 → 8 | 20,398 → 20,398 | 0 → 0 |
| 11 scoping | 92,013 | 73,206 | 14 → 14 | 32,322 → 37,138 | 0 → 0 |
| 22 gda | 121,468 | 94,767 | 20 → 20 | 32,768 → 40,854 | 0 → 0 |
| 23 gda | 120,888 | 94,939 | 20 → 20 | 32,321 → 40,854 | 0 → 0 |
| 25 hva | 129,557 | 26,904 | 20 → 6 | 2,287 → 2,287 | 0 → 0 |
| 29 hva | 155,576 | 45,327 | 21 → 12 | 15,187 → 15,351 | 0 → 0 |
| 31 hva | 169,075 | 58,976 | 21 → 12 | 15,187 → 15,351 | 0 → 0 |
| 32 gda | 142,938 | 123,154 | 21 → 21 | 29,918 → 44,859 | 1 → 1 |
| 33 gda | 144,456 | 125,061 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |
| 34 gda | 144,348 | 124,300 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |
| 35 gda | 144,910 | 124,300 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |
| 36 gda | 144,910 | 124,300 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |
| 37 gda | 144,910 | 124,300 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |
| 38 gda | 138,595 | 117,477 | 21 → 21 | 29,918 → 44,859 | 2 → 1 |

首个 HVA 请求（25）最后一条 user 从 133,446 降至 30,793 字节。授权仍覆盖 47 台设备。删除的 786 个组合原占 82,694 字节。原 Summary、Catalog 和 Working Set 的值分别为 8,063、9,363、5,614 字节。新 materials 为 4,912 字节，拓扑 10,857 字节，认识图 2,777 字节，技能目录 5,813 字节。

### 驻留轨迹

CORE_SW_01 的 display ip routing-table 在 Scoping 第 6 个请求显示 [0,4096)，第 7 个请求补齐 [4096,6428)。旧投影从第 11 个请求起仅剩尾段。GDA 第 22 个请求只有头段，第 23 个请求仅剩尾段。新投影第 7–24 个请求持续覆盖 [0,6428)，两个不相交片段分别保留原引用。第 25 个请求切换到独立 HVA，其初始材料按 Assignment 选择，未继承 GDA 的原文交付资格。第 29–31 个请求 HVA 可见完整路由表，第 32 个请求回到 GDA 后一直完整驻留到第 38 个请求。容量单测另用 28,672 字节填充材料和同尺寸路由表验证跨 32 KiB、真实 fits 拒绝、审计和恢复。

### 通信与资格

第 32 个请求用 feedback 首次交付 HVA REPORT，SQLite 确认后由 verification_reports 提供当前正文。独立取原始第 33–40 个请求的 REPORT 和真实交互做固定输入测试，各有两份相同正文。新投影在保留历史和完全移出历史两种情况下都只显示一份，报告对象逐字段相等，assistant 调用及参数未改。该测试不把原始无响应的两轮当作成功模型调用。HANDOFF 的完整性按 message_id 计数，原始归档中未发现同请求重复完整信封。人工构造的重复信封另由单测覆盖。

| 终态字段 | 原始归档 | 当前回放 |
|---|---|---|
| status | SUPPORTED | SUPPORTED |
| coverage | FULL_MECHANISM | FULL_MECHANISM |
| delivered | True | True |
| applicable | True | True |
| eligible_for_rca | False | True |
| adopted_in_revise | False | False |
| adopted_in_response | False | False |

原始归档与当前 Host 的静态回放时效、配置锚点准入实现有差异（68b17cb）。请求 32 的 respond 在两边都因 CONFIGURATION_ANCHOR_WRONG_SOURCE 被拒。请求 33–38 原录制为 CONFIGURATION_ANCHOR_SCOPE_INCOMPLETE，当前回放为 CTBENCH_ANSWER_FIELDS，所选 fault_reason 缺少 destination。保留录制参数和实际拒绝，不推断真实模型收到新反馈后的行为。准入分歧会影响请求字节数，整包差额不能全部归因于 Workbench。

**T08 对照** 使用同一份归档信封、Receipt 和材料，在首次、第三次、末次拒绝与未来时间点恢复，delivered、applicable、eligible_for_rca 均为真。test_report_admission_replay 只在内存调整旧检查点 schema 和时效字段，核对原库哈希未变。重新打开本轮 SQLite 后，prior_verification_reports 与恢复结果逐字段一致。旧归档的终态资格差异不计入投影收益。

test_rca_hva_admission 另用两个独立 REPORT，在最终 GDA 请求中分别保留真实历史、移出历史并恢复两份正文、移出历史且只保留资格索引。三组均由生产 require_independent_reports 校验相同的引用组合。仅修订理由时可继续引用，两份正文恢复时各出现一次，仅留索引时正文为零。缺少引用、错误目标、重复引用及实质机制修订均有拒绝对照。该测试通过注入空历史选择隔离投影位置，真实容量触发由 T13 独立验证。可用于 RCA 与最终采用分别记录，本次 Q37 未成功提交 RCA。

## 验收矩阵

| 项目 | 离线依据 | 结果 |
|---|---|---|
| T01 | 三角色实际 SDK 请求逐项计数，未出现全量命令清单 | 通过 |
| T02 | test_ca_a_structural_discovery 逐设备 LIST_COMMANDS，含跨 focus、授权外拒绝和后续 observe | 通过 |
| T03 | 旧三视图计数和同 ref 重复材料计数均为零 | 通过 |
| T04 | 同请求原文重叠字节数为零 | 通过 |
| T05 | 路由表连续驻留和独立 6,428 字节恢复测试 | 通过 |
| T06 | test_scp_default_retain 和 Q37 创建认识、提交报告前后的区间 | 通过 |
| T07 | Q37 固定 REPORT 和历史移出测试，含 HANDOFF 单测 | 通过 |
| T08 | 同版准入、历史移出、正文恢复、仅留索引及跨时点恢复 | 通过 |
| T09 | test_sdk_workbench 校验出接口、前缀、下一跳、路由上下文、认识状态和版本引用 | 通过 |
| T10 | 统计 receipt_id、blob_digest、slice_digest、digest、next_delivery、pending_delivery 的出现次数。仍保留可引用的 source_ref、span 和精确版本引用 | 通过（所列字段） |
| T11 | 请求绑定篡改拒绝、历史重放及错误结果，历史录制的角色错位另列 | 通过 |
| T12 | 38 个响应、跨角色探索、独立验证、交接、纠错和结案回归 | 通过 |
| T13 | test_scp_full_sdk_capacity_can_exclude_raw_that_fits_raw_budget 和 test_evidence_access 的恢复、淘汰原因及权限复核 | 通过 |

## 代码去向

- **RETAIN** EvidenceAccess、Receipt、归档校验、首交预算、原生工具对、SQLite 和准入链继续在 Host 侧工作。授权、任务关注范围与实际驻留分别计算。
- **DELETE** 删除 planner 的全量 CLI 示例和命令矩阵、定向 Scoping 的 CLI 组合投影、native_tools 的独立 evidence_catalog 生成、annotate_wire 的重复可见性和历史确认区间计算。撤销默认 32 KiB 独立驻留上限。显式注入的小容量只用于受限运行与压力测试。
- **REPLACE** verification_host 按设备判断可读操作，verification_runner.verifier_pack 按关注对象、目标、引用和已交付材料选取环境知识。turn_admission 与 verifier 直接读取内部观测的原始 Evidence 身份。三角色提示词、离线脚本、SDK 审计和断言切换至 materials。
- **COLLAPSE** Workbench 将观测元信息、多流范围和可恢复引用合为一个条目。REPORT 与 HANDOFF 按版本和消息身份保留一份正文。路由展平报送目标，同时保留方向、对象、路由上下文、来源及认识状态。
- **EXTRACT** agents/workbench.py 是无状态投影函数。ModelDelivery 对每个待发送候选绑定独立校验材料，最终 HTTP 消息必须精确匹配。历史授权使用相同原始校验材料，实际发送与字节统计使用公开投影。
- **DEFER** 本次通过离线回放检验固定响应下的 Host 行为。未发起付费模型或设备调用，费用为零。真实实验结果见文首。
- **INVESTIGATE** 请区分归档录制时的资格、当前准入和模型实际采用。Q37 结案字段拒绝仍可复现，未改写录制答案或放宽准入。

## 回归与复核范围

[逐文件变更索引](Workbench_changes.md) 列出文件和增删行数。回放生产链为 run_p3_stabilization_replay.replay → run_ctbench._diagnose → ScopingRunner / GeneralDiagnosisAgent / VerificationRunner → ModelDelivery.render → SDK MockTransport → SQLite 恢复。T12 做了以下修正。

- Scoping 的 child_pack 在有条目上限时优先放入主动提交和查阅的关系，防止批量解析的关系挤出刚写入的网关。撤权、过期和端点拒绝仍按接收者过滤。宽拓扑 Q37 不走此分支。
- GeneralDiagnosisAgent.run 对非原生弃权时全部归责 Host 且不可重试的错误记录一次并终止。原生调查、可恢复拒绝和代理纠错机会不变。
- 旧 CA-A 录制只在对应测试中固定当时连续两次无进展的切点。当前合同另测三次无进展。历史 K5 用当前 typed HANDOFF 和来源断言，保留历史原文哈希、网络读取次数与网关授权检查。
- 旧 12 月 9 日归档的测试用 typed_archive_handoff 将无来源旧交接的限制和未知项作为 PARTIAL 限制，不把自由文本认作已观测证据。未迁移和迁移后的 Q1 分别在第 10、24 个请求拒绝角色错位。12 月 12 日主 Q37 没有使用该夹具。
- Q1 原 GDA 读取使 HANDOFF 中设备节点的精确来源版本改变。保留该路径，断言拒绝码 VERIFICATION_REPORT_DISCLOSURE_UNPROVEN、HVA 零派发、无交付以及合法弃权。正对照使用相同 Scoping 前缀，在 GDA 入口起对已有配置做一次初次检索和三次无进展检索，不增加设备来源。进入重规划后继续执行假设、委派、独立 Claim 与关系、PROVISIONAL 报告、修订和部分诊断。该受控分支不计为原录制逐条重放。

### 离线测试

使用上文 PYTHONPATH，命令前缀为 `.venv/bin/pytest -q --tb=short`。下表的集成测试文件省略 `tests/integration/test_` 和 `.py`。分组有重合，未将分组相加作为全仓结果。

| 测试参数或文件 | 结果 |
|---|---|
| tests/unit tests/diagnosis | 1,121 通过 |
| rca_hva_admission、report_admission_replay、realignment_p4a_pending_report、c3_report_authority | 43 通过 |
| ca_a_return_only_projection、interaction_c0_native_wire、p4_e4_knowledge_handoff、k5_a_r_handoff、k5_b_prompt_wire、k5_b_s2_property_alignment、k5_b_vrrp_locator | 46 通过 |
| p1_evidence_delivery_integrity、p2_material_visibility、r1_hybrid_topology_construction、realignment_p2_native_history、r1_multihop_integration、structural_assertions_k4 | 52 通过，后加的角色切点另测 |
| scoping_capability_p2、skill_driven_vertical_slice、task_relative_scoping_projection、workbench_consolidation、ca_a_skill_delivery_progress、scp_default_retain | 17 通过，2 跳过，缺少可选的 .anthill/topology-p2/live-two-01 私有归档 |
| r1_multihop_integration -k latest_successful | 2 通过，3 未选 |
| r2_graceful_settlement 和 r2_closure_archive::test_frozen_gda_comparison_does_not_measure_changed_entrance | 5 通过 |
| r2_closure_archive::test_latest_real_prefix_replays_through_host_and_continues | Q37 partial、abstain 和 Q1 正反对照分开运行，共 4 通过 |
| p3_s6_cognitive_integrity、r1_cross_scope_authorization、r1_topology_extraction，-k "latest_historical or q37_archiv" | 3 通过，28 未选 |
| tests/unit/test_sdk_workbench.py、tests/unit/test_evidence_access.py 和原生 OpenAI 适配 | 属于上述单元组，覆盖材料连续、容量与授权负对照 |

使用已有回放目录重新执行审计并用 cmp 核对逐轮 JSON，结果完全一致。git diff --check 和 .venv/bin/ruff check --select F821 src scripts tests 均通过。

原全仓探测曾中断，本轮以失败项和相关链路分组复核，未重新完整跑全仓。运行中工作区另有 Scoping 提示词与执行逻辑调整。主回放启动时仍加载独立初始提示词，字节统计取该次实际出站请求。统一提示词（1a2518e）之后重新运行了单元、诊断和 Scoping 交互组。未将提示词变化或跨版本的准入差异归为 Workbench 节省量。
