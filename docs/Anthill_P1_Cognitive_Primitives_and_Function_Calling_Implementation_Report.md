# Anthill P1 认知原语与 Function Calling 实施报告

## 工程状态

P1 已实现三角色原生菜单迁移和专项入口。定向软件验收通过，全量联合验收尚未通过。四个专项入口均已完成零付费回放。新的真实模型认知验收等待本轮费用上限确认。

工作从 `22965d7` 开始。它在 `919d74aa1e0db6b1b63932974c8f0ca31978b024` 后只添加昨晚的综合报告。昨晚记录的运行包指纹为 `4fe1c5df199c85e95edb3390568407b7db60100ea5d18d958d032bfc517a821a`，全量回归为 1497 passed、1 skipped。第三组之后的主 Skill 章节修复基于该提交保留。既有 `.gitignore`、repair 文件删除和未跟踪的 `docs/archive_gda/` 独立保留。

## 六次真实运行

| 运行 | GDA 可观察行为 | 工程证据 |
| --- | --- | --- |
| 01 | 反复恢复配置和运行观测，退出时提及重复实地址 | 两次请求超过原文单窗上限，候选与委派工具始终可用 |
| 02 | 重复读取后留下广告与二层路径的不确定性 | 没有候选或委派调用及其拒绝 |
| 03 | 重规划后保存两个未评价候选，接着又查询和加载 Skill | SDK 0020 保存候选，0021–0023 都暴露委派；SQLite 有候选提交和进展重置，无 Goal 或 HVA 派发 |
| 04 | 看见重复地址异常，未提交可检验机制 | 正常轮次有合法候选菜单，无提交拒绝 |
| 05 | 多次检索后，广告和二层条件仍未区分 | 目录可复制的 `SKILL` 被拒，同案另有自拟章节被合法拒绝 |
| 06 | 报告重复地址观察，仍停在材料检索 | 出现同一主 Skill 章节缺陷；无候选或委派拒绝 |

历史六案全部 `NO_PROGRESS`，合计 47 次物理采集和 230 次归档访问，零 HVA。候选工具在历史 Wire 宣称可省略不确定归因对象，冻结约束要求非空合法归因对象。旧委派表单要求理解嵌套 Goal、精确目标和授权选择器。重复原文与动态工作台体积也构成认知摩擦。历史动作没有证明这些摩擦导致了不委派。Run 03 已做出两个候选，随后三轮选择继续检索，这是观察到的模型行为。归档窗口拒绝执行原有限制，主章节不可复用是已修复的软件错误。 [昨晚综合审计](Anthill_Context_Engineering_Overnight_Final_Audit_Report.md)

## 工具及消费者

| 处置 | 旧生产接口与新入口 | 消费链 |
| --- | --- | --- |
| RETAIN | 原始归档、Locate/Cite、安装时已注册的只读能力、拓扑查询、认识事务、Assignment、REPORT、首交接 Read Gate、完整 RCA gate | 原有 Gateway、共享知识、TurnAdmission 和 SQLite |
| REPLACE | `read_network/read_cli → observe`，`inspect_evidence → look`，`query_topology → explore`，`load_skill → learn` | 三角色菜单分别裁剪，绑定至原有内部动作 |
| REPLACE | `submit_topology_update → structure_update`，`return_result → handoff` | 初始及定向 Scoping 使用同一结构和交接执行逻辑 |
| REPLACE | `propose_hypotheses → hypothesize`，`revise_hypothesis → revise`，`submit_claims → claim/relate` | GDA 独占候选，GDA/HVA 原有共享认识图仍为权威 |
| REPLACE | `verify_open → verify`，`delegate_scoping → request_discovery`，`revise_scope/request_verification_read → request_scope` | GDA/HVA 经当前授权链派发，HVA 位于现行精确授权边界之内 |
| REPLACE | `conclude/abstain → respond`，`report` 保留 | 复用现有独立报告与结案准入 |
| DELETE | Native 菜单旧同义工具、模型自填候选 ID、模型自填新 Claim 别名、候选别名错误专用重规划分支、结案对同轮别名的绑定 | 内部持久化标识、历史只读审计、事务保护继续使用 |
| DEFER | 完整 HVA 命题自主授权、独立 `partial` 终态、首交接 Read Gate 退出 | P2/P3 |

## 实际 SDK 菜单和调用成本

下表按 UTF-8 紧凑 JSON 计量 Tools，动态内容为最后一条 user message。GDA/HVA 使用同一个 P0-F Run03 捕获回放 fixture，Scoping 使用 Run03 首次请求与冻结专项首次请求。可用性变化会影响菜单。数据不是 Token、认知效率或实际费用的推断。

