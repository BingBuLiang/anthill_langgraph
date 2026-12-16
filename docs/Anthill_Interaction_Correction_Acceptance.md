# Anthill 第一阶段离线验收

## Batch 0 核查

基线 7d9efae0。Q1 sdk/0082-request.json 的工具消息确实把图反证报在 reports，未给边。以下路径均相对 src/anthill。

- host/executor.py 与 agents/definitions/*.toml 注册领域工具，host/loop.py、dispatch.py 提供通信终态 finish_diagnosis。case/tools.py → host/results.py 保存候选并在结束时重验，两个入口共享 bind。
- reasoning/provenance.py 的 contested 只返回布尔值。host/report_authority.py 按消息和目标精确绑定，正式反驳与图反驳共用错误码。contracts/references.py 已有 ReferenceIssue，但经过 case/tools.py 时丢失详情。
- reasoning/proposals.py、cognition.py 允许独立 Claim，来源生成 GROUNDS。graph.py 按创建顺序给不可变边编号并保留 producer，无纠错工具。reasoning/tools.py 根据提交差异返回 UNCHANGED。
- context/projection.py 从角色交付记录和图索引组装材料，host/history.py 维护交付事实。context/feedback.py 已统计重复，ALREADY_VISIBLE 有独立路径。仅调整模型表示。

## 修改与复用

|批次|原问题|实际整改|生产位置|
|---|---|---|---|
|1|冲突被归到 reports|复用原反证筛选，返回命中边。按交付记录隐藏不可见标识。正式反驳单列报告和 verdict|reasoning/provenance.py、host/results.py、host/report_authority.py、case/tools.py|
|2|无边级纠错|新增唯一工具 retract_relation，按创建实例鉴权。历史保留，当前图和来源绑定过滤已撤销边|reasoning/graph.py、tools.py、proposals.py，context/cognition.py，host/executor.py、history.py，agents/definitions/{diagnosis,verifier}.toml|
|3|版本后果不明|复用 current_reports 和 delivered_messages，返回 previous、current、applicable_reports，区分同版本修订|reasoning/tools.py|
|4|重复登记仍像新增|以实际写入判定证据复用，明确认知无变化和已可见窗口。空选段仍保留释放语义|evidence/tools.py、reasoning/tools.py|
|5|索引被误当作正文|使用 material_delivered 和当前请求的 projected_results、raw_spans、covered_spans，在模型索引显示 consumption 和 referenceable|context/projection.py、reasoning/tools.py|
|6|拒绝丢失具体输入|保留引用、可披露的当前版本、字段和实际长度|host/dispatch.py、validation.py、results.py，case/tools.py|
|7|关系方向和复核说明不清|精简工具说明和 GDA 一处规则，保留原 REQUEST 参数语义|reasoning/proposals.py、evidence/tools.py、communication/messages.py、agents/definitions/diagnosis.md|
|8–9|保护保存、结案及恢复|补充 SDK、权限、独立验证、旧数据兼容和磁盘恢复验收。压缩说明以通过原 60,000 字节窗口测试|见下方测试入口|

没有删除准入约束。独立 Claim 原本合法，只修订说明。没有新增表或改动 Evidence 实体。既有 SQLite 日志追加 relation_retracted，保存原边内部 ID、actor、reason、turn，原创建记录保持不变。重放生成撤销集合，边的 rel:N 序号不重排。相同的已撤销边不会因重复写入复活。

REPORT 内部 claim_basis 增加 relations，冻结 Claim 实际依赖的非反驳入边。撤销这些边会阻止继续采用该报告。撤销从 Claim 指向 Hypothesis 的边不改变 Claim 自身依据。旧格式缺失边列表时，仅在发生撤销后按报告关闭时的日志前缀还原。原消息不改写。索引状态随当前展示生成，历史退出后仍须满足原有来源和交付规则。

相对 7d9efae0，生产目录含角色定义 +239 / −66 行，测试 +169 / −6 行。可用 `git diff --numstat 7d9efae0 HEAD -- src tests` 核对。

## 角色工具

|工具|角色与参数|回执与边界|
|---|---|---|
|record_claims|GDA、HVA，claims、relations|返回 Claim 版本和边变化。sources 可独立使用，supports/refutes 可选，HVA 的假设目标受委托范围限制|
|retract_relation|GDA、HVA，relation_ref、reason|仅本人已交付的边，RETRACTED 或 UNCHANGED，active=false。禁止替他人撤销|
|record_hypotheses|GDA，hypotheses|RECORDED 或 UNCHANGED，返回精确版本|
|revise_hypothesis|GDA，ref，按需传 mechanism、fault_targets、rationale、sources|本人当前版本，返回前后版本及当前适用的已交付报告。适用不代表支持|
|record_evidence / inspect_evidence|三个角色，分别用 observation_id、line_ranges 或 ref|返回 E ID 或获准正文。登记、索引本身均不给引用权|
|request / report|复核场景由 GDA 传 receiver、hypothesis、instruction，可选 references、targets。HVA 传 request_id、coverage、verdict、reason、references|同版本在上次关闭后可再请求。边 ID 放入 instruction，REQUEST.references 只收 Evidence。REPORT 引用 Claim，保留独立裁决|
|save_diagnosis|GDA，按 kind 提供 hypothesis、reports、locations、explains、sources、summary 等|保存候选 ID 和覆盖信息或返回阻塞，允许多次保存|
|finish_diagnosis|GDA，results、可选 note|后续轮次选取本人已保存结果，重验与联合覆盖通过后才结束|

## 实际交互摘录

取自本轮 MockTransport 收到的 SDK 消息和相应 SQLite 日志。以下省略 UUID 中段，报告 ID 与 Result ID 分属不同对象。

- Q1 旧回执只有 reports 和通用错误。新抽象用例中 save_diagnosis 返回 RCA_CONTESTED_MECHANISM，field=hypothesis，rel:2，claim:0357…@1 REFUTES hyp:bf9d…@1，owner=diagnosis.verifier。另一个正式反驳用例返回 field=reports，report=m:qwlzV1gKLPDZ，verdict=REFUTED。
- 过去只能编辑节点。本次 GDA 收到 RELATION_OWNER_REQUIRED，所有者状态 SUSPENDED。复核后 HVA 收到 RETRACTED，再次调用为 UNCHANGED，均为 active=false。伪造的 m:missing 仍在 reports[0] 被拒。两份适用报告共同提交后保存 R1，下一轮 finish_diagnosis 获 ACCEPTED。
- 旧修订只列版本。本次 hyp:ce04…@1 → @2 返回 applicable_reports=[]。旧报告 m:cHcqiJUbTrz4 被拒，report_targets 指向 @1，target 为 @2，历史消息仍在。
- 旧来源错误只有路径和通用建议。新回执在 claims[0].sources[0] 给出 E1、SOURCE_UNAVAILABLE、referenceable=false。HVA 获取正文后由 INDEX_ONLY 变为 RESIDENT，可与 E2 一起创建 Claim。退出测试显示 PREVIOUSLY_DELIVERED 且可引用。
- 重复登记同一假设返回原 @1、UNCHANGED、relations_added=0 和 “Already recorded. No new knowledge was created.”。重复修订明确 “No new version was created.”。重复选段返回原 E1 和 UNCHANGED。超长来源返回 “Supply at most 8 items. Received 18.”

## 离线验收

- T01、T10–T13、T19 见 test_context_baseline.py、test_context_v02.py、test_evidence_batch1.py、test_evidence_lifecycle.py。覆盖分角色、窗口拼接、退出恢复、通信和历史用量。
- T02–T07、T09、T14–T18、T20 见 test_interaction_correction.py 的 test_owner_reassessment_same_version，配合 test_independent_evaluation.py、test_diagnosis_closure.py。抽象关闭状态用例通过本地 HTTP Mock 检查 SDK 工具消息，重新打开 SQLite 并执行 recover_cognition。
- T03、T08、T15、T18 另见 test_runtime_evaluation.py 的 refuted、conflict、stale、full 等分支。菜单和正式通信见 test_agent_tool_interface_consolidation.py、test_communication_v2.py。

使用仓库 .venv，专项命令中 tmp 为 mktemp 创建的独立临时目录。

```sh
python -m pytest -q tests/integration/test_{interaction_correction,runtime_evaluation,context_baseline,context_v02,evidence_batch1,evidence_lifecycle,communication_v2,diagnosis_closure,agent_tool_interface_consolidation}.py tests/unit/test_{independent_evaluation,evidence_pool}.py --basetemp="$tmp/run"
.venv/bin/python -m pytest -q -ra --tb=short
```

|范围|Passed|Failed|Skipped|Errors|
|---|---:|---:|---:|---:|
|专项|135|0|0|0|
|全量最终复跑|1292|18|31|0|
|基线相关文件对照，非全量|39|19|7|0|

在 git archive 导出的 7d9efae0 源码副本中，使用同一虚拟环境和本地归档执行以下对照。

```sh
"$py" -m pytest -q --tb=short tests/diagnosis/test_agent_roles.py tests/integration/test_{ctbench_runner,function_calling_convergence,k5_b_prompt_wire,q1_context_retention,request_idempotency,scoping_topology_discovery_feedback,trace_replay,communication_v2}.py tests/unit/test_evidence_pool.py
```

最终 18 个失败 ID 全部在基线失败集合中。具体为角色及 Scoping 文案断言 7 项，ctbench_runner 和 request_idempotency 的任务文本预期 2 项，function_calling_convergence 的旧 Q1 SQLite 或 span 引用契约 6 项，trace_replay 的 SQLite 25 与当前 30 不兼容 3 项。基线多失败的 REQUEST 工具描述测试已通过。跳过项包括本地归档、可选数据及 Playwright 缺失。未修改这些无关失败的断言或基准答案。

## 冻结边界与剩余问题

Context v0.2 核心、SCP 驻留与退出恢复、计费范围和账本、历史持久化与折叠、Checkpoint、调度与角色生命周期、通信原语、拓扑权限均未改变。工具说明和回执会改变实际输入长度。保存与结案仍分两步，独立报告、精确版本和有效反证仍须重验。未请求付费模型或真实设备。

重复历史的行为影响尚未实验验证。修订不做语义等价判定，不跨版本继承旧反证或验证。真实反证及因果解释质量由 Agent 判断。创建者 DONE 时没有跨角色代撤或强制唤醒，责任归属留待后续设计。
