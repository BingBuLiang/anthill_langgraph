# CA-A Fix-C · Skill 交付与进展核算

**裁决：DEFERRED WITH EVIDENCE**

在 CA-A Run 01 和 Run 03 的归档前缀中，第五轮成功加载 `diagnostic.l3_reachability`，第四、五轮均为 INCREMENT。第六轮的实际 SDK 正文包含该 Skill，工具集只允许 `handoff`。Fix-B 后重放仍能复现这个时序。

`child_load → DiagnosisSession.load_skill → SkillSessionState.load` 保存已加载的切片。之后 `investigate_structure.prepare` 按真实请求容量裁剪正文，`confirm` 从 SDK 实际确认的切片记录 `scoping_knowledge_delivered`。目前新确认的正文会在开放调查轮产生 `DELIVERED_SKILL` 和 RESET，重复加载和仅搜索目录没有这个交付信用。

## 受控分支

| 条件 | SDK 与进展账本的结果 |
| --- | --- |
| C1、C7：首次加载后补充结构 | 剩余调用允许继续调查时，正文进入开放调查轮。Mock 用已有原文提交接口结构，记录 DELIVERED_SKILL 和 COMMITTED_TOPOLOGY。 |
| C2：三次重复加载同一正文 | 第一次 LOADED，后续均 REUSED。仅确认交付一次，随后连续 INCREMENT 并进入只交接。 |
| C3、C4：目录搜索与正文裁剪 | 搜索得到索引；加载成功后模拟 SDK 容量压力。最终发送的正文切片为空，无交付事件或 DELIVERED_SKILL。 |
| C5：连续加载不同正文 | 三份正文各自实际确认，三个连续 RESET 的唯一依据均为 DELIVERED_SKILL。当前有限 Skill 和模型预算约束此次延迟，单靠停滞计数无法区分新领域材料与新增网络认识。 |
| C6：仅剩交接调用 | 第三次模型请求收到已加载的正文并进入 MODEL_BUDGET，只允许 `handoff`。 |
| C8：消费后继续相同空查询 | 两个无增量轮次连续 INCREMENT，实际进入 NO_PROGRESS。 |

## 暂缓依据

在加载时给 FREEZE 无法保证正文会进入下一份请求。以新正文为条件也无法约束连续加载不同正文，实际回放已出现连续的纯 Skill RESET。现有状态不足以同时证明下一轮可消费、仍保有交接调用，并防止靠持续加载延长调查。现阶段保留计数、阈值、预算和交付确认合同。受控转向只证明操作可行，下一轮真实认知验收再判断是否需要调整时序。

## 验收与变更

新增 Skill 时序用例，并扩展既有终止轮回放以核对实际正文和确认事件。生产代码改动为 0 行。

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python \
  .anthill/ctbench/ca-a/free-preflight/guard-sdk-transport.py \
  .anthill/ctbench/ca-a-fix/free/fix-c-http.json -q --tb=short \
  tests/integration/test_ca_a_skill_delivery_progress.py \
  tests/integration/test_ca_a_return_only_projection.py \
  tests/unit/test_skill_registry_and_session.py \
  --basetemp=.anthill/ctbench/ca-a-fix/free/fix-c
```

24 项通过。HTTPX 与 HTTPX2 外部尝试各 0 次，真实 Provider 请求 0 次，费用 USD 0。
