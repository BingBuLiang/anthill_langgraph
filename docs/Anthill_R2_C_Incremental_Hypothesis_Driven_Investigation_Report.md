# R2-C · Incremental Hypothesis-driven Investigation

## 根因与生产合同

两份 Q37 的实际 GDA SDK 工具均提供 hypothesize。档案中无调用、无 H 或 Goal 被拒的事实。原 Prompt 已建议尽早创建 H，但把依据写成独立命令式要求，且没有明确用暂定解释选择判别观测。源码审查确认 Candidate 只要求机制、理由及合法候选目标。Stage Cognition 允许依据为空、评价未设置；Host 只做归因范围和真实引用校验。

- **DELETE** · Prompt 的隐含「先获得正式依据再提交」及重复的未评价说明。
- **RETAIN** · hypothesize、verify、revise、relate，GDA 可直接引用 Evidence，HVA Claim、独立评价、真实 REPORT、授权及完整 RCA gate。底层 Schema 和认知状态无改动。
- **REPLACE** · GDA Prompt 指引及 Agent 定义版本 42。候选可以在因果条件尚未证实时提交，用预期选择支持、反证或区分机制的材料。普通结构或问题留在现有表达。持续检索没有判别力时，重新考虑候选或换可回答问题的观测。

SDK 从 AgentRoleRegistry 加载实际 Prompt，GDA 自主选措施并用现有原生工具提交。Host 不添加首次读取门槛，不自动生成 H。Skill 目录和内容沿用用户修改。开工时 S6 的两个失败由旧 L2 Skill 字面断言引起。测试改为加载现有 STP Skill 并核对 L2 的 PHY/Protocol 及 STP 的 VLAN/实例范围约束。原来的本地事实、远端未决、越权拦截和 REPORT 资格断言均保留。阶段增删见相应 Git checkpoint。

## 免费验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-free/r2-c-http.json -q --tb=short \
  tests/integration/test_r2_incremental_hypothesis.py \
  tests/integration/test_p3_s6_cognitive_integrity.py tests/integration/test_r1_skill_discovery.py \
  --basetemp=.anthill/ctbench/r2-free/r2-c
```

9 passed。受控 GDA 首轮 SDK 包含新 Prompt，采集仅包含种子环境，Host 尚无 H 或 Claim。模型提交两个未评价候选，含合法非种子中间设备。下一轮仍能物理观察，再派发一个完整机制 Goal。独立 HVA 读取并取得自身 Receipt、提交 Claim、SUPPORTS 和 PROVISIONAL REPORT。GDA 使用确认接收的报告和 Claim 修订同一实际版本，采用报告提交 PARTIAL。另一候选保持未评价。SQLite 恢复核对正式结果和方向性关系。测试过程中真实 Provider 请求及费用为零。

受控动作证明工程链可执行，真实 GDA 的候选时机、机制质量及调查策略须通过后续模型实验观测。
