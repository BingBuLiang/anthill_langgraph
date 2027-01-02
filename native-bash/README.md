# Anthill 独立调查工作区

从仓库根目录运行。需要 Python 3.13、uv、zstd 和 Linux Docker daemon。macOS 上本次使用 Colima，用户主目录须允许 Docker 绑定挂载。镜像仅构建一次，运行时不拉取。未启动 Docker 或缺少镜像时，调查返回失败，不会在 Host 执行命令。

## 初始化和离线验收

```bash
uv sync --python 3.13 --frozen --extra agents --extra dev
source .venv/bin/activate
export PYTHONPATH="$PWD/src:$PWD"
export Q81="$PWD/../anthill_context_organization/.anthill/public_run/81"
export BASE="$PWD/../anthill_delivery_contract"
export ARCHIVE="$BASE/.anthill_runs_server4/Q81-native-1798774138497"
export T1="$HOME/.codex/visualizations/2027/01/01/01a2cf55-30fd-71d2-a8ac-98a9b1b20daa/T1-Q81-THd7KA"
docker build -t anthill-bash-worker native-bash
python native-bash/replay.py "$Q81"
python native-bash/isolation.py
python native-bash/replay.py "$Q81" "$ARCHIVE" "$T1/results.csv"
export SDK_SAMPLES="$(mktemp -d)"
TEST_NATIVE_BASH=1 python -m pytest -qs tests/integration/test_native_workspace.py
python -m pytest -q --continue-on-collection-errors
```

首个 replay 命令创建临时视图并核对 T1 全部文件摘要，退出即清理。第二个以原始会话为准，结果为逐次指标，不输出设备正文。SDK 样例只使用合成设备。矩阵输出依次为题号、组别、轮次、请求字节、总 Token 估算、摘要、正文、Bash、认知图、拓扑、历史、正文数及重复数。历史与工具结果存在包含关系。

本机 Colima 的 Docker CLI 若不能直接拉取镜像，已缓存基础镜像时可在 Colima 中使用已有的构建代理。以下网络选项只用于镜像构建。

```bash
colima ssh -- bash -c 'cd native-bash && docker build --network host --build-arg HTTPS_PROXY --build-arg HTTP_PROXY --build-arg https_proxy -t anthill-bash-worker .'
```

## 运行 Q81

使用同一份公开问题和经过授权的静态回显目录，目录名须为题号。仅在命令目录与 Case 授权完整表达访问限制时使用全量模式。外部服务器另有命令级禁读规则时，须先移除未获授权的材料或改用 collected。不要挂载 Benchmark 根目录。模拟服务器另开终端运行，需安装 CTBench_question/requirements.txt 中的 Flask。

```bash
uv pip install -r CTBench_question/requirements.txt
python scripts/run_ctbench_server.py --port 18081 --data-root "$Q81/.."
```

无模型探针可在完成初始化的终端运行。

```bash
python scripts/run_ctbench.py "$Q81/../q81.json" --question 81 --server http://127.0.0.1:18081 --probe Site2-Leaf-S-01-B 'display ip interface brief'
```

以下两条命令会调用真实模型，仅在获准后使用。沿用外部 .env 的凭证、Case 时间和 Token 预算。两组固定 deepseek-flash，禁用 thinking 使现有后端提交 temperature=0，输出上限 6000。每次自动分配新的本地归档。选 A 或清除实验环境变量即可恢复原行为。

```bash
(set -a; source native-bash/A.env; python scripts/run_ctbench.py "$Q81/../q81.json" --question 81 --server http://127.0.0.1:18081 --dotenv "$BASE/.env" --archive-sdk)
(set -a; source native-bash/D.env; python scripts/run_ctbench.py "$Q81/../q81.json" --question 81 --server http://127.0.0.1:18081 --dotenv "$BASE/.env" --archive-sdk)
```

## 配置和边界

所有键均加 ANTHILL_ 前缀。运行配置由 Case execution limits 保存，完全默认的配置以缺省值表示。恢复时校验配置和静态快照摘要。

