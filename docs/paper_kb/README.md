# 论文库：离线检索与复核

本目录只记录方法、版本和复现步骤。**候选不是现场事实，检索命中也不表示模型读过或采纳了它。**
第一批只增加索引工具和独立查询接口。没有改动 Skill、现有预取、Host、提示词、权限、评分或预算。
原分支本身已有论文 Skill 预取；未启用这里的新索引不能直接称为“无知识库基线”。

## 分层和使用约束

- `src/anthill/knowledge/paper_kb`：两种只读后端，共用 `Hit`。不连接设备或模型，不向上层返回论文正文。
- `scripts/paper_kb`：仅供本地构建、校验和命令行查询。它依赖上面的库，库不依赖脚本或实验目录。
- `tests/unit/test_paper_kb.py`：合成正反例，不依赖论文、题库或 API。
- `snapshot_06.json`：冻结版本的校验值，区分旧卡库构建和实际查询的 SQLite 版本。
- `review.schema.json`：每篇来源一行 JSONL。连续编号按 PDF SHA-256 升序、从 1 开始；
  先固定全文来源，再独立审核每篇来源，不能直接把旧序号套到变更后的库上。

运行环境为项目 Python 3.13+、既有依赖及支持 FTS5 的 SQLite。从仓库根执行，
使用已安装的项目或设 `PYTHONPATH=src`。示例为 Bash；下列变量由操作者指定，不做自动发现。
只使用受信任、静态、不再写入的本地 SQLite 快照，不使用在线库、符号链接或未合并 WAL。

```bash
export PYTHONPATH=src
FULL=../paper_intake_scale_v1/unified_index_v1/snapshot_06/anthill_papers.sqlite3
CARDS=../pm_ctbench_full_kb_02/cards/frozen
SHARDS=../pm_ctbench_full_kb_02/cards/shards
LOCK=docs/paper_kb/snapshot_06.json

python -B -m pytest -p no:cacheprovider -q tests/unit/test_paper_kb.py
python -B -m scripts.paper_kb verify --source "$FULL" --cards "$CARDS" \
    --shards "$SHARDS" --manifest "$LOCK"
python -B -m scripts.paper_kb search --mode fulltext --index "$FULL" \
    --manifest "$LOCK" --text "compare network latency"
python -B -m scripts.paper_kb search --mode card --index "$CARDS/cards.sqlite3" \
    --manifest "$LOCK" --text "compare network latency"
```

### 重建一个新版本

输入是**规范化来源记录和已审核的卡片分片**，不是 PDF。这里只重建检索所需的两张内容表、
FTS 索引和卡片出处材料，不重现历史 PDF 获取/OCR、书目去重或评审人的思考过程。
全文输入为 SQLite 的 `documents(id,work_id,pages)` 与
`passages(id,document_id,page,block,text_sha256,text)`，允许原库更多列；
原段 ID、页号和块号保留。使用来源数据的副本或之前冻结的规范化库，
不能把仓库内的派生文件当成来源。生成的 SQLite 文件与旧库**不保证字节相同**。

```bash
# OUT 必须位于仓库外，父目录已存在，目标本身必须不存在。
OUT=../paper-kb-rebuild
python -B -m scripts.paper_kb build --source "$FULL" --shards "$SHARDS" --output "$OUT"
python -B -m scripts.paper_kb verify --source "$OUT/anthill_papers.sqlite3" \
    --cards "$OUT" --shards "$SHARDS" --manifest "$OUT/release.json"
```

构建前后均保留完整来源版本。正式使用新版本前，独立核对输入、覆盖数、内容和历史命中，
再将审核后的清单单独固定；不能用正在被核对的数据库自己生成的哈希证明其可信。
请勿提交 PDF、数据库、真实题面/答键、来源段落、运行轨迹、凭据、面向特定案例的短转述缓存。
项目外的资产由本地维护者提供，运行时没有路径回退或自动下载。

### 核验范围

- 所有来源都要有记录。候选方法包含查法、前提、支持/反驳预期、止步条件，以及 1–10 个本篇段落 ID。
  只读回查页号、块号、文本哈希；候选按来源和篇内顺序编号，第一条出处为主锚点。
- 卡片文本为带标签的 5 项英文转述，共不超过 420 个 ASCII 字符。
  排除只适合评测、未发现可迁移方法和来源不足的记录；保留排除理由和出处。
  检查重复记录、重复卡、疑似答案/标识符和字段对任一原文段落的连续 8 词重合。
  机械校验不能代替方法适用性、同义重复和泄题的人工复核；每三轮复查模型可见材料和代码。
- 查询层使用全索引 FTS5、整词 OR、BM25 升序、稳定 ID 升序打平，默认两条，无候补。
  `legacy_terms` 使用最后非空行，按历史停词表筛选最多 32 个 ASCII 单词，仅供复现；
  直接调用 `index.search(terms, limit=...)` 不绑定该题面解析方式。
- 全文命中的 `source_sha256` 指向原文块；结构卡命中的 `source_sha256` 指向审核后的卡片文本，
  `anchor_sha256` 才是原文块哈希。不要把任何哈希当成诊断证据。

### 历史实验索引（不是本次迁移新跑的诊断）

冻结来源共 314 条、5,059 页、58,120 块。291 条来源贡献 348 张候选卡；其余 17 条仅供评测、
5 条未发现可迁移方法、1 条来源不足。全部 1,345 个锚点含候选 1,257、排除记录 88。
发现一条来源为幻灯片而非正文、另一条存在分词碎片，不能把 314 报成已核实的正文篇数。
旧快照固定不替换。来源勘误见资产目录的 `corpus_corrections_after_06/SOURCE_ERRATA.md`。

2026-12-17 冻结实验 CT-KB-O2 先全文，再结构卡；每种两个开发案例各一次，均未获得有效提交，
未评分。全文组使用已审核的盲转述，非逐字原文。该结果不能证明两种检索的优劣。
历史协议与终止记录保留在仓库外 `pm_ctbench_full_kb_02/{PROTOCOL.md,REPORT.md}`、
该目录的 `card_test/` 及 `experiments/ct_kb314_review/`。
历史报告中“600 秒”指入口配置，不能替代内部实际生效的更短时限。

迁移需分别检查：离线检索是否等价、Host 是否送达、是否转成真实验证、
最终诊断是否可引用并提交。测试时应明确代码版本、已生效预算、旧预取状态和实际终止原因。


### 静态回放的解析能力标记

Host 在原有的 `commands_by_device` 旁给出 `projection_by_device`，不改变已授权的
命令、顺序或目录上限。每个已显示的命令使用设备的默认值，有同名例外时采用例外值：

- `NORMALIZED_FACTS_POSSIBLE`：当前注册的解析路径在录制字节完整、来源通过校验时
  可能生成可送达的结构化事实。
- `STRUCTURE_ONLY_POSSIBLE`：可能生成用于调查导航的结构信息，不是直接结案证据。
- `ARCHIVE_ONLY`：对已证明平台，此命令没有注册的解析投影。
- `UNATTESTED_PLATFORM`：缺少可信的平台绑定，不预报解析结果。

标记由平台绑定和既有解析器注册表计算，不打开命令输出，不承诺有记录或解析成功，
也不授予新读权限；模型引用时仍须有实际交付并确认的事实。
