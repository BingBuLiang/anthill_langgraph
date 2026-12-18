# P2 按假设分配验证实例

基于 P1 提交 `2c2388ab`，本地阶段标签为 `multi-agent-runtime-p2-accepted`。使用原始角色配置、通信原语、Case 预算和串行 FIFO 调度。生产 Root 仍只启动一个诊断任务。

## 实施

- `communication/tools.py` 先按发件实例解析可见的当前假设版本。由任务和去版本的假设 ID 选择受托实例。首次创建、授权、消息、请求和入箱在同一 dispatch 保存点提交。重复的开放意图复用请求 ID，正文不同的合法请求保留独立 ID。失效实例保留绑定并明确拒绝。
- `infrastructure/storage/sqlite_schema.py` 和 `sqlite_store.py` 使用 v32。验证实例必须具备绑定，沿用 P1 条件唯一索引。open_requests 中的整数主键记录接受顺序。旧 v31 库可能含未绑定验证者，按 D07 保留归档并拒绝直接续跑。
- `context/projection.py`、`host/history.py`、`host/report_authority.py` 只允许最早未闭合的验证请求进入当前委托、读关联及 REPORT 准入。收件箱在授权查询前过滤排队和撤销的 REQUEST；INFORM 和取消回执仍可交付。闭合后下一请求自然成为队首，失败时按完整请求关系逐条闭合。
- `reasoning/investigation.py` 在旧版本委托与当前版本不同时拒绝有歧义的裸 ID。原精确版本仍可读取并闭合。HVA 的 INFORM 优先指向正在处理的委托方，角色寻址无唯一目标时拒绝。未增加工具参数。
- `host/instances.py` 的实例创建事件记录稳定假设绑定。具体版本与验证结论经 REQUEST、REPORT 和闭合记录回查。

## 离线证据

`tests/integration/test_hva_runtime.py` 使用真实 SQLite、Host、Context、调用协议和模拟 HTTP 传输。一次实际落库轨迹中，A1 交接给 A2，Q1 至 Q3 依次发至 A3、A4、A5。Q1 的目标为 `hyp:fe0c5e850b8b5ff28bd495d36f0ee94e@1`。Q4 的同一目标修订为 @2 后仍交给 A3。五个实例分别执行 2、6、4、1、1 轮。Root 保存并正式结案，全部 DONE，开放请求为空。

重启场景中 Q1 和 Q2 属于同一假设，Q2 重发复用，Q3 属于另一假设。重开数据库后交付次序为 Q1、Q3、Q2。另验证首次入箱中断的完整回滚、队首和队尾取消、单实例失败闭合两项请求且兄弟实例继续，以及两个验证者共用 Claim 后联合提交两个 Result。后者独立覆盖原有 multi Prompt 断言之后的执行路径。未改原 Prompt 断言。

## 验收结果

专项 270 通过、0 失败、4 跳过。跳过的历史回放依赖 ANTHILL_TRACE_ROOT。全仓运行 1321 通过、22 失败、31 跳过，失败 ID 与基线一致，核对错误摘要仅有预期 Schema 版本变化。全仓启动后补充的联合结案及回滚恢复两例已包含在最终专项中，新增 HVA 文件单跑 7 通过。P1 报告列明的历史材料、Playwright 和基线失败仍保留。P2 通过，继续 P3。

专项以 pytest 执行以下文件。

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs tests/integration/test_{agent_instances,hva_runtime,communication_runtime,communication_v2,agent_tool_interface_consolidation,interaction_history_completion,request_idempotency,runtime_case_entry,runtime_evaluation,interaction_correction,evidence_lifecycle,context_v02}.py tests/unit/test_{sqlite_domain_store,independent_evaluation}.py tests/reasoning/test_graph.py
```