| 键 | 默认值 | 含义 |
|---|---|---|
| WORKSPACE_ENABLED | false | 需要 Host 允许原始回显，开启路径证据 |
| BASH_ENABLED | false | 依赖 Workspace 和角色 tool_tags |
| WORKSPACE_SCOPE | authorized_snapshot | CTBench 全授权材料或 collected 已采集成功材料。动态环境按已采集处理 |
| OBSERVATION_BODY_PROJECTION | 未开启工作区时 true，开启时 false | 关闭普通正文常驻，保留新请求交付及必要证据 |
| OBSERVATION_SUMMARY_PROJECTION | 同上 | 控制全量观测摘要 |
| BASH_EXECUTOR / BASH_ISOLATION | dsh / docker | 仅支持此组合 |
| BASH_TIMEOUT_SECONDS | 30 | 1 至 120 秒，单次 timeout_ms 可为 100 至 120000 |
| LEGACY_SEARCH_TOOLS_ENABLED | true | 控制 search_observations 和 search_evidence |

B 组在 D 基础上将 scope 改为 collected 并开启两类投影。C 组仅开启两类投影。模型可在 /workspace/observations 直接搜索，路径登记示例为 `{"path":"DEVICE/ip_addr.txt","line_ranges":[[1,3]]}`。动态视图须同时提供 Bash 返回的 snapshot_id。完整版本变化后重新读取，旧 Evidence 保持原始归档引用。CLI 原始内容和调查结果经不同通道传递，Bash 不产生阅读回执。stdout 和带标记的 stderr 由上游合并显示，超过每流 64 KiB 时检查截断通知和临时文件。

每个实例首次 Bash 启动 Docker Worker。另一个只运行 sleep 的隔离容器只读挂载该实例的 128 MiB tmpfs 卷，以便 Worker 崩溃后保留文件。私有目录跨轮和挂起有效，环境变量与 Shell 当前目录不跨命令。每个实例另有 128 MiB /tmp。DONE 和 Case 退出销毁容器及卷，不归档私有笔记。Host 被强杀或 Docker daemon 重启后的恢复不在保证范围内。技能目录只提供目录索引，正文仍用 load_skill。拓扑文件反映该实例最近通过校验的输入。

执行链沿用 T1 的 Cordis 插件装配、shell.resolve / execute / result 和未改动的 render.ts。上游为 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 0.4.0-rc.2，MIT 见 LICENSE.dsh。Linux 嵌套沙箱报告部分执行并拒绝临时写入，因此使用 dsh-bash-local 和 dsh-subprocess-local，由 Docker 隔离。依赖与完整性摘要见 package-lock.json。

## 正式 Case 入口运行 Q81 离线模拟

按上文初始化虚拟环境、环境变量、Docker 镜像及 Flask。保持上文的本地 CTBench 服务器运行，在已激活相同环境的另一终端执行以下命令。需要 Node 24.21.0 和 @deepseek-ai/dsh 0.4.0-rc.2。

```bash
uv pip install --no-deps 'deepseek-harness-sdk==0.3.0rc2'
export DSH_BIN="$T1/node_modules/.bin/dsh"
python scripts/run_ctbench.py "$Q81/../q81.json" --question 81 \
  --server http://127.0.0.1:18081 --runtime dsh-mock --dotenv /dev/null --archive-sdk
```

请保留 `--runtime dsh-mock`。默认的 anthill 入口可能调用付费模型。模拟模式仅支持新建 Q81 Case，使用 Q81 题面对应的结构化模拟提案和本地脚本化模型。三个角色通过官方 SDK 创建和恢复独立 Session。DSH 负责模型循环、工具消息、历史和自动压缩。Host 在 SDK 返回 idle 时调度，复用角色授权、消息交付、证据原文和版本核验、认知写入、停滞保护、预算与结案检查。请求和压缩用量为模拟估算。支持同轮多工具，按顺序执行。交接后模拟模型主动结束当前轮。暂不支持 Case 崩溃续跑。

