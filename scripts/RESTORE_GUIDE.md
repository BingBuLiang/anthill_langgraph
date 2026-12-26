# GNS3 拓扑与配置还原使用手册

本手册说明如何使用 `restore_topology.py` 与 `restore_configs.py`，把导出的 JSON 拓扑和设备配置还原到 GNS3 服务器上。

- 两个脚本只用 Python 标准库（`urllib`、`zipfile` 等），**不需要 `pip install` 任何依赖**。
- 脚本不读取系统代理（`HTTP_PROXY` 等），直接连接内网 GNS3。
- `restore_configs.py` 复用了 `restore_topology.py` 里的客户端代码，**两个文件必须放在同一目录**。

## 目录

1. [整体流程](#1-整体流程)
2. [环境与准备](#2-环境与准备)
3. [五分钟上手](#3-五分钟上手)
4. [脚本一：restore_topology.py 还原拓扑](#4-脚本一restore_topologypy-还原拓扑)
5. [脚本二：restore_configs.py 还原配置](#5-脚本二restore_configspy-还原配置)
6. [完整实战示例](#6-完整实战示例)
7. [常见问题排查](#7-常见问题排查)
8. [退出码与文件清单](#8-退出码与文件清单)

---

## 1. 整体流程

```
拓扑 JSON ──► restore_topology.py ──► GNS3 项目（节点 + 连线 + 端口名）
                                             │
设备配置 .cfg ──► restore_configs.py ─────────┘（按 节点名 == cfg 文件名 匹配后导入）
```

两步是**独立**的：

- 拓扑脚本负责“建项目、画节点、连线、校验、启动节点”。
- 配置脚本负责“找到项目、匹配节点、打包成扁平 ZIP、上传导入、轮询进度”。

配置导入接口不认 JSON 里的 `node_id`，**只认节点 `name`**，因此还原后的节点名必须和 `.cfg` 文件名（去掉 `.cfg`）完全一致（区分大小写）。

---

## 2. 环境与准备

### 2.1 运行环境

| 项目 | 要求 |
|---|---|
| Python | 3.8 及以上（Windows / Linux / macOS 均可） |
| 第三方依赖 | 无 |
| 工作目录 | `restore_topology.py` 和 `restore_configs.py` 所在目录 |
| 网络 | 本机能访问 GNS3 服务器的 `3080` 和 `8000` 端口 |

### 2.2 GNS3 服务器默认连接参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--host` | `10.139.194.175` | GNS3 服务器地址或域名 |
| `--api-port` | `3080` | v3 API 端口（`/v3/*`） |
| `--app-port` | `8000` | 配置/项目应用端口（`/application/*`、`/emulation/*`） |
| `--username` | `admin` | 登录用户名 |
| `--password` | `admin` | 登录密码 |

所有命令都可以用 `--help` 查看最新参数：

```bash
python restore_topology.py --help
python restore_configs.py --help
```

### 2.3 需要准备的文件

**拓扑 JSON**（任选其一，脚本自动识别格式）：

- 精简导出格式：`topo_data_replaced1.json`
  - 顶层只有 `nodes` 和 `links`；节点直接带 `node_type`、`image`、`adapter_numbers`、`x`、`y`。
- GNS3 原始项目导出格式：`CampusNetwork(Hub-spoke)-for-GSMA_topology.json`
  - 节点里带 `properties.image`（docker）或 `properties.hda_disk_image`（qemu）、`properties.adapters`、`ports` 列表；
  - 链路端点通常没有 `port_name`，脚本会按节点的 `ports` 表 + `(adapter_number, port_number)` 自动反查端口名；
  - 顶层若带 `project_name`，会自动用作默认还原项目名的来源。

**设备配置**：

- 一个目录（递归扫描 `.cfg`）、一个 ZIP（可含 `config_files/` 等子目录，脚本会自动摊平）、或单个 `.cfg` 文件；
- 文件名即设备名，例如 `Aegis-Prime-01.cfg` 对应节点 `Aegis-Prime-01`。

---

## 3. 五分钟上手

先用默认的 22 节点示例走一遍（在 `D:/program/program` 下执行）：

```bash
# 1) 只校验拓扑 JSON，不连接服务器
python restore_topology.py topo_data_replaced1.json --dry-run

# 2) 创建项目、部署拓扑、启动全部节点
python restore_topology.py topo_data_replaced1.json --project-name my_bank22 --start

# 3) 先查看配置匹配情况（只读，不会上传）
python restore_configs.py --configs net_22nodes/config_files \
    --project-name my_bank22 --dry-run

# 4) 正式导入配置（节点应已启动；若没启动可加 --start）
python restore_configs.py --configs net_22nodes/config_files \
    --project-name my_bank22 --start
```

看到 `完成。项目: ...` 和 `配置导入完成` 即表示成功。

---

## 4. 脚本一：`restore_topology.py` 还原拓扑

### 4.1 它做了什么

1. 读取并校验 JSON：节点/链路字段是否齐全、`node_id` 是否唯一、节点名是否重名、链路是否引用了不存在的节点、端点是否缺 `adapter_number/port_number`。
2. 为所有节点重新生成 `node_id`，为链路生成 `link_id`，并同步改写链路中的节点引用。
3. 查找/创建项目：调用 `POST /emulation/projects`。
4. 检查镜像：确认项目环境里是否有 JSON 中用到的镜像。缺失只告警，不阻止部署。
5. 部署拓扑：调用 `POST /application/projects/{project_id}/topo`，提交节点和链路（节点的 `project_id` 自动改成新项目 ID）。
6. 校验部署结果：通过 v3 API 核对节点名称集合、节点数、链路数，以及每条链路的 `(节点名, adapter_number, port_number)` 是否与 JSON 一致。
7. 可选启动：加 `--start` 后逐个调用启动接口，并轮询到全部节点 `status == started`。

### 4.2 默认项目名规则

- 若 JSON 顶层带 `project_name`（原始导出格式）：默认项目名为 `restored_<project_name>`；
- 否则：默认项目名为 `restored_<JSON 文件名>`（去掉 `.json` 和结尾的 `_topology`）。

| JSON 文件 | 默认项目名 |
|---|---|
| `topo_data_replaced1.json` | `restored_topo_data_replaced1` |
| `CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | `restored_CampusNetwork(Hub-spoke)-for-GSMA` |

### 4.3 常用命令

```bash
# 干跑：只校验 JSON 并打印将提交的节点/链路预览，完全不访问 GNS3
python restore_topology.py topo_data_replaced1.json --dry-run

# 正式还原（新项目，不自动启动）
python restore_topology.py topo_data_replaced1.json --project-name my_bank22

# 还原并启动全部节点（默认最多等 600 秒）
python restore_topology.py topo_data_replaced1.json --project-name my_bank22 --start

# 指定另一台 GNS3 服务器和账号
python restore_topology.py topo_data_replaced1.json \
    --host 192.168.1.50 --api-port 3080 --app-port 8000 \
    --username admin --password admin --project-name my_bank22

# 遇到同名项目时复用（项目里已有节点时还要加 --allow-nonempty）
python restore_topology.py topo_data_replaced1.json \
    --project-name my_bank22 --reuse-existing

# 原始项目导出格式
python restore_topology.py "CampusNetwork(Hub-spoke)-for-GSMA_topology.json" --start
```

### 4.4 参数说明

| 参数 | 默认 | 说明 |
|---|---|---|
| `topo_json` | `topo_data_replaced1.json` | 拓扑 JSON 路径（位置参数，可省略） |
| `--host` | `10.139.194.175` | GNS3 服务器地址 |
| `--api-port` | `3080` | v3 API 端口 |
| `--app-port` | `8000` | `/application/*`、`/emulation/*` 在 `--api-port` 返回 404 时尝试的备用端口 |
| `--username` / `--password` | `admin` / `admin` | 登录凭证 |
| `--project-name` | 见 4.2 | 指定新项目名 |
| `--reuse-existing` | 关 | 项目已存在时复用；默认报错退出 |
| `--allow-nonempty` | 关 | 配合 `--reuse-existing`，允许项目已有节点时继续叠加部署（慎用，可能造成重复节点） |
| `--start` | 关 | 部署完成后启动所有节点并等待 `started` |
| `--start-timeout` | `600` | 等待节点启动的超时秒数 |
| `--dry-run` | 关 | 只做本地校验和预览，不访问服务器 |

### 4.5 提示与告警

- `镜像缺失`：说明该项目的 GNS3 环境里没有对应镜像/模板。需要先在 GNS3 中导入镜像，再删除并重新还原项目。
- `拓扑校验未通过或未执行`（退出码 2）：通常是部署后接口读不到节点（登录失败或权限问题），请登录 GNS3 界面人工核对。
- `部分节点未成功启动`（退出码 3）：节点镜像/资源不足或启动慢，可在 GNS3 界面查看节点日志。
- 脚本创建项目后会输出 `project_id`，配置还原时可以拿它配合 `--project-id` 使用。

---

## 5. 脚本二：`restore_configs.py` 还原配置

### 5.1 它做了什么

1. **收集配置**：
   - 目录：递归查找 `.cfg`（忽略隐藏目录和 `__MACOSX`）；
   - ZIP：自动忽略路径前缀，只用文件名匹配；
   - 单个 `.cfg`。
   - 同名配置冲突会直接报错，避免不确定用哪份。
2. **定位项目**：`--project-name` 或 `--project-id` 二选一；项目不存在会列出附近现有项目名方便排查。
3. **匹配配置与节点**：节点名与 cfg 文件名（去掉 `.cfg`）**精确匹配，区分大小写**。
   - 配置在项目里找不到同名节点：默认告警并跳过；加 `--strict` 直接报错退出。
   - 项目节点没有对应配置：默认告警并跳过（该节点保持原配置）；加 `--require-all` 直接报错退出。
4. **重新打包**：把匹配上的配置打成一个**根目录扁平 ZIP**，避免原始压缩包带 `config_files/` 前缀导致服务端匹配失败。可加 `--save-zip` 留一份到磁盘。
5. **确保节点就绪**：未启动的节点会阻塞并报错；加 `--start` 会自动启动并等待全部目标节点 `started`。
6. **上传并轮询**：
   - `POST {app}/application/projects/{project_id}/config/import`，字段名 `import_config`；
   - `GET {app}/application/projects/{project_id}/config/import/progress`，`progress >= 100` 成功，`progress == -1` 失败；
   - 失败会自动重试（`--retries`，默认 3 次），最后打印成功/失败设备明细。

> 配置接口认证会自动尝试 Basic、Bearer、无认证，并同时尝试 `--app-port` 与 `--api-port`，所以端口或鉴权方式有偏差时一般能自动适配。

### 5.2 常用命令

```bash
# 只查看匹配情况：会登录服务器读取项目节点，但不会启动节点、不会上传
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_topo_data_replaced1 --dry-run

# 正式导入（目录）
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_topo_data_replaced1 --start

# 配置源是 ZIP（可带嵌套目录）也可以
python restore_configs.py --configs net_22nodes/config_files.zip \
    --project-name restored_topo_data_replaced1 --start

# 用 project_id 定位项目（拓扑还原输出里有）
python restore_configs.py --configs net_22nodes/config_files \
    --project-id 0f1e2d3c-xxxx-xxxx-xxxx-xxxxxxxxxxxx --start

# 同时把待上传的扁平 ZIP 另存一份
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_topo_data_replaced1 --start --save-zip output_configs.zip

# 严格模式：多余 cfg 或缺失 cfg 都直接中止
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_topo_data_replaced1 --strict --require-all
```

### 5.3 参数说明

| 参数 | 默认 | 说明 |
|---|---|---|
| `--configs` | 必填 | 配置来源：目录 / ZIP / 单个 `.cfg` |
| `--project-name` | — | 目标项目名称（与 `--project-id` 二选一，必填其一） |
| `--project-id` | — | 目标项目 UUID |
| `--host` | `10.139.194.175` | GNS3 服务器地址 |
| `--api-port` | `3080` | v3 API 端口 |
| `--app-port` | `8000` | 配置导入接口优先使用该端口 |
| `--username` / `--password` | `admin` / `admin` | v3 登录与配置接口认证凭证 |
| `--start` | 关 | 目标节点未启动时自动启动并等待 `started` |
| `--start-timeout` | `600` | 等待节点启动的超时秒数 |
| `--pre-import-wait` | `10` | 节点全部 `started` 后、开始导入前额外等待的秒数（让设备控制台/服务就绪） |
| `--timeout` | `600` | 单次导入进度轮询超时秒数 |
| `--interval` | `2` | 进度轮询间隔秒数 |
| `--retries` | `3` | 上传失败或 `progress=-1` 时的最大尝试次数 |
| `--strict` | 关 | 存在项目中没有对应节点的多余 cfg 时报错退出 |
| `--require-all` | 关 | 存在没有对应 cfg 的项目节点时报错退出 |
| `--save-zip` | 无 | 把最终上传的扁平 ZIP 另存到指定路径 |
| `--dry-run` | 关 | 读取项目节点并展示匹配/状态，不启动、不上传 |

### 5.4 配置还原的注意事项

- **节点必须先处于 `started`**：`--dry-run` 只报告状态；正式运行不带 `--start` 且节点未启动时会以退出码 3 结束。
- **设备刚启动时可能还没准备好**：防火墙/路由器类设备启动后 CLI 需要时间，若导入偶发失败，可增大 `--pre-import-wait`（例如 20~30 秒）或 `--retries`。
- **cfg 文件名必须与节点名一致**：`PE2.cfg` 只能匹配节点 `PE2`；带空格、大小写不同都不行。
- **导入后的设备配置以 GNS3 导入接口行为为准**：脚本只负责上传并等待进度；失败设备会打印 `error_msg`，可结合 GNS3 界面确认。

---

## 6. 完整实战示例

### 示例 A：22 节点 bank22 项目

```bash
cd D:/program/program

# 1) 校验拓扑
python restore_topology.py topo_data_replaced1.json --dry-run

# 2) 还原拓扑 + 启动节点
python restore_topology.py topo_data_replaced1.json \
    --project-name restored_bank22 --start

# 3) 预检配置匹配
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_bank22 --dry-run

# 4) 导入配置
python restore_configs.py --configs net_22nodes/config_files \
    --project-name restored_bank22 --start
```

预期输出要点：

- 拓扑：`JSON 校验通过: 节点 22 个（docker 19, qemu 3），链路 34 条` → `创建项目成功` → `拓扑部署成功` → `拓扑校验通过：节点名称与链路端口完全一致` → `全部节点已启动 (started)`。
- 配置：`成功匹配 22 个` → `目标节点已全部启动 (started)` → `上传成功，开始轮询导入进度` → `导入进度: 100%` → `配置导入完成` → `导入明细: success 22`。

### 示例 B：CampusNetwork(Hub-spoke)-for-GSMA（47 节点）

工作区里目前只有这份拓扑 JSON，没有对应的 `.cfg` 配置目录。

```bash
cd D:/program/program

# 1) 校验拓扑（47 节点 / 59 链路）
python restore_topology.py "CampusNetwork(Hub-spoke)-for-GSMA_topology.json" --dry-run

# 2) 还原拓扑（默认项目名 restored_CampusNetwork(Hub-spoke)-for-GSMA）
python restore_topology.py "CampusNetwork(Hub-spoke)-for-GSMA_topology.json" --start
```

拿到对应的 cfg 目录或 ZIP 后（假设目录名为 `CampusNetwork_configs`）：

```bash
# 3) 预检匹配（项目名含括号，务必用引号包住）
python restore_configs.py --configs CampusNetwork_configs \
    --project-name "restored_CampusNetwork(Hub-spoke)-for-GSMA" --dry-run

# 4) 正式导入
python restore_configs.py --configs CampusNetwork_configs \
    --project-name "restored_CampusNetwork(Hub-spoke)-for-GSMA" \
    --pre-import-wait 20 --start
```

### 在 Windows CMD / PowerShell 中运行

如果不用 Git Bash，命令形式相同，注意：

- 项目名或文件名带括号、空格时，**必须用双引号包住**；
- PowerShell 中把 `\` 换成 `` ` ``（续行符）或写成一行；
- 工作路径可以写绝对路径，例如：

```powershell
python D:\program\program\restore_topology.py "D:\program\program\CampusNetwork(Hub-spoke)-for-GSMA_topology.json" --start
python D:\program\program\restore_configs.py --configs D:\program\program\CampusNetwork_configs --project-name "restored_CampusNetwork(Hub-spoke)-for-GSMA" --start
```

---

## 7. 常见问题排查

| 现象 | 可能原因 | 处理方式 |
|---|---|---|
| `请求失败: <urlopen error ...>` / 连接超时 | 地址不对、端口不通、服务器未启动 | 确认 `--host`/`--api-port`/`--app-port`；先用浏览器或 `curl` 测 `http://host:3080/v3/status` |
| `GNS3 v3 登录失败` | 用户名/密码不对或服务未开认证兼容模式 | 检查 `--username/--password`；配置还原时确认服务器允许 Basic 或 Bearer 认证 |
| `已存在同名项目 'xxx'` | 之前还原过同名项目 | 换 `--project-name`，或加 `--reuse-existing`（项目中已有节点时再加 `--allow-nonempty`） |
| 部署提示 `镜像缺失` | GNS3 环境没有该镜像/模板 | 先在 GNS3 导入镜像，再删除项目重新还原 |
| 只报 `镜像缺失` 但仍继续 | 镜像检查是非阻塞告警 | 部署后节点可能启动失败，需先补齐镜像 |
| 拓扑校验未通过（退出码 2） | 接口返回异常或登录失败跳过校验 | 登录 GNS3 Web 界面确认节点与连线，再检查账号权限 |
| 节点启动超时（退出码 3） | 镜像启动慢、资源不足、节点依赖镜像缺失 | 查看具体未启动节点名，在 GNS3 界面查看节点日志；可调大 `--start-timeout` |
| 配置脚本报项目不存在 | 项目名拼写不一致或项目未创建 | 先用 `restore_topology.py` 建项目；项目名含括号/空格要加引号；也可以直接用 `--project-id` |
| `没有任何配置能与项目节点匹配` | cfg 文件名与节点名不一致 | 用 `--dry-run` 查看匹配结果，把 cfg 重命名为对应节点名（去掉 `.cfg` 后完全一致） |
| 存在多余配置被跳过 / 缺失配置告警 | 配置集合与项目节点集合不一致 | 默认跳过并继续；确认无误后可加 `--strict` / `--require-all` 提前拦截 |
| 配置导入失败 `progress=-1` | 设备尚未就绪、配置内容报错、节点状态异常 | 脚本会自动重试；看打印的失败设备 `error_msg`，适当增大 `--pre-import-wait`，或在界面确认设备是否已启动 |
| `以下节点尚未启动`（退出码 3） | 配置还原时节点还是 stopped | 加 `--start` 让脚本自动启动并等待 |
| ZIP 上传后设备名匹配不上 | 原 ZIP 带了 `config_files/` 子目录前缀 | 直接用本脚本，它会自动摊平；如需手动包 ZIP，确保 `.cfg` 在压缩包根目录 |
| `配置接口请求失败 ... HTTP 404/405` | 端口或网关路径不对 | 确认 `--app-port`（常见为 8000），脚本也会自动尝试 `--api-port` |
| 默认服务器不是你的环境 | 默认 `10.139.194.175:3080/8000` | 显式传 `--host`、`--api-port`、`--app-port` |

---

## 8. 退出码与文件清单

### 退出码

`restore_topology.py`：

| 退出码 | 含义 |
|---|---|
| `0` | 成功（校验通过、部署完成；如指定 `--start` 则节点全部启动） |
| `1` | JSON 校验失败、项目重名（未加 `--reuse-existing`）、项目非空、部署失败等 |
| `2` | 拓扑部署后校验未通过或未能校验（需人工到 GNS3 确认） |
| `3` | `--start` 后部分节点未成功启动 |
| `130` | 用户 Ctrl+C 中断 |

`restore_configs.py`：

| 退出码 | 含义 |
|---|---|
| `0` | 配置导入完成（`progress >= 100`） |
| `1` | 参数/配置收集错误、登录失败、项目或节点不存在、无匹配、`--strict`/`--require-all` 拦截 |
| `2` | 上传或配置导入失败（含重试耗尽、超时） |
| `3` | 目标节点未启动（未加 `--start`）或启动等待失败 |
| `130` | 用户 Ctrl+C 中断 |

### 相关文件

| 文件 | 作用 |
|---|---|
| `restore_topology.py` | 拓扑 JSON → GNS3 项目（节点/链路/校验/启动） |
| `restore_configs.py` | `.cfg` 配置 → GNS3 对应节点（匹配/打包/导入/进度） |
| `gns3_tools.py` | 原始导出工具（提取节点、链路、端口名，生成拓扑 JSON） |
| `topo_data_replaced1.json` | 精简格式拓扑示例（22 节点 / 34 链路） |
| `CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | GNS3 原始项目导出格式示例（47 节点 / 59 链路） |
| `net_22nodes/config_files/` | 22 节点对应的 `.cfg` 配置示例 |
| `net_22nodes/config_files.zip` | 带子目录前缀的 ZIP 示例（脚本会自动摊平） |

> 安全提醒：`--username/--password` 通过命令行明文传入，会留在终端历史记录中；建议在受控环境使用最小权限账号，并在共享终端执行后清理命令历史。
