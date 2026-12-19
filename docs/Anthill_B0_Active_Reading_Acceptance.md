# B0 主动阅读语义修复与离线验收

基线 `f5eed148`，独立分支 `codex/b0-active-reading`，实现及测试 `c9b2b2b4`。主工作区既有两份 C0 文档保持原样。代码差异可用 `git diff f5eed148 c9b2b2b4 -- src tests` 查看，涉及 7 个生产文件、9 个测试文件，合计 +211 / −96。

## 调用行为

|请求|B0 行为|
|---|---|
|显式 lines / byte_range|合法请求从精确缓存或归档取得正文，按窗口限制返回 OK、text 和原始位置。同一片段可以反复阅读。|
|仅传 observation|继续优先读未交付区间，再找已折叠的区间。没有缺口时保留 ALL_OBSERVATION_TEXT_DELIVERED。|
|合法 CLI 复用|沿用同一 Observation 和原始归档，reused=true、physical_reads=0。允许交付时首窗为 ATTACHED，最新工具回执带正文。缓存失效、刷新、权限、归档或容量不足仍走原处理。|
|截断|next_byte 只表示窗口边界。按行窗口如有未覆盖尾段，continuation 指向仍缺的部分。单独指定子范围不产生“窗口外必有新材料”的提示。|

## 实现与证据

- **读取与计量。** `evidence/tools.py` 移除以可见状态替换正文的分支。`context/observation.py` 复用校验通过的首窗和来源摘要。`evidence/windows.py` 按实例、观察、流和摘要查询既有交付区间，以内部 `_redelivered` 标记全部已交付的窗口。它不授予引用权，未出现在公开工具参数中。网络采集、归档扫描、Evidence 访问、原始字节和模型输入仍各按原合同计量。相同字节不重复占用新增原文字节配额，实际发送的正文参与 SDK 容量与模型用量核算。
- **SDK 呈现。** `context/history.py` 优先为最新批次内每次主动读取保留其应答。跨轮同一完整窗口的旧回执保留恢复定位，旧窗口与当前范围重叠时，仅在历史侧保留差集。同批两个读取指向同一窗口时允许各带一份正文，会增加该次请求字节。仍受原有容量、折叠与来源检查约束。
- **反馈与进展。** `context/feedback.py` 及 `host/loop.py` 区分采集、首次材料和重复交付。已交付的同一正文不重置重复计数，反馈保留 new_material=false。Scoping 原停滞纠正及全局静默恢复不把重读误作新增材料。`network/tools.py` 与读取工具说明同步窗口含义。未新增参数、调度分支、强制退出、Schema 迁移或管理器。
- **不变范围。** 角色 Prompt、工具授权、Ledger、E–C–H、通信、模型、生产预算及 C1 均无改动。工具历史与 SDK 归档仍记录每次动作及其内容，原始采集库不复制采集记录。

## 离线证据

|测试|观察|
|---|---|
|test_explicit_subset_is_delivered_in_latest_sdk_reply|完整观测已有，显式请求前两行三次。SDK 最新回执逐次返回 23 字节，含首次归档读取和后续命中。无错误续读提示，重复计数递增，SQLite 保持一次采集、一个 Observation 及一份原始引用。|
|test_truncated_line_reread_only_suggests_unseen_suffix、test_reread_skips_a_visible_middle_window|首窗 8192 字节，尾部只缺 5 字节时，补读 2 字节后只提示剩余 3 字节。补齐后取消续读。另验证跨越已交付的中间窗口。|
|test_realignment_p4b_execution、test_p2_material_visibility|覆盖同批 CLI 与归档读取、重排、拒绝、预算、原始来源、跨角色隔离。保留扩大区间只计新增原文字节的断言。|
|test_no_progress_read_batches_in_native_model_input|Scoping 和 GDA 反复读取同四条命令，正文实际出现，重复次数递增，物理采集为零，Scoping 原停滞及移交行为保持。|
|test_q1_sdk_replay_retains_observations_and_allows_correction、test_archived_overview_handoff 两种次序|读取主工作区本地私有归档，以离线 SDK 回放。按字节重组历史差集和最新正文，验证无间隙、无重复覆盖并匹配原回显。保留原角色隔离、纠正机会和移交检查。|

## 范围与回归口径

B0 §2.1–2.4 明确要求联动读取、投影反馈和重复检测。只改工具会让旧的历史去重继续省略最新正文，且附文会重置停滞判断。因此局部适配 `context/history.py` 的窗口优先级及 `host/loop.py` 的进展谓词。没有改变调用签名、角色权限、调度策略或原有退出门槛。主工作区另有 AGENTS.md 和 C0 文档修改，未纳入本分支。

使用主工作区虚拟环境，分别将 PYTHONPATH 指向两个独立工作树的 src 和根目录。全仓命令为 `python -m pytest -q -rsf`。专项包括本次变更的 9 个测试文件及 test_context_v02、test_context_third_pass、test_context_fourth_pass。另用主工作区两份已有私有 Q1 资料单独复跑 3 项，未挂载到全仓测试目录，未将这些通过数累加到全仓结果。

|离线检查|通过|失败|跳过|
|---|---:|---:|---:|
|f5eed148 干净基线|1465|2|46|
|c9b2b2b4 全仓|1468|2|46|
|关联专项|154|1|5|
|Q1 私有归档单独复测|3|0|0|

比对失败节点、断言错误和跳过原因（忽略源码行号移动），无新增失败或跳过。跳过主要因为工作树未带本地轨迹或未配置可选归档环境变量。下列存量问题未调整断言或生产参数。

1. test_ctbench_production_runtime_exports_sqlite_events 期望 HTML 不含 SVG，实际含内联图标。
2. test_sdk_body_limit_folds_only_before_transport 期望 60000 字节请求容纳 7800 字节完整窗口，基线和本轮均只呈现 3900 字节。此项也计入专项失败。

16 个改动 Python 文件按文件、规则和消息比对，Ruff 134 → 128，Pyright 180 → 166（显式指定主环境 Python），无新增诊断。Ruff format 检查前后均有 16 个文件建议格式化，保留原有排版，未全文件重排。git diff --check 与基线补丁适用性检查通过。

**结论：B0 离线验收通过，保留上述基线限制。** 现有证据确认读取和进展语义改变，尚未验证是否减少真实模型的重复行为。没有调用付费模型、访问真实设备或启动后续实验。