检查输出目录中的 q81.json 与 trace_replay.html。预期 Case COMPLETED，诊断 partial。固定搜索来自题面的目的地址，HVA 独立核验后保留未知，无法据此评价根因准确率或自主调查能力。可选的 --archive-sdk 在本机写入 dsh.jsonl，含请求、模拟响应和 SDK 通知，可能包含设备正文，请勿提交或外发。

旧入口和历史回放仍通过 anthill.context 原导入名访问 legacy/context 的投影与历史模块。DSH 路径不运行 SCP、H/M 或旧压缩。诊断消息筛选和证据送达分别保留在 context/messages.py 和 evidence/delivery.py。PoS、Wink 的旧实现仍保留，本次未在 SDK 模式启用。

## 合成数据的 Session 恢复与自动压缩探针

独立入口，不启动原有 Anthill Loop。先按上文完成 uv 和 Docker 初始化。使用 Node 24.21.0、T1 已装的 @deepseek-ai/dsh 0.4.0-rc.2 及 [官方 Python SDK](https://github.com/deepseek-ai/deepseek-harness/tree/master/python/sdk) 0.3.0rc2（MIT）。Python 包与本次下载的 master 对应 Python 源码相同，Node 与 SDK 版本独立。SDK 显式指定 dsh_bin，跳过绑定的另一版 runtime-bin。若重做 uv sync，需要重装 SDK。

```bash
uv pip install --no-deps 'deepseek-harness-sdk==0.3.0rc2'
export DSH_BIN="$T1/node_modules/.bin/dsh"
export TRACE="$(mktemp -d)/trace"
python native-bash/runtime/probe.py "$TRACE"
wc -l "$TRACE"/*.jsonl
```

不依赖 T1 路径，也可把 DSH_BIN 指向另一个同版本 npm 安装的 node_modules/.bin/dsh。脚本检查包名与版本。只用合成 LEFT/RIGHT 数据、固定动作的本地 Messages API 和假密钥，不能用于生产。输出目录须为新路径，可省略。requests、responses 和 notifications 分别记录模型请求体、SSE 响应、SDK 通知。测试模拟用量按请求字节除三向上取整，输出固定 20，最多 32 次，含压缩合计 120 万模拟 Token，保留每次声明的输出上限。总超时 100 秒，单次 SDK run 25 秒。压力试验专用 thresholdRatio 为 0.05。

[SDK 协议](https://github.com/deepseek-ai/deepseek-harness/tree/master/packages/sdk)没有直接注册 Python 工具的 RPC。isolated.yml 关闭 Host Shell、文件工具、会话日志贡献和插件清单上传。bridge.mjs 通过 Cordis tools.register 注册选定的 Anthill 工具，借用本地模拟服务的随机回调路径，接收当前脚本待执行的动作。Host 依据有效菜单、角色配置、授权和当前状态执行 dispatch。Bash 与文件操作沿用独立 Docker Worker。运行时本身是受信进程，不允许改用未审计插件或默认 profile。没有将 Host 文件工具暴露给模型。

固定流程依次驱动真实独立 Session，在 HANDOFF、REQUEST、REPORT 成功后挂起，模拟模型以一次结束回复让 SDK 返回 idle。恢复时主动关闭旧进程并调用 resume_session。请求内逐字核对 read_evidence 原文及已交付版本，沿用 Host 的送达凭据与正式认知校验。探针覆盖双 Bash、拓扑写入与 Bash 混合调用、双证据登记与回读，以及原文尚未送达时拒绝 Claim。探针与正式 Case 复用同一套 SDK 和领域工具适配。不要把此入口替换成付费端点。上面的 Q81 A、D 两组仍走原 Anthill Loop。

## 真实 DeepSeek Flash 运行 Q81（会产生 API 费用）

使用上述 Docker 镜像、Python SDK、Node 及 DSH_BIN。实验工作树默认读取相邻 anthill_delivery_contract 的 .env、public_revision 和已准备的 .anthill/public_run/q81.json 与 81/。可用 ANTHILL_BASE 指定该目录。两个终端都在实验工作树根目录执行，默认使用本机 18082 端口。原有 run_public_revision_mac.sh 保持不变。

```bash
# 终端一
bash scripts/run_dsh_mac.sh --serve
# 终端二
QUESTION_TIMEOUT=3600 bash scripts/run_dsh_mac.sh 81
```

入口采用 --runtime dsh。Host 通过本地回调将官方 SDK 的 Messages 请求转发到 DeepSeek，固定 deepseek-flash、关闭 thinking、max_tokens 6000，沿用原生请求的默认采样行为。同轮多工具按顺序执行。创建 Case 前，独立的 Task Interpreter 只接收原始 Question，使用同一型号模型提交 interpret_task，无需加载诊断角色。模型只从原题摘录三个字符串数组，symptoms 为故障现象，conditions 为调查条件，object_hints 为相关对象。Host 核验原文，将症状原文同时用作描述和引文，按目录唯一绑定设备。跨句线索保留在任务级。读取及故障归因限制由 Host 根据原题、部署策略和 CLI 独立核定，纠错不会撤销原题禁令。无法绑定的普通线索保留原文，无法核定的明确禁令阻止准入。三个字段仅供参考，可能遗漏或误分类，不能作为网络证据或授权。Scoping 据此选择物理范围。每次 GDA 接手时，Host 都将完整原题放入 question，GDA 核对诊断前提与交付要求，并在验证委托中传递相关条件。HVA 和 Scoping 可按需查阅实例只读目录中的 /workspace/topology/question.txt。输出格式沿用 CTBench 契约。首次请求及至多一次格式或引用纠正均计入 Case 调用和 Token 预算，归档在 sdk/ 下的 task-interpreter 文件中。无症状、提案无效或服务失败时停止准入，不回退到正则解析。各角色的调查决策由模型产生。成功交接后 Host 向 DSH 返回本地 Yield 结束当前轮，不额外请求模型。默认沿用原 .env 的 Case 调用次数设置，0 表示不设上限，按需使用 CTBENCH_CASE_CALL_LIMIT 设置正整数。真实请求包含模型可见的网络材料，服务端返回的缓存读取计入输入。

每次运行保存在 .workspace/时间-Q81/。index.html 可按请求查看工具参数、回显与原始报文。sdk/ 中为实际发往 DeepSeek 的 JSON 请求体和收到的 SSE，不保存鉴权头。dsh.jsonl 保存事件、工具结果和用量，sessions/ 保存各实例的 DSH 会话。workspace/observations 是只读共享回显，inventory 与 skills 分别包含设备清单和技能索引。运行中 /workspace/work 在每实例独立限额卷内，正常退出时复制普通文件至 workspace/实例ID/work，跳过链接。未写入时目录为空。topology 目录在此模式下不主动投影，拓扑事实由领域工具维护。归档含网络正文，勿提交或外发。

可以在运行途中手动刷新本地索引。

```bash
.venv/bin/python scripts/dsh_trace.py .workspace/<运行目录名>
```

## 离线复现 Q81 Scoping 停滞与强制交接

先按上文启动本地公开题服务，仅使用 --serve。以下命令使用官方 SDK 和本地模拟模型，不需 API Key。需要原 87 次调用的运行目录、公开题视图和 Docker 镜像。

```bash
export PYTHONPATH="$PWD/src:$PWD"
export DSH_BIN="${DSH_BIN:-$PWD/.workspace/bin/dsh}"
.venv/bin/python native-bash/runtime/replay_stall.py \
  .workspace/20270101-175126-Q81 ../anthill_delivery_contract/.anthill/public_run/q81.json
```

回放从原 SSE 读取 Scoping 工具参数，从 Case 日志取执行事实和回显，不重新执行归档命令。前 87 步按历史动作继续，即使收到提醒也不改变动作，以验证最坏情况下的交接。第 76 至 87 份请求应收到纠偏反馈，第 88 份只提供 handoff。后续交接、GDA、HVA 使用脚本化模型和真实领域工具，GDA 和 HVA 的新 Bash 在各自容器内执行。新记录位于 .workspace/offline-*/，sdk/ 保存关键请求，dsh.jsonl 含完整事件。该实验不能测量真实模型对纠偏的响应。

初始 Scoping 与旧入口共用 host/scoping.py 的判定。提醒随工具结果送达。强制交接时 Cordis 注销其他工具，Host 同步限制菜单并继续校验引用。只有强制交接允许空引用，交接不代表已确认任何拓扑。Scoping 和 HVA 收到症状及授权消息，GDA 保留完整题面和输出要求。Case 原始任务和读取权限不变。


## 原生 Q81 与 SDK 接入差异（0.4.0-rc.2）

对照本地同版本的 dsh-base、dsh-sdk-minimal 的 cordis.patch.yml、原生 Q81 的 native-99.json 和 session.v4.jsonl.zstd、接入后的实际 Messages 请求。sdk-minimal 独立装配，不继承 dsh-base 的全部插件。Python SDK 版本为 0.3.0rc2。

| 能力 | dsh-base 与原生 Q81 | sdk-minimal | Anthill SDK 入口 |
|---|---|---|---|
| Loop 和历史 | agent-loop、session-projection、compaction-basic | 相同核心组件 | 保留，Host 按角色调度 |
| 连续重复工具提醒 | repeat-tool-reminder，3、5、8 次 | 缺少 | 通过 isolated.yml 补回原生插件。Host 独立检查材料变化、停滞和交接 |
| 超长结果恢复 | tool-result-pruner，阈值 8192 字符，保留头 4096、尾 1024 | 缺少 | 加载相同插件。常规请求不按此阈值截断。未验证真实上游超限重试，Host 仍执行预算和完整回执校验 |
| Bash 与工具 | Q81 提供 23 个工具，Bash 每次新建 Shell | 默认可持久化 Shell，danger-full-access | 禁用宿主机 Shell 和文件工具。只开放角色菜单，Bash 走独立 Docker，私有文件跨轮保留 |
| 一轮多调用 | Q81 有 26 轮双 Bash | 原生 Loop 支持 | 移除单工具指令、disable_parallel_tool_use 及单回调限制。按响应顺序执行，不并发修改工作目录 |
| 采样 | Q81 使用 deepseek-flash，thinking 关闭，无显式 temperature 和 tool_choice，输出上限 256000 | 由调用方配置 | 模拟与正式转发统一，不再强制 temperature=0。保留 6000 输出上限和 Case 预算 |

原生 Q81 是单 Agent RCA。99 轮共 125 次 Bash，因预算停止，未完成最终诊断。工具可用不表示实际调用。原生请求未启用 latest-reminder，它不提供重复调用检测。代码助手提示、宿主目录上下文、联网、子代理、会话日志上传和插件清单上传均未引入。保留角色任务，移除对已关闭的观测投影和 recall_context 的指引。

旧 Q37 的 Scoping 在 35 轮发出 167 个工具调用。第 3 轮批量登记证据，第 4 轮批量记录拓扑，第 9 轮将拓扑记录与补查放在同轮，第 35 轮交接。接入修复前的 Q81 复跑有 129 个完成响应，全是单 Bash。题目和角色配置不同，无法据此判定单一原因。

同轮工具共享一次模型决策。工具 ID、参数、菜单及回执顺序均须匹配，按调用分别提交和校验。调度权转移放在最后。下一轮按原始材料逐段确认送达，同轮读取不能为同轮 Claim 生成送达凭据。假设允许先提出，继续沿用既有证据要求。离线停滞回放额外核对第 76、78、81 份请求中的原生提醒。回放强制沿用原动作序列，不能预测模型是否会提前改变调查方向。

## 调查目的与 Trace

`read_cli` 继续采集设备观测。`bash` 的必填字段为 `purpose` 和 `command`，可选字段为 `timeout_ms`。调查目的应说明要查清的问题及其意义，最多 1600 字符，不能只含空白。它用于解释操作，不会传给 Shell，也不构成证据或进展。

在 trace_replay.html 选择工具操作可查看目的、命令和实际返回结果。正式 DSH 运行的 index.html 按请求列出调用。multi_agent_trace.json 的对应事件增加 investigation，按同轮调用序号关联原始参数与反馈。这些本地文件可能包含设备原文，请按原始调查材料保护。

原生重复提醒仍由 dsh-repeat-tool-reminder 产生。repeat.mjs 只在该插件比较 Bash 参数时去掉 purpose，保留命令和超时参数。Host 继续独立检查快照和结果。旧 Q81 回放为每条历史命令补充不同的模拟目的，以检查更换措辞不会重置计数。

DSH 和 dsh-mock 沿用 `ANTHILL_POS_WINK`。默认 `off` 保留原提醒，`shadow` 只记录判定，`assist` 允许投递。Host 在当前任务的每个完整工具批次结束时评估一次，按最近 3 至 8 个有效样本计算 PoS，并检查连续重复、重复登记和验证阶段的非相邻回访。Bash 比较快照、访问记录及输出摘要，空输出还区分命令。调查模式只用于提醒，不能证明命令等价或故障存在。

具体提示只引用本批次可见回执。通常通过 `deferContext` 投递，已有常规停滞纠偏时只细化 `stall_feedback.guidance`，保留纠偏次数。Scoping 强制交接和收尾优先。诊断日志的 `pos_wink` 事件记录评分、触发和投递通道，后续 `response.pos_wink_delivered` 表示已核对模型请求中的提醒。离线验证可运行 `TEST_NATIVE_BASH=1 .venv/bin/python -m pytest tests/unit/test_harness_wink_scoring.py tests/integration/test_harness_wink.py`，使用本机 DSH CLI、隔离镜像和脚本化模拟模型。

## Q1 初始 Scoping 离线回放

初始 Scoping 按模型轮次记录 `scoping_progress`。同轮多个新回显只算一次材料进展。新增证据或正式拓扑变化才重置累计轮数，重复登记不重置。累计 3、5、8 轮及此后每 8 轮有新材料但无正式更新时，通过 DSH 的 `deferContext` 提醒下一轮。停滞纠偏和强制交接优先。进入仅允许 handoff 的阶段后，整批非法调用均拒绝执行，每批消耗一次交接机会，最多三次，仍受 Case 总预算限制。

使用本地已归档的 Q1 和授权数据视图。第一终端启动本地服务。

```bash
export PYTHONPATH="$PWD/src:$PWD"
.venv/bin/python scripts/run_ctbench_server.py --port 18082 \
  --source ../anthill_delivery_contract/public_revision/server_clean_c.py \
  --data-root .workspace/q1-public-1798801892
```

第二终端运行 SDK 回放。模型请求由内存模拟服务处理，Bash 复用归档结果，不执行历史命令。

```bash
export PYTHONPATH="$PWD/src:$PWD" DSH_BIN="$PWD/.workspace/bin/dsh"
for mode in '' --exhaust --record; do
  .venv/bin/python native-bash/runtime/replay_scoping.py \
    .workspace/20270101-191146-Q1 .workspace/q1-public-1798801892/q1.json $mode || break
done
```

默认与 `--exhaust` 回放前 28 轮响应，之后分别模拟改正和连续违规。`--record` 从第 5 轮改用脚本登记证据、记录并查询拓扑，验证交接及 GDA 读取。回放在预算或交接尝试耗尽时停止，不评估真实模型响应提醒的能力。每次生成独立的 `.workspace/offline-scoping-*-Q1/index.html` 和 sdk 目录。

## Bash 原文送达与动态快照

DSH 在下一次请求中确认工具 ID、顺序、成功状态及完整结果后，Host 才核对 Bash 的 stdout 摘要、工作区版本、授权文件及原始归档。只有可逐字节还原的行会进入当前 Agent 的原文送达记录。静态文件按需关联原始 Observation，不保存 Bash 输出为设备回显，不自动创建 Evidence，也不向模型重复投影正文。引用时仍检查当前权限、Observation ID、流、摘要和完整字节范围。

原文核对不接收命令字符串。每次执行期间，Worker 在容器内用 Linux inotify 收集 observations 设备目录下的候选文件。它只能说明文件在该时段有读取事件，不能证明哪个进程读了哪一行，也不能证明模型理解了内容。Host 只确认实际 SDK 回显中逐字节匹配的原文，支持原行、带行号的行和检索上下文。连续行可消除共同表头的歧义。同一片段仍有多个候选时不给回执。缺少访问事件、队列溢出、超过 64 个文件或 8 MiB 候选材料、超过 64 个片段、截断、非零退出或混入 stderr 时保守补读。扫描范围仍记为未知。派生值和私有文件不能登记原始证据。

更新 Worker 时按上文重建镜像。离线已有本分支旧版镜像时，可以直接复用其固定的运行依赖，保留旧镜像并复制两个文件。

```bash
docker tag anthill-bash-worker:latest anthill-bash-worker:before-receipts
docker build --network=none -t anthill-bash-worker:latest -f - native-bash <<'DOCKER'
FROM anthill-bash-worker:before-receipts
COPY worker.mjs access.py /opt/worker/
DOCKER
.venv/bin/python native-bash/isolation.py
```

动态采集时使用 Bash 的 snapshot_id 登记路径证据。若已刷新，先重新读取；旧证据仍绑定原始采集。即使两次采集的正文相同，送达记录也不跨 Observation 复用。工作区版本覆盖全部材料，其他文件刷新也可能触发保守补读。动态验证使用模拟采集，尚未连接 GNS3。

沿用上节本地 Q1 服务、PYTHONPATH 和 DSH_BIN，运行以下离线回放。original 复用全部 30 轮归档响应，no-read 将第 20 轮的两次补读替换为拓扑查询，truncated 为首个 VRRP 输出设置截断标记。旧 Trace 缺少访问事件，以下两组脚本仅在隔离 Docker 内重跑已核查且序列摘要匹配的历史 Bash。只有快照、输出、摘要、退出与截断状态相符时才使用重放采集的访问事件，原始回显始终取自归档。模型使用内存模拟传输。

```bash
for mode in original no-read truncated; do
  .venv/bin/python native-bash/runtime/replay_receipts.py \
    .workspace/20270101-193520-Q1 .workspace/q1-public-1798801892/q1.json --mode "$mode" || break
done
.venv/bin/python -m pytest -q tests/integration/test_bash_receipts.py
```

## Q1 拓扑写入与交接回放

在 DSH 模式下，Host 在写入事务内固定成功变更的节点和边版本。下一轮确认写入回执后，仅在该实例原有交接权限内允许直接选择相应 ID。部分成功只包含写入成功的条目，不为未变更条目授予新权限。同一批工具尚未收到写入回执，不能提前引用。交接仍检查当前版本和披露权限，不替代完整拓扑查询，不放宽 INFORM 或其他工具的引用要求。

HANDOFF 返回 accepted_references 和 excluded_references。排除项列明字段、引用、错误码与原因。接受列表来自实际写入的消息，是否送达另看 GDA 请求与 delivery 事件。强制交接仍允许空列表。

沿用上节本地 Q1 服务、环境变量和更新后的 Docker 镜像。回放不发起真实模型调用。每次生成独立的 .workspace/offline-handoff-* 目录，含 index.html、sdk、replay-check.json 和 Host 归档。

```bash
for mode in original lean mixed early; do
  .venv/bin/python native-bash/runtime/replay_handoff.py \
    .workspace/20270101-194550-Q1 .workspace/q1-public-1798801892/q1.json --mode "$mode" || break
done
```

- original 复用全部 30 轮归档响应，不改变原动作。
- lean 去掉尚未登记时读取 E1 的失败调用和 7 次重复补读，保留 E11–E13 的必要补读。相应移除两轮空响应，调用上限设为 28 以保留同一强制交接位置。
- mixed 在第 29 轮追加两个无效 ID，检查排除原因与 GDA 实收列表。
- early 复用前 16 轮，脚本在第 17 轮直接交接两个设备及两条边，随后模拟 GDA 独立补读。此时未触发预算保留。脚本只验证能力，不预测模型选择。
