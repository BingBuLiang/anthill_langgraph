# Anthill Scoping–GDA 协作与 Function Calling 评估

## 结论与范围

截至 **2026-12-01 22:48 CST**，基线和两次真实复测均未完成可信的自主诊断闭环。基线 Scoping 得到部分结果，但 GDA 最终因配置锚点来源不足而弃权；第一次复测因 `submit exactly one action` 弃权；调试复测提出四个竞争假设，最终因 `tool unavailable` 弃权，未启动 HVA。它们都不能作为端到端通过的证据。

本报告依据运行日志、图谱和受控回归整理。工作区存在并发代码和测试变更，真实运行结论只适用于各次实际运行时的状态。日志含大量原始上下文，本报告仅引用路径和必要事实，不复制凭据。

| 实验 | 结果与资源 | 主要产物 |
| --- | --- | --- |
| 基线 `20261201-213240` | Scoping 为 `PARTIAL / RETURN_RESULT`；GDA 因 `CONFIGURATION_ANCHOR_SOURCE_REQUIRED` 弃权，因果链未确立 | [基线日志](.anthill/f1-live-test/20261201-213240/20261201-213240-f1-clab.log)、[因果图](.anthill/f1-live-test/20261201-213240/fault_causal_graph.json)、[状态库](.anthill/f1-live-test/20261201-213240/state.sqlite3) |
| 真实复测 `retest-20261201-223547` | 5 次模型调用、108,698 tokens；`INVALID_MODEL_OUTPUT: submit exactly one action` | [复测日志](.anthill/f1-live-test/retest-20261201-223547/run.log)、[推理图](.anthill/f1-live-test/retest-20261201-223547/diagnostic_reasoning_graph.json) |
| 调试复测 `debug-retest-20261201-224306` | 15 次模型调用、374,583 tokens；H1–H4 未验证，最终 `INVALID_MODEL_OUTPUT: tool unavailable` | [调试日志](.anthill/f1-live-test/debug-retest-20261201-224306/run.log)、[因果图](.anthill/f1-live-test/debug-retest-20261201-224306/fault_causal_graph.json)、[状态库](.anthill/f1-live-test/debug-retest-20261201-224306/state.sqlite3) |

调用数和 token 是各日志中有总量的模型调用统计，不是物理读取次数；两次复测彼此独立。调试日志有 `finish_reason: tool_calls` 等事件，但未保存可供还原的原始 `tool_calls`，不能据此确定最终不可用工具的名称、参数或产生原因。

## 1. Scoping 到 GDA 的交接

基线的 Scoping 返回 4 次模型调用、4 次物理读取、4 次证据访问，交付观测和证据引用，结果为部分完成，`path_result` 为空。日志明确提示发现对象属于 Scoping 快照线索，引用是索引，不证明原文已送达 GDA。已报告拓扑、观测关系、候选和未知应保持各自的来源与状态，不能把推断路径当作已观测路径。

交接应保留摘要、对象、关系、候选、证据索引、未决事项和建议，并标明截断与来源。基线结果和日志可证明交接内容及后续 GDA 运行，不能单凭索引证明下游读到了每份证据原文或已完成路径确认。

## 2. 送达回执与引用边界

Scoping 对原文的访问和 GDA 对原文的实际接收是不同主体的事件；引用准入需要当前、同 Case、经授权并已向相应消费者交付的依据。基线日志可见 Scoping 知识送达事件，不应将其自动解释为 GDA 的原文回执。GDA 的配置结案被拒绝，恰好说明锚点设备及其证据来源需要匹配。

**本轮受控回归，非真实模型验收：** ORIGIN Loc-RIB 短原文通过 GDA 自己的授权访问送达，回执与 Scoping 不同，实际送达后引用被接受；另覆盖授权拒绝、发送前版本变化、调用失败不登记送达及结构化证据不重复注入。大材料仍保留索引及按需访问。

## 3. 工具调用与约束

Scoping 已有原生调用的真实协议记录，网络读取仍受 Host 授权、设备能力和证据归档约束；路径查询可用不等于真实运行调用或成功恢复路径。[原生调用实施报告](Anthill_Scoping_Function_Calling_and_Structural_Discovery_Implementation_Report.md)记录了独立的协议实验和其局限。

当前工作区的 GDA 原生工具定义涵盖证据、网络、Skill、Scoping 委派、验证和终局等动作；动作可用性取决于当前阶段与权限。两次真实复测分别暴露动作数量约束与工具可用性失败，不能仅凭停止文字判断模型原始请求细节或认定单一根因。可参考[当前工具定义](src/anthill/diagnosis/general_diagnosis/native_tools.py)。

