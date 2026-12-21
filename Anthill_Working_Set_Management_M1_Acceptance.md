# Working Set Management · P0～P3 离线验收

依据[详细设计](docs/Anthill_Working_Set_Management_Detailed_Design.md)和[实施计划](docs/Anthill_Working_Set_Management_Implementation_Plan.md)。基线为 `3886f4efbae16bf0058ae59daef29e019b1e8264` 加运行时工作区。开始时已有两份 C0 调度文档、diagnosis.md 和 verifier.md 修改及 12 份未跟踪的角色草稿，全部保留。

## 实例边界

所有角色共用一套 WS-D 和 WS-C。重建、动作和活动、历史尝试、授权与选择按 `(case_id, agent_instance_id)` 绑定。不同实例即使属于同一角色、读取同一来源，也不共用轮次、驻留、保护起点和消费回执。混入另一实例的输入、活动或授权会拒绝计算。跨实例仅依据接收方可合法取得的正式消息及材料引用建立需求，再与接收方授权求交。

同一实例从 Q1 转入 Q2 时，按当前开放任务重评直接依据。Q1 已关闭的活动理由不延续，实例轮次和既有驻留不重置。新任务本身不产生 AGENT 整理。撤权、明确阶段切换、已确认停滞和背景边界仍按各自规则处理。

## P0 事实对照

[特征测试](tests/integration/test_working_set_reconstruction.py)区分离线 SDK 实测和受控 SQLite 日志。后者用现有存储和回复接口写入指定尝试序列，验证推导规则。它不能证明所有后端都会生成这些字段。

| 场景 | 可读事实 | 结论与限制 |
|---|---|---|
| 容量拒绝后重试 | 离线 SDK 首次展示 E1 的 2000 字节，重试为空。按 Case、actor、turn、attempt 和 wire_sha256 配对请求与响应 | 成功输入为空，计一轮。受控 A+B → A 仅保留 A。单看 invoked 无法区分这两次输入 |
| 失败交付 B，成功只含 A | 两份请求清单、raw_spans、model_failure、持久化回复 | B 单列为待消费，成功基线只含 A。缺乏对应尝试时，累计回执不能证明当前可见性 |
| A 连续展示或退出后恢复 | 有效输入序列 A、A 和 A、空、A | 起点分别为 T1 和 T3。别名与重复回执不单独赋予宽限 |
| T1 有 A，T2 空且失败 | T1 有配对回复，T2 有失败记录 | 下次仍为 T2，基线保留 A。不能用最新 Checkpoint 覆盖 |
| GDA 等待期间 HVA 完成十轮 | 离线 SDK 两个实例的独立请求和响应、工具动作与确认反馈 | GDA 的十次快照相同，仍为 T3。HVA 首次读取在 T2 展示，未倒写 T1 |
| 正式委托和报告 | 原 REQUEST、开放关系、正式关闭、精确图版本与 claim_basis | 受托方首次加载，交付后按任务保留。获准披露的 REFUTED 同轮即可安排核对。消息确认不证明冲突解除 |

`response` 与 `tx.turn` 的持久化回复配对，工具完成标志不参与计轮。按本次清单及同轮 raw_spans 核对当前正文，按 Observation 不可变采集、stream 和归档摘要绑定坐标。origins 可说明动作归属，不能替代成功尝试的展示清单。acknowledged_feedback 和已确认输入事件只证明各自纳入的身份。没有完整配对、无法绑定历史正文或缺少必要范围回执时抛出 Indeterminate。旧清单缺少保护依据的连续驻留段列为未知，背景整理跳过这些段。

## M1 选择验收

| 范围 | 结果 |
|---|---|
| WS-01～03 | 实例隔离、逻辑轮去重、失败重试、晚到事件、同文不同来源、空洞、UTF-8 与引用分段通过 |
| WS-04～08 | Keep 与 Load 分离、撤权、部分交付、有效关注、搜索附件、活动生命周期通过 |
| WS-09～11 | 默认驻留、未知保护、SPAN 与 SOURCE、停滞和切换、K 为 1、2、3、5 的纯背景退出界限通过 |
| WS-12～13 | 旧版目标、共享 Evidence、四种 verdict、独立 REFUTES、精确解除与来源缺口通过 |

[十轮模拟](tests/unit/test_working_set.py)使用多字节原文和 CRLF，按各行编码后的累计字节比较完整来源集合。首轮为合法 HANDOFF，每轮假设选中范围全部成功交付。T1～T10 行数依次为 **1000、2600、3800、3800、3800、3800、123、21、82、210**。T9 加明确阶段切换后为 61 行。T10 复用 B.Z，新增 A.V、B.P、B.X 合计 128 行。以上为容量适配前的模拟，未启用模型输入裁剪。

## 复现

从仓库根目录执行。首次直接运行 pytest 因无法导入 tests.archive_fixture 在收集期退出，加上 PYTHONPATH 后既有六组回归 89 项通过。合并复跑 124 项通过，其中新增 35 项。新增 Python 文件的 Ruff 与 Pyright 检查通过。pytest-asyncio 提示未显式配置默认 fixture loop scope。

```bash
PYTHONPATH=. uv run pytest -q tests/integration/test_{scp_default_retain,recall_context,context_baseline,context_v02,q1_context_retention,host_no_progress}.py \
  tests/integration/test_working_set*.py tests/unit/test_working_set*.py
uv run ruff check src/anthill/context/{material_ranges,working_set*}.py tests/{integration,unit}/test_working_set*.py
uv run pyright src/anthill/context/{material_ranges,working_set*}.py tests/{integration,unit}/test_working_set*.py
```

## 接入前待确认

- **最小反例**　同一份连续驻留 A 的清单，上一轮可能存在仍有效的显式核对，也可能已经结束。若本轮刚解除，背景边界必须保留 A。若上轮已无保护，则可整理。旧清单相同。另一个反例是只剩首次候选 A+B，成功输入可能为 A 或 A+B。
- **事实缺口和局部限制**　旧记录不能普遍证明每次选择时的授权、活动、精确关注、全部一次性事件边界和历史保护。当前权限和当前图不能替代历史依据。未证明有效关注时不补造，已成立冲突缺乏正式解除关联时继续保护。无明确来源的 Ledger 变化、未经确认的停滞或切换不触发整理。
- **最小补充及兼容性**　P4～P6 接入前先核对 Context 能否从同一事务重建授权、可靠恢复范围、获准披露的消息及历史理由。若仍无法等价重建，需另批将缺失的选择依据和事件身份绑定至最终尝试，并由 Host 确认链保留对应关系。旧记录维持未知或阻塞，不追认交付，不改消息协议。
- **审批范围**　生产 K 的取值与归属待确定。当前选择显式接收一个正整数，未增加配置或默认值。上述不足仅阻断依赖它们的真实接入。本轮未改 Host、存储、投影、SCP 或角色配置，未进行 P4～P7 及付费实验。