| 角色和口径 | P0 菜单 | P1 菜单 | 工具数 | Tools 字节 | 动态字节 |
| --- | --- | --- | --- | --- | --- |
| Scoping 首轮 | read_cli, load_skill, submit_topology_update, return_result, inspect_evidence, query_topology | observe, learn, structure_update, handoff, look, explore | 6→6 | 15,879→15,902 | 3,754→3,754 |
| GDA 首轮 | query_topology, propose_hypotheses, revise_hypothesis, submit_claims, read_cli, inspect_evidence, load_skill, delegate_scoping, revise_scope, verify_open, conclude, abstain | observe, explore, hypothesize, revise, claim, relate, look, learn, request_discovery, request_scope, verify, respond | 12→12 | 31,277→28,157 | 4,575→4,475 |
| HVA 首轮 | submit_claims, read_cli, inspect_evidence, load_skill, request_discovery, request_verification_read, report, query_topology | observe, claim, relate, look, learn, request_discovery, request_scope, report, explore | 8→9 | 17,469→17,032 | 11,914→11,947 |

单个假设的公开必填项是 mechanism、rationale、fault_targets 三项。旧 Schema 仅要求前两项，工程合同要求三项。新接口明确这项约束并删除候选 ID。专项联合回放的 HVA 开场动态输入为 85,883 字节，覆盖八份采集形成的较大工作台。精简 Schema 后仍需观察动态输入在真实案中的认知影响。旧委派顶层必填 goal、targets，内部还需要模式、命题或候选引用以及精确设备结构；新委派顶层要求 question、rationale、focus，普通设备可直接写 ID，coverage、purpose 和相关候选按语义填写。归档 cue 可以在 **零次重读** 下委派。创建 Claim 后提交依赖它的 Relation 需要等实际交付的正式引用，因此从旧别名方案的一个原子调用变为两轮。

```text
Scoping observe  {"device":"DEVICE_A","command":"<authorized CLI>","purpose":"Check interface state"}
Scoping handoff  {"summary":"Local state captured","unresolved":["Peer delivery remains open"]}
GDA hypothesize  {"hypotheses":[{"mechanism":"Policy may suppress the route","rationale":"The route is absent at this stage","fault_targets":["DEVICE_A"]}]}
GDA verify       {"question":"Does the first policy stage permit this route?","rationale":"This separates import filtering from downstream selection","focus":["DEVICE_A"],"target_hypotheses":["<delivered H ref>"],"purpose":"challenge"}
HVA report      {"status":"UNDETERMINED","rationale":"The available view covers only one stage","unresolved":["The upstream policy is not visible"]}
```

## 专项实验

在仓库根目录运行。输入为 Q1、已有本机回放服务和 Run03 SDK 档案。工具读取八个去重的历史 Scoping 采集选择器，重新经当前 Host 实际获取回放材料并交付。固定候选是二层传递中断这一待检验机制，来自历史独立候选。当前阶段重新创建 Case，正常申请 Assignment，无历史 Receipt 迁移。

```sh
.venv/bin/python -u scripts/run_ctbench.py --p1-stage hypothesize --run-dir /private/tmp/p1-hypothesize
.venv/bin/python -u scripts/run_ctbench.py --p1-stage verify --run-dir /private/tmp/p1-verify
.venv/bin/python -u scripts/run_ctbench.py --p1-stage hva --run-dir /private/tmp/p1-hva
.venv/bin/python -u scripts/run_ctbench.py --p1-stage joint --run-dir /private/tmp/p1-joint
```

| 阶段 | 固定输入 | 真实认知验收 |
| --- | --- | --- |
| hypothesize | 八个只读观测和合法 Scoping 交接 | 自主创建有价值、可检验且归因合法的未评价候选 |
| verify | 上述交接和一个受控的已交付 H | 自主选择改变诊断判断的命题并合法启动 HVA |
| hva | 上述前缀和一个合法固定 Goal | 发起有意义的受权调查并提交真实、依据合法的正式 REPORT |
| joint | 相同前缀，HVA 与其后的 GDA 使用真实模型 | REPORT 实际送达，GDA 根据判断和限制作出可追踪的认识修订 |

各命令默认 Provider 请求数为 0。付费模式以 `--p1-max-paid-requests N` 限制实际发出的 SDK 尝试数，包括重试。正式预算由单独确认的总美元上限、每阶段调用分配和配置的模型共同决定。每组使用新目录，保留最终图、SQLite、轨迹及 SDK 记录。首轮建议分阶段设定 6、6、6、8 次请求上限，是否执行取决于已确认的总费用额度。固定候选实验的成功条件适用于阶段能力。

## 已验收合同与余项

已定向验证未读 Capture Locator 可委派，显式 Cite 检查实际主体的交付，折叠引用仍可用，短引用不能静默绑定新版本。专项回放显示八次采集、Case 交接、候选提交、Assignment 签发、HVA 启动及 `verification_report_delivered`。Free fixture 终止是脚本动作。未从这些结果推断真实模型能够独立诊断。