**工具受控测试，非真实验收：** [工具测试](tests/diagnosis/general_diagnosis/test_native_tools.py)覆盖动作暴露、单动作限制、语义更新、Schema 引用和 Host 准入。相关交接、证据安全和诊断重点回归已运行通过；终止轮说明修正后又运行工具及交接定向回归通过。

## 4. 旧路径与历史结果

GDA 支持原生调用的模型使用 tools/tool_calls，语义更新与动作拆为独立工具，转换后保留现有内部提案和 Host 审核；不支持原生调用的模型仍使用旧结构化输出路径，因此旧路径并未完全删除。历史 Scoping 结构化输出失败与本轮真实复测属于不同运行，不能拼接成连续成功链。

## 5. 真实 GDA 假设

调试复测的 [因果图](.anthill/f1-live-test/debug-retest-20261201-224306/fault_causal_graph.json)记录四个 `PROPOSED` 候选，均缺少已确立的因果链与结案锚点：

- H1：ORIGIN 向 ISP 的出口策略过滤目标前缀。
- H2：ISP 的入口或向 CE 的出口策略过滤目标前缀。
- H3：CE 入口策略过滤，或路由未被选择、安装。
- H4：端到端路由正确，但目标侧邻接或转发过滤导致失败。

这些是模型提出的互相竞争解释，不是已验证根因。基线因果图同样记录关键问题未解决，不能把两次运行的假设或证据跨 Case 拼成结案。

## 6. Skill

基线日志记录 Scoping 的 `LOAD_SKILL`，调试复测也有该动作。加载代表使用了知识入口，不代表网络事实得到验证，也不能证明 GDA 或 HVA 在本次复测中成功使用 Skill 完成验证。知识内容与实际网络证据应分别标识来源。

## 7. 证据与路径

基线 Scoping 有四条 Observation 和相应 Evidence 引用，包含 BGP 邻居和原始配置材料；具体来源见[基线日志](.anthill/f1-live-test/20261201-213240/20261201-213240-f1-clab.log)。已观测邻居状态、配置声明和实际路由传播分别是不同事实，不能以其中一项代替另两项。基线 `path_result` 为空，[因果图](.anthill/f1-live-test/20261201-213240/fault_causal_graph.json)明确标注因果路径未建立。

证据索引、已交付原文、证据窗口、假设和独立评价应分开审计；来源失效或无当前授权时不能继续作为结案依据。

## 8. Goal 与委派

基线 Scoping Goal 是为报告症状建立初始网络上下文，边界为 CE、ISP、ORIGIN，期望得到有来源的起点及剩余缺口；它不等于验证某个根因。开放验证 Goal 需与实际签发的设备、视图和选择器授权一致，自然语言意图不能替代结构化授权。历史真实 HVA 中两者不匹配造成读取被拒的独立案例见[遗留契约报告](Anthill_Finding_Legacy_and_Scoping_Handoff_Implementation_Report.md)，不能当作调试复测发生过委派。

## 9. HVA

调试复测未启动 HVA，H1–H4 没有 HVA 评价；没有同 Case 的自主委派、受理评价、GDA 消费评价并据此修订假设的完整链条。历史报告中的脚本化协作是**受控模型闭环**，与真实自主协作分开；历史真实案例的阻塞也不能转写为本次复测的事件。

## 10. 验收与未解决问题

| 项目 | 本报告可支持的状态 |
| --- | --- |
| 基线 Scoping 部分交接 | 已运行，`PARTIAL`；完整路径未确认 |
| 交接和工具受控回归 | 已通过定向测试；不代表真实模型自主协作通过 |
| GDA 原生工具真实复测 | 已运行但失败；原始工具调用缺失限制归因 |
| HVA 自主验证及 GDA 消费 | 调试复测未启动，未验收 |
| 配置锚点、因果链、RCA 和 Repair | 基线锚点被拒且因果链未建立；不能宣称基线或两次复测完成 RCA/Repair 闭环 |

优先待解决：记录经脱敏的原始工具调用及响应与工具暴露快照，区分动作数量、工具不可用及参数错误；核对交接中内容与每个接收者的实际送达回执；保持 Goal 与 Assignment 的选择器一致；以同一 Case 内可引用证据验证竞争假设、HVA 评价和 GDA 后续消费。然后在固定代码版本和运行配置下重新开展真实端到端验收，分别记录用量、未决项与失败原因。现有并发修改使当前文件内容可能继续变化，历史统计与验收结果均有时间边界。