现有批次支持对部分解析错误保留合法候选或查询。HVA 在执行前逐项核验读范围，独立合法观察可继续。批次反馈仍沿用现有业务结果状态字段。GDA 的异构执行、完整的逐项错误汇总和原子数组业务反馈仍有差距。03 中普通 HVA 自主授权、完整的多目标正式报告子引用及部分诊断仍有待 P2/P3。现有 Assignment、Read Gate、REPORT 权威、归因和完整结案规则保持原生产路径。

## 软件验收记录

- Sprint 1 定向回归 22 passed。使用实际生产 SDK、MockTransport 和 SQLite。
- 最终主路径定向回归 65 passed。覆盖三角色菜单与参数，归档权限与窗口，C05 的撤权和折叠，D4 的未读 Capture 委派，GDA/HVA 合法动作的部分成功、REPORT 完整机制正反例、实际交付和 SQLite 恢复，以及第三组后的主 Skill 复用。
- 删除旧结案别名绑定后的最终 REPORT、D4 与 Scoping 定向回归 42 passed。四个菜单实现的 Pyright 检查为 0 errors。
- C08 与公开字段补充回归 8 passed、67 deselected。检查无效 Tool Response 仍确认真正送达的材料、裁剪内容不会取得 Receipt、Case 范围变动与错误字段。
- 四个阶段的零付费入口均成功回放。候选阶段 5 个 SDK 提交，其他三阶段各 7 个。这里的 SDK 提交由实验传输本地应答，各阶段 Provider 请求及新增模型费用均为零。冻结 Run03 回放中每个 Case 记录 8 次采集，候选阶段保存 1 份 H，其余三阶段还各记录 1 次 HVA 启动及 1 份 REPORT 送达。

命令如下，测试目录内历史 mock 的术语迁移仅用于生成新接口调用，生产菜单没有兼容入口。

```sh
.venv/bin/python -m pytest -q tests/integration/test_p0_c_knowledge_access.py tests/unit/test_p0_2_goal_semantics.py tests/unit/test_skill_registry_and_session.py
.venv/bin/python -m pytest -q tests/integration/test_p0_c_knowledge_access.py tests/integration/test_c3_report_authority.py tests/integration/test_p0_d_hybrid_context.py tests/integration/test_hva_verification_update.py::test_verifier_keeps_valid_observation_with_invalid_archive_sibling tests/integration/test_skill_driven_vertical_slice.py tests/diagnosis/general_diagnosis/test_native_tools.py tests/diagnosis/scoping/test_scoping_native_tools.py
.venv/bin/python -m pytest -q tests/integration/test_runtime_p01.py -k 'acknowledges_exact or invalid_verification_goal or scope_revision'
.venv/bin/python -m pytest -q --tb=line
```

### 全量联合回归

最近一次全量快照为 **1429 passed、66 failed、1 skipped**，用时 182.58 秒。前三轮失败数为 280、164、95。最近一次全量的执行版本早于最终的类型收敛和旧终态别名绑定清理。最终源码对实际 REPORT gate、D4 与 Scoping 重跑 42 项并通过。失败项清单保留在 `/private/tmp/anthill-p1-checkpoint-regression.log`。部分失败已定位为旧菜单、别名或整批拒绝断言。仍有跨阶段恢复、混合批次资源结算及实际 SDK 交付的集成用例未通过，不能合并归类为测试改名。

后续应优先把独立 GDA 异构动作扩展到支持生产快照与串行提交的同一事务边界，并验证批次有错误但无增量时的停滞行为。对仍失败的保护性集成项逐一确认生产行为与新接口预期，再用已获授权的固定输入运行真实认知专项。现行工程结果仅支持继续验证。

## Git 和指纹

- Sprint 1 检查点为 `38646bd`，跟踪包含 C01 定点修订的 03 号规格。
- Sprint 2/3 检查点提交主题为 `Validate P1 in production and add controlled CTBench stages`。完整标识见 Git 日志及交付说明。
- 相对 `22965d7`，生产包变更为 +529/−352 行，实验脚本 +164/−10 行，测试 +365/−330 行。另将之前工作区忽略的 03 号规格纳入跟踪，因此 Git 把整份文件计为新增。未将已有 repair 删除计入。
- 实际源码树指纹为 `900e962120fd496c59e0e82efd6d3fa972f1d3babb3747ff80b0210ab1695741`。计算以 `src/anthill` 下按相对路径排序的 149 个文件为输入，每个文件依次散列路径、NUL 分隔符和文件内容的二进制 SHA-256，排除 `__pycache__` 和 `.DS_Store`。同法重建 919d74a 的工作树基线为 `e7e22c2c4837b47bd06709be30cc4c7cee9a742b0b3827996185f1cf0387e9bc`，与昨晚报告的既录指纹口径不同。
