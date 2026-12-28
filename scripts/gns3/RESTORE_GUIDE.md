# GNS3 拓扑、配置与故障场景还原使用手册

本手册说明如何使用 `restore_topology.py`、`restore_configs.py`、`echo_to_configs.py`、`restore_fault_configs.py`，把导出的 JSON 拓扑、设备配置（`.cfg` 或回显数据）以及不同故障场景的配置还原到 GNS3 服务器上。

- 所有脚本只用 Python 标准库（`urllib`、`zipfile` 等），**不需要 `pip install` 任何依赖**。
- 脚本不读取系统代理（`HTTP_PROXY` 等），直接连接内网 GNS3。
- `restore_configs.py` 依赖同目录的 `restore_topology.py` 与 `echo_to_configs.py`；`restore_fault_configs.py` 依赖它们三个。**四个 `.py` 文件必须放在同一目录**。

## 目录

1. [整体流程](#1-整体流程)
2. [环境与准备](#2-环境与准备)
3. [五分钟上手](#3-五分钟上手)
4. [脚本一：restore_topology.py 还原拓扑](#4-脚本一restore_topologypy-还原拓扑)
5. [脚本二：restore_configs.py 还原配置](#5-脚本二restore_configspy-还原配置)
6. [不同故障场景配置切换与回显数据](#6-不同故障场景配置切换与回显数据)
7. [完整实战示例](#7-完整实战示例)
8. [常见问题排查](#8-常见问题排查)
9. [退出码与文件清单](#9-退出码与文件清单)

---

## 1. 整体流程

```
拓扑 JSON ──► restore_topology.py ──► GNS3 项目（节点 + 连线 + 端口名，只还原一次）
                                             │
基础配置 .cfg ──► restore_configs.py ────────┤
设备回显 .txt ──► echo_to_configs.py ─┐       │
                                      └─► restore_configs.py ──► 对应节点
                                             │
不同故障场景（Q1/Q2/...，cfg/zip/回显）──► restore_fault_configs.py ──► 按场景切换配置
```

三步是**独立**的：

- 拓扑脚本负责“建项目、画节点、连线、校验、启动节点”，**只需执行一次**。
- 配置脚本负责“找到项目、匹配节点、打包成扁平 ZIP、上传导入、轮询进度”。
- 故障场景脚本负责“在同一个项目里按题切换不同配置”，可选每次切换前用基线配置重置，避免故障配置残留。

配置导入接口不认 JSON 里的 `node_id`，**只认节点 `name`**，因此还原后的节点名必须和 `.cfg` 文件名（去掉 `.cfg`）完全一致（区分大小写）。不同故障情况只改变设备配置内容，不改变节点名，所以可以在同一个项目上反复切换；回显数据同样按设备名对应到节点。

---

## 2. 环境与准备

### 2.1 运行环境

| 项目 | 要求 |
|---|---|
| Python | 3.8 及以上（Windows / Linux / macOS 均可） |
| 第三方依赖 | 无 |
| 工作目录 | `restore_topology.py` 和 `restore_configs.py` 所在目录 |
| 网络 | 本机能访问 GNS3 服务器的 `3080` 端口；服务器若是纯 v3 版本（无自定义 `/emulation` 后端），只开 `3080` 即可，不再要求 `8000` |

### 2.2 GNS3 服务器默认连接参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--host` | `10.139.194.174`（或环境变量 `GNS3_HOST`） | GNS3 服务器地址或域名 |
| `--api-port` | `3080` | API 端口（`/v3/*` 与 `/emulation` 探测都走它） |
| `--app-port` | 不启用（**默认不访问 8000**） | 仅旧平台自定义后端存在 `/application`、`/emulation` 独立服务时显式指定（如 `--app-port 8000`） |
| `--username` | `admin`（或环境变量 `GNS3_USERNAME`） | 登录用户名 |
| `--password` | `admin`（或环境变量 `GNS3_PASSWORD`） | 登录密码 |

### 2.2.1 认证方式说明

两个脚本对需要登录的 GNS3 服务器均已完成认证适配：

- **登录**：先调用 `POST /v3/access/users/authenticate` 用用户名/密码换取 Bearer token；如果服务器没有该登录接口或 token 失效，会自动回退使用 `Basic` 认证（用户名:密码）。
- **拓扑接口**（`/emulation/*` 创建项目、`/application/*` 部署拓扑）：按 `Bearer → Basic → 匿名` 顺序自动尝试；GNS3 服务器开启认证时，只要账号密码正确即可还原拓扑。
- **纯 v3 服务器自动回退**：如果服务器只提供标准 `/v3/*`（同一端口上 `/emulation/projects` 返回 404），`restore_topology.py` 默认（`--api-mode auto`）会自动改用标准 GNS3 REST API：`POST /v3/projects` → `POST /v3/projects/{id}/nodes` → `POST /v3/projects/{id}/links`。默认只访问 `--api-port`（3080），不会再尝试 8000；可用 `--probe` 只读诊断服务器，或用 `--api-mode v3|emulation` 强制指定。
- **配置接口**（`/application/*/config/import` 上传与进度查询）：按 `Basic → Bearer → 匿名` 顺序自动尝试。
- **登录失败处理**：用户名或密码被服务器拒绝（HTTP 401/403）时脚本会立即停止并给出明确提示，不会继续执行无意义的部署。
- **密码提供方式**（任选其一）：
  - 命令行参数：`--username <用户> --password <密码>`；
  - 环境变量：`GNS3_USERNAME` / `GNS3_PASSWORD`（适合不想把密码写进命令历史）。

```bash
# 方式一：命令行传入
python restore_topology.py topo_data_replaced1.json --username myuser --password mypass

# 方式二：环境变量（Git Bash）
export GNS3_USERNAME=myuser
export GNS3_PASSWORD=mypass
python restore_topology.py topo_data_replaced1.json

# 方式二：环境变量（PowerShell）
$env:GNS3_USERNAME="myuser"
$env:GNS3_PASSWORD="mypass"
python restore_topology.py topo_data_replaced1.json
```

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

**回显数据**（没有 `.cfg` 时可由脚本从回显中提取配置）：

- replay 结构：`<回显根目录>/<设备名>/display_current-configuration.txt`（如 `net_22nodes/replay`）；
- 扁平结构：`<回显根目录>/<设备名>.txt` 或 `<设备名>_display_current-configuration.txt`，或单个回显文本文件；
- JSON 结构：每个 JSON 含 `device_name` 与 `commands["display current-configuration"]`（兼容 `logs_extractor.py`）；
- 回显文件中需包含完整配置（以 `return` 结尾）；被截断的回显默认会被跳过。

**不同故障场景的配置**（同一套拓扑对应多套配置）：

- 每个场景可以是 `.cfg` 目录、`.cfg` 扁平 ZIP、回显目录或 JSON 回显目录；
- 场景内的配置同样是“每台设备一份全量配置”，文件/目录名仍对应 GNS3 节点名；
- 可用现成的分题目录/压缩包，例如 `fi_output/Q1/`、`done_zipz_new/network_bank22_question_10_full_configuration/`、`done_zipz_new/network_3_question_100_full_config.zip`（注意这些 bank22 / network_3 数据属于各自对应的拓扑项目，设备名与 `net_22nodes` 的 22 节点不同）。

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

> 不同故障场景需要在同一项目上切换配置（或从回显数据还原配置）时，继续看 [第 6 节](#6-不同故障场景配置切换与回显数据)。`restore_configs.py --configs <场景目录或zip>` 也可以直接上传某一个故障场景。

---

## 4. 脚本一：`restore_topology.py` 还原拓扑

### 4.1 它做了什么

1. 读取并校验 JSON：节点/链路字段是否齐全、`node_id` 是否唯一、节点名是否重名、链路是否引用了不存在的节点、端点是否缺 `adapter_number/port_number`。
2. 登录并选择部署后端（`--api-mode auto` 默认）：先用只读请求探测 `/emulation/projects`，存在则走**平台自定义后端**；不存在（404/405，或端口不可达）则自动改为**标准 GNS3 v3 REST API**。
3. 为所有节点重新生成 `node_id`，为链路生成 `link_id`，并同步改写链路中的节点引用。
4. 查找/创建项目：自定义后端调用 `POST /emulation/projects`；v3 模式调用 `POST /v3/projects`。
5. 检查镜像（仅自定义后端）：确认项目环境里是否有 JSON 中用到的镜像，缺失只告警、不阻止部署；v3 模式跳过此步。
6. 部署拓扑：
   - 自定义后端：`POST /application/projects/{project_id}/topo`，一次性提交全部节点和链路；
   - v3 模式：先 `POST /v3/projects/{id}/open`，再逐个 `POST /v3/projects/{id}/nodes`。**GNS3 3.x 的 `NodeCreate` 只认通用顶层字段（`name/node_type/compute_id/x/y/console_type/symbol/custom_adapters`）和 `properties` 字典**——docker 的 `properties.image`、`properties.adapters`，qemu 的 `properties.hda_disk_image`、`properties.adapters`、`properties.ram` 等必须放在 `properties` 里（放顶层会被静默丢弃，compute 报 `422 Field required: image`）。脚本会自动从 JSON 还原这些属性并放入 `properties`，同时透传 `console_type`（默认 `telnet`）、`custom_adapters`、`symbol`；最后逐条 `POST /v3/projects/{id}/links`（端点只带 `node_id`、`adapter_number`、`port_number`，`node_id` 用服务器新分配的 ID）。
7. 校验部署结果：通过 v3 API 核对节点名称集合、节点数、链路数，以及每条链路的 `(节点名, adapter_number, port_number)` 是否与 JSON 一致。
8. 可选启动：加 `--start` 后逐个调用启动接口，并轮询到全部节点 `status == started`。
9. v3 模式下若本次新建项目部署失败（如服务器不支持某个节点类型），脚本会自动 `DELETE /v3/projects/{id}` 清理半成品项目（不影响 `--reuse-existing` 的既有项目）。

### 4.2 默认项目名规则

- 若 JSON 顶层带 `project_name`（原始导出格式）：默认项目名为 `restored_<project_name>`；
- 否则：默认项目名为 `restored_<JSON 文件名>`（去掉 `.json` 和结尾的 `_topology`）。

| JSON 文件 | 默认项目名 |
|---|---|
| `topo_data_replaced1.json` | `restored_topo_data_replaced1` |
| `1-topo_data_64.json` | `restored_1-topo_data_64` |
| `CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | `restored_CampusNetwork(Hub-spoke)-for-GSMA` |
| `2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | `restored_2-CampusNetwork(Hub-spoke)-for-GSMA` |

> 两种 JSON 结构：`1-topo_data_64.json`（65 节点：58 docker + 7 qemu，95 链路）是**精简格式**，节点只有 `image/adapter_numbers/x/y`，没有 `properties`；`2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json`（47 节点：39 docker + 8 qemu，59 链路）是 **GNS3 原始导出**，节点带完整 `properties` 与 `ports` 表。精简格式的 qemu 节点依赖脚本补全 `platform`、`hda_disk_interface`，并可配合 `--qemu-profile` 补全 `ram/cpus/adapter_type`。

### 4.3 常用命令

```bash
# 干跑：只校验 JSON 并打印将提交的节点/链路预览，完全不访问 GNS3
python restore_topology.py topo_data_replaced1.json --dry-run

# 正式还原（新项目，不自动启动）
python restore_topology.py topo_data_replaced1.json --project-name my_bank22

# 还原并启动全部节点（默认最多等 600 秒）
python restore_topology.py topo_data_replaced1.json --project-name my_bank22 --start

# 指定另一台 GNS3 服务器和账号（不需要 8000 时不要传 --app-port）
python restore_topology.py topo_data_replaced1.json \
    --host 10.139.194.174 --api-port 3080 \
    --username admin --password admin --project-name my_bank22

# 先只读诊断服务器：看 --api-port（默认 3080）是否监听、v3 API 与 /emulation 后端是否可用（不创建任何资源）
python restore_topology.py --probe

# 纯 v3 服务器（只有 3080、没有 /emulation）：默认 auto 会自动回退，也可强制 v3
python restore_topology.py 1-topo_data_64.json --project-name test-hu-1 --api-mode v3

# 1-topo_data_64.json 是精简格式（65 节点 / 95 链路，qemu 节点只有 image）：
# 默认给 qemu 补 platform=x86_64、hda_disk_interface=ide；
# 用 --qemu-profile 指向完整导出，可按镜像名补全 ram/cpus/adapter_type 等属性
python restore_topology.py 1-topo_data_64.json \
    --qemu-profile "2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json" \
    --project-name test-hu-1

# 强制只用平台自定义后端（旧服务器 /emulation 在 8000 时还需 --app-port 8000）
python restore_topology.py topo_data_replaced1.json --api-mode emulation --app-port 8000

# 遇到同名项目时复用（项目里已有节点时还要加 --allow-nonempty）
python restore_topology.py topo_data_replaced1.json \
    --project-name my_bank22 --reuse-existing

# 原始项目导出格式（47 节点 / 59 链路，自带完整 properties）
python restore_topology.py "2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json" --start
```

### 4.4 参数说明

`--username`、`--password` 可以写进每条命令（下文示例中已包含，若服务器是默认 `admin/admin` 可省略），或用环境变量 `GNS3_USERNAME`、`GNS3_PASSWORD` 统一设置。

| 参数 | 默认 | 说明 |
|---|---|---|
| `topo_json` | `topo_data_replaced1.json` | 拓扑 JSON 路径（位置参数，可省略） |
| `--host` | `10.139.194.174`（或环境变量 `GNS3_HOST`） | GNS3 服务器地址 |
| `--api-port` | `3080` | API 端口（所有请求默认走它） |
| `--app-port` | 不启用（默认不访问 8000） | 旧平台自定义应用端口；仅服务器另有 `/emulation`、`/application` 后端时指定 |
| `--username` / `--password` | `admin` / `admin`（可取自环境变量 `GNS3_USERNAME` / `GNS3_PASSWORD`） | GNS3 登录凭证，拓扑还原与建项目都会携带 |
| `--api-mode` | `auto` | 部署后端：`auto`=先探测 `/emulation` 后端，不可用则自动回退标准 v3 REST API；`emulation`=只用平台自定义后端；`v3`=只用标准 GNS3 REST API |
| `--probe` | 关 | 只读诊断：探测 `--api-port` 连通性、`/v3/projects`、`/emulation/projects` 是否可用后退出，不创建任何资源 |
| `--qemu-profile` | 无 | 参考用的完整 GNS3 导出 JSON；精简格式 JSON 的 qemu 节点按磁盘镜像名从它补全 `ram/cpus/adapter_type/boot_priority` 等缺失属性（节点自身已有属性优先，`adapters` 始终以本 JSON 为准） |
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
- `脚本创建项目后会输出 project_id`，配置还原时可以拿它配合 `--project-id` 使用。
- `未检测到自定义部署后端 /emulation，自动改用标准 GNS3 v3 REST API 部署`：服务器只提供标准 v3 API，脚本已自动回退，无需处理。
- `v3 部署模式跳过镜像预检查`：v3 方式没有 `/emulation/.../images` 列表接口，镜像是否存在改为在创建节点时由服务器直接报错。

### 4.6 部署后端：`emulation` 与 `v3`

| 后端 | 用到的接口 | 适用服务器 |
|---|---|---|
| `emulation`（平台自定义后端） | `POST /emulation/projects`、`GET /emulation/projects/{id}/images`、`POST /application/projects/{id}/topo` | 旧实验平台服务器：`3080` 提供 v3 + emulation，`8000` 提供 application；默认只访问 3080，需要旧后端时显式加 `--app-port 8000` |
| `v3`（标准 GNS3 REST API） | `POST /v3/projects`、`POST /v3/projects/{id}/open`、`GET /v3/computes`、`POST /v3/projects/{id}/nodes`、`POST /v3/projects/{id}/links` | 只开 `3080`、没有 `/emulation` 自定义接口的 GNS3 服务器（`10.139.194.174` 即此类） |

- 默认 `--api-mode auto`：登录成功后先用只读 `GET /emulation/projects` 探测已配置端口（默认仅 `--api-port=3080`；`200`/`405` 视为存在，`404` 视为不存在），有则走 `emulation`，没有则走 `v3`。
- 端口默认：`--api-port 3080`，`--app-port` 默认关闭（**不会访问 8000**）。要连旧平台自定义后端时再加 `--app-port 8000 --api-mode emulation`。
- v3 节点映射：`docker` → `properties.image` + `properties.adapters`；`qemu` → `properties.hda_disk_image` + `properties.adapters` + **`properties.platform`**（默认 `x86_64`）+ **`properties.hda_disk_interface`**（默认 `ide`）。原始导出里的 `environment/start_command/ram/cpus/adapter_type/boot_priority/...` 会按白名单带入 `properties`，`container_id`、`qemu_path` 等只读/环境相关字段不带；`adapters` 取 JSON 的 `adapter_numbers`（docker 上限 99、qemu 上限 275）；`compute_id` 自动从 `GET /v3/computes` 选（优先 `local`）；`console_type` 取 JSON 中的值，缺省为 `telnet`。v3 创建链路时端点只提交 `node_id / adapter_number / port_number`，节点 ID 用服务器新建后返回的 ID，JSON 里的 `port_name` 不参与 v3 创建。
- **为什么必须放 `properties`**：GNS3 3.1 的 controller 用 Pydantic `NodeCreate` 接收请求，未声明的顶层字段（`image`、`adapters`、`hda_disk_image` 等）会被忽略；controller 调 compute 时才把 `properties` 展平转发，因此顶层提交会看到 compute 返回 `422 {"loc":["body","image"],"msg":"Field required"}`。
- **为什么 qemu 必须带 `platform`**：GNS3 3.1 的 `QemuVM.__init__` 在 `qemu_path` 为空时执行 `self.platform = platform`，再拼 `qemu-system-{platform}` 去 PATH 查找；`platform` 缺失就会拼出 `qemu-system-None`，返回 `HTTP 409 {"message":"QEMU binary 'qemu-system-None' cannot be found on the system"}`。精简格式 JSON（如 `1-topo_data_64.json`）没有 qemu 属性，脚本现在默认补 `platform=x86_64`、`hda_disk_interface=ide`。
- **`--qemu-profile` 补全 RAM/CPU/网卡**：精简格式没有 `ram/cpus/adapter_type` 时 GNS3 会退回 256MB / 1 vCPU / e1000；用 `--qemu-profile <完整导出.json>` 可按磁盘镜像名（如 `huaweiusg6kv-5.1.7-2018.qcow2`）从参考导出带入 `ram=4096, cpus=2, adapter_type=virtio-net-pci, boot_priority=c` 等，`adapters` 与 `console_type` 仍以目标 JSON 为准。
- v3 模式若节点类型不受服务器支持（例如 `ethernet_switch`），会打印失败的节点名、HTTP 状态、响应体与请求体，并自动删除本次新建的半成品项目。

---

## 5. 脚本二：`restore_configs.py` 还原配置

### 5.1 它做了什么

1. **收集配置**：
   - 目录：递归查找 `.cfg`（忽略隐藏目录和 `__MACOSX`）；如果目录里没有任何 `.cfg`，自动按回显数据（`display current-configuration`）解析；
   - ZIP：自动忽略路径前缀，只用文件名匹配（回显数据请先解压为目录）；
   - 单个 `.cfg`，或单个回显文本 / JSON 回显文件；
   - 同名配置冲突会直接报错，避免不确定用哪份；截断的回显默认跳过，可用 `--allow-truncated-echo` 保留。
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

> 配置接口按 `Basic → Bearer → 匿名` 自动尝试，并同时尝试 `--app-port` 与 `--api-port`，所以端口或鉴权方式有偏差时一般能自动适配；如果所有认证方式都返回 401/403，会明确提示检查 `--username/--password`。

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

# 直接上传某个故障场景（整套 cfg 目录或 zip）
python restore_configs.py --configs done_zipz_new/network_bank22_question_10_full_configuration \
    --project-name <对应的bank22项目> --start

# 配置源是回显目录（replay 结构或扁平 <设备>.txt），自动解析为 cfg 后导入
python restore_configs.py --configs net_22nodes/replay \
    --project-name restored_topo_data_replaced1 --start
```

### 5.3 参数说明

| 参数 | 默认 | 说明 |
|---|---|---|
| `--configs` | 必填 | 配置来源：目录（递归找 `.cfg`，没有 `.cfg` 时按回显解析）/ ZIP（`.cfg`）/ 单个 `.cfg` 或回显文件 |
| `--project-name` | — | 目标项目名称（与 `--project-id` 二选一，必填其一） |
| `--project-id` | — | 目标项目 UUID |
| `--host` | `10.139.194.174`（或环境变量 `GNS3_HOST`） | GNS3 服务器地址 |
| `--api-port` | `3080` | API 端口 |
| `--app-port` | 不启用（默认不访问 8000） | 仅服务器存在 `/application` 自定义配置后端时指定 |
| `--username` / `--password` | `admin` / `admin`（可取自环境变量 `GNS3_USERNAME` / `GNS3_PASSWORD`） | v3 登录与配置接口认证凭证，上传配置与查询进度都会携带 |
| `--start` | 关 | 目标节点未启动时自动启动并等待 `started` |
| `--start-timeout` | `600` | 等待节点启动的超时秒数 |
| `--pre-import-wait` | `10` | 节点全部 `started` 后、开始导入前额外等待的秒数（让设备控制台/服务就绪） |
| `--timeout` | `600` | 单次导入进度轮询超时秒数 |
| `--interval` | `2` | 进度轮询间隔秒数 |
| `--retries` | `3` | 上传失败或 `progress=-1` 时的最大尝试次数 |
| `--strict` | 关 | 存在项目中没有对应节点的多余 cfg 时报错退出 |
| `--require-all` | 关 | 存在没有对应 cfg 的项目节点时报错退出 |
| `--save-zip` | 无 | 把最终上传的扁平 ZIP 另存到指定路径 |
| `--allow-truncated-echo` | 关 | 回显数据没有 `return` 结尾（可能被截断）时仍保留；默认跳过并告警 |
| `--dry-run` | 关 | 读取项目节点并展示匹配/状态，不启动、不上传 |

### 5.4 配置还原的注意事项

- **节点必须先处于 `started`**：`--dry-run` 只报告状态；正式运行不带 `--start` 且节点未启动时会以退出码 3 结束。
- **设备刚启动时可能还没准备好**：防火墙/路由器类设备启动后 CLI 需要时间，若导入偶发失败，可增大 `--pre-import-wait`（例如 20~30 秒）或 `--retries`。
- **cfg 文件名必须与节点名一致**：`PE2.cfg` 只能匹配节点 `PE2`；带空格、大小写不同都不行。
- **回显数据优先用 `.cfg`**：同一目录里只要存在 `.cfg`，脚本就会忽略回显文件；回显中缺少 `return` 结尾会被判定为截断并跳过（例如工作区 `net_22nodes/replay` 中 `Aegis-Node-01`、`Aegis-Prime-01`、`Aegis-Prime-02` 三份回显约 163/4512/4530 行且无 `return`，默认只得到 19 个有效配置），不建议用 `--allow-truncated-echo` 强行上传不完整配置。
- **导入后的设备配置以 GNS3 导入接口行为为准**：脚本只负责上传并等待进度；失败设备会打印 `error_msg`，可结合 GNS3 界面确认。

---

## 6. 不同故障场景配置切换与回显数据

### 6.1 核心思路

拓扑只还原一次，故障切换只换配置：

1. `restore_topology.py` 建好项目并启动节点（节点名固定，如 `PE2`、`Hermes-Prime-01`）；
2. 对每个故障场景（题号 Q1、Q2……），准备“每台设备一份完整配置”的 `.cfg` 集合或回显数据；
3. 通过配置导入接口把该场景的配置打包上传；导入接口按文件名匹配节点，配置内容就是该故障情况下的完整运行配置；
4. 切换下一题时，如果担心故障配置互相残留，可先用**基线配置**重置，再导入下一题配置。

> 配置内容不同不影响节点名匹配；不同场景必须使用同一套拓扑的同一批设备名。比如 `done_zipz_new/network_bank22_question_*` 里的设备名是 `BoardLeaf1/FW1/...`，不能直接用于 `topo_data_replaced1.json` 还原出的 `Aegis-*/Hermes-*` 项目。

### 6.2 回显数据 → cfg：`echo_to_configs.py`

当手里只有设备回显（`display current-configuration` 的输出）时，先用它转成标准 `.cfg`，便于检查、留档和复用：

```bash
# replay 结构目录：net_22nodes/replay/<设备>/display_current-configuration.txt
python echo_to_configs.py net_22nodes/replay --output converted_cfgs --zip converted_cfgs.zip

# 扁平目录：converted_cfgs 下每个 <设备名>.cfg 即对应节点
# 再用原有脚本导入
python restore_configs.py --configs converted_cfgs \
    --project-name restored_topo_data_replaced1 --start
```

也可以跳过转换，直接把回显目录交给 `restore_configs.py` 或 `restore_fault_configs.py`，内部会调用同一套解析逻辑：

```bash
python restore_configs.py --configs net_22nodes/replay \
    --project-name restored_topo_data_replaced1 --start
```

支持的回显布局：

| 布局 | 示例 | 设备名来源 |
|---|---|---|
| replay 结构目录 | `replay/Aegis-Prime-01/display_current-configuration.txt` | 子目录名 |
| 扁平回显目录 | `echoes/Aegis-Prime-01.txt`、`echoes/Aegis-Prime-01_display_current-configuration.txt` | 文件名前缀 |
| 单个回显文件 | `echoes/Aegis-Prime-01.txt` 或 `.../Aegis-Prime-01/display_current-configuration.txt` | 文件名 / 父目录 / 配置里的 `sysname` |
| JSON 回显目录/文件 | 每个 JSON：`{"device_name": "Aegis-Prime-01", "commands": {"display current-configuration": "..."}}` | `device_name`（缺省用文件名） |

清理规则：去掉 `display current-configuration` 命令回显、`<设备>`/`[设备]` 提示符、时间戳、`---- More ----` 分页残留、ANSI/退格控制字符和空行；从最后一个 `return` 截断并校验完整性；`sysname`/`hostname` 与设备名不一致时告警。

- 没有 `return` 结尾 → 认为回显被截断：`echo_to_configs.py` 默认跳过并退出码 2；`restore_configs.py` 默认跳过并告警，可加 `--allow-truncated-echo` 强制保留。
- 转换只做文本清洗，不会补全缺失配置；回显本身就是全量配置时才能完整还原。

### 6.3 单个故障场景上传

`restore_configs.py` 本身就能上传任意一套场景配置，适用于手动逐题验证：

```bash
# 先预检某题的匹配情况（只读）
python restore_configs.py \
    --configs done_zipz_new/network_bank22_question_10_full_configuration \
    --project-name <对应的bank22项目> --dry-run

# 正式上传该题配置
python restore_configs.py \
    --configs done_zipz_new/network_bank22_question_10_full_configuration \
    --project-name <对应的bank22项目> --start

# 场景是 zip 也可以（设备名仍须与项目节点一致）
python restore_configs.py \
    --configs done_zipz_new/network_3_question_100_full_config.zip \
    --project-name <对应的network_3项目> --start
```

### 6.4 批量切换：`restore_fault_configs.py`

适用于多题（多个故障场景）连续应用到同一个项目：

```bash
# 1) 预检：发现场景并检查每个场景的节点匹配，不启动/不上传
python restore_fault_configs.py --project-name restored_bank22 \
    --scenarios-dir fi_output --dry-run

# 2) 逐题应用：每题前先导入基线配置重置，每题导入后等待 60 秒收敛
python restore_fault_configs.py --project-name restored_bank22 \
    --scenarios-dir fi_output \
    --baseline net_22nodes/config_files --start --settle-wait 60

# 3) 自动发现 done_zipz_new 时，目录里同时有 bank22 与 network_3 两套题，
#    用 --only 精确过滤（精确匹配优先，其次子串）：只处理 bank22
python restore_fault_configs.py --project-name <bank22项目> \
    --scenarios-dir done_zipz_new --only bank22 \
    --baseline <bank22基准cfg> --start --settle-wait 60

# 4) 显式指定场景与顺序（NAME=PATH，可重复；PATH 可为目录/zip/回显目录）
python restore_fault_configs.py --project-name restored_bank22 \
    --scenario Q1=fi_output/Q1 --scenario Q2=fi_output/Q2 \
    --baseline net_22nodes/config_files --start

# 5) 场景本身就是回显目录（先自动解析为 cfg 再导入）
python restore_fault_configs.py --project-name restored_bank22 \
    --scenarios-dir echoes_by_question --start
```

执行流程（每个场景）：

1. 收集该场景配置（`.cfg` 目录 / zip / 回显目录）并按节点名匹配；
2. 未启动节点处理：不加 `--start` 且节点未启动则报错退出（退出码 3）；加 `--start` 自动启动并等待 `started`；
3. 若指定 `--baseline`：先导入基线配置并轮询到 `progress=100`；
4. 导入该场景配置并轮询进度/重试，打印导入明细；
5. 若 `--settle-wait > 0`：等待指定秒数让协议/业务收敛，再进入下一场景；
6. 默认某个场景失败会立即停止，`--keep-going` 则继续处理后续场景并汇总失败。

参数说明：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--scenario NAME=PATH` | 可重复 | 显式指定场景，顺序即处理顺序；PATH 支持目录 / `.cfg` zip / 回显目录 |
| `--scenarios-dir DIR` | — | 自动发现 DIR 下每个子目录/zip 作为场景（自然排序：Q1、Q2、Q3…Q10）；目录本身就是单个场景也可以 |
| `--only a,b` | 全部 | 只处理名称匹配的场景；精确匹配优先，无同名时按子串匹配（如 `bank22`） |
| `--project-name` / `--project-id` | 必填其一 | 目标 GNS3 项目 |
| `--baseline PATH` | 无 | 基线配置来源；每个场景导入前先导入它重置设备，避免故障配置残留 |
| `--start` | 关 | 节点未启动时自动启动并等待 `started` |
| `--pre-import-wait` | `10` | 首次启动节点后、开始导入前等待的秒数 |
| `--settle-wait` | `0` | 每次场景配置导入完成后的额外等待秒数（协议/业务收敛；可按题目规模设 30~120） |
| `--start-timeout` / `--timeout` / `--interval` / `--retries` | `600` / `600` / `2` / `3` | 启动超时；单次导入轮询超时；轮询间隔；导入失败重试次数 |
| `--allow-truncated-echo` | 关 | 回显被截断时仍保留（默认跳过） |
| `--dry-run` | 关 | 只检查场景发现与节点匹配，不启动、不上传 |
| `--keep-going` | 关 | 单个场景失败后继续处理后续场景 |
| `--host` / `--api-port` / `--app-port` / `--username` / `--password` | 同其他脚本 | 服务器地址、端口与认证凭证（密码可来自 `GNS3_USERNAME` / `GNS3_PASSWORD`） |

> 建议的故障切换顺序：`restore_topology.py` 还原并启动 → 导入基线配置作为初始状态 → 需要切到某题时导入该题配置 → 等待协议收敛（`--settle-wait`，参考原验证流程的 120 秒）→ 做验证/ping → 下一题先重置基线再导入。`restore_fault_configs.py` 的 `--baseline` 已内置“重置 + 导入场景”两步。

---

## 7. 完整实战示例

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

## 8. 常见问题排查

| 现象 | 可能原因 | 处理方式 |
|---|---|---|
| `请求失败: <urlopen error ...>` / 连接超时 | 地址不对、端口不通、服务器未启动 | 确认 `--host`/`--api-port`/`--app-port`；先用浏览器或 `curl` 测 `http://host:3080/v3/status` |
| `GNS3 登录失败: 用户名或密码错误 (HTTP 401/403)` | 服务器开启了认证，但用户名/密码不对 | 用 `--username/--password` 传入正确账号，或设置环境变量 `GNS3_USERNAME` / `GNS3_PASSWORD`；脚本会立即退出（退出码 1） |
| `v3 接口认证失败(401)` / `v3 接口无权限(403)` | 凭证无权限或被拒绝 | 确认账号可访问 GNS3 API；`403` 说明认证已通过但账号权限不足 |
| `HTTP 409 QEMU binary 'qemu-system-None' cannot be found on the system` | 精简格式 JSON 的 qemu 节点没有 `properties.platform`（也没有 `qemu_path`），计算 `qemu-system-{platform}` 时拼出 `qemu-system-None` | 当前脚本已默认补 `platform=x86_64`、`hda_disk_interface=ide`，确认用的是最新版 `restore_topology.py`；若仍报 QEMU 相关错误，检查服务器是否安装 `qemu-system-x86_64`，以及镜像是否已导入 |
| `无法访问接口 POST /emulation/projects: ... 8000 ... WinError 10061 由于目标计算机积极拒绝` | 旧版脚本默认探测 8000 上的自定义后端，而服务器只有 3080 v3 API | 当前脚本默认只访问 `--api-port 3080`，不再尝试 8000；`auto` 会自动回退标准 v3（`/v3/projects` + `/nodes` + `/links`）。旧平台才需要显式 `--app-port 8000 --api-mode emulation` |
| 想看服务器到底有没有 `/emulation` 后端 | 无法从连接报错判断 | 运行 `python restore_topology.py --probe`：只探测 `--api-port`（默认 3080），打印是否监听、`/v3/projects` 状态、`/emulation/projects` 的 HTTP 状态与结论 |
| `v3 创建节点失败（i/N 节点名）: HTTP 4xx ... 请求体: {...}` | v3 服务器不认该节点类型/镜像/字段（如镜像未导入、节点类型不受支持） | 看报错里的请求体与响应体；先在 GNS3 界面确认镜像已导入。`HTTP 422 ... Field required ... image` 已修复：脚本现在把 docker/qemu 专属字段放进 `properties`（见 4.6）；失败时脚本会自动清理本次新建项目 |
| 精简格式 JSON qemu 启动后内存不足/启动失败 | JSON 无 `ram/cpus`，GNS3 默认仅 256MB / 1 vCPU / e1000 | 加 `--qemu-profile <完整导出.json>` 按镜像补全 `ram/cpus/adapter_type`（例如从 `2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json` 带入 4096MB / 2 vCPU / virtio-net-pci） |
| `自定义部署后端不可用 ... 可改用 --api-mode v3` | 用了 `--api-mode emulation`，但服务器没有 `/emulation/projects` | 去掉 `--api-mode emulation` 改用默认 `auto` 或显式 `--api-mode v3`；必要时先 `--probe` 确认 |
| `无法访问接口 ... 认证失败 HTTP 401（已尝试 ...）` | `/emulation` 或 `/application` 接口不接受当前认证方式或密码错误 | 确认 `--username/--password` 正确；脚本已自动尝试 Bearer、Basic、匿名三种方式；错误信息现在会列出每个端口/认证方式的尝试结果 |
| `无法连接 GNS3 服务器: 登录请求失败` | 服务器地址/端口不可达或未启动 | 检查 `--host`、`--api-port` 与网络连通性 |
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
| `配置接口请求失败 ... HTTP 404/405` | 服务器没有 `/application/*` 自定义后端（纯 v3 GNS3 服务器即如此，`10.139.194.174` 即属于此类） | 自定义配置导入接口只有旧平台才有（当时用 `--app-port 8000`）；纯 v3 服务器需要另找该服务器支持的配置导入方式（例如 GNS3 界面或直接写节点配置） |
| 默认服务器不是你的环境 | 默认 `10.139.194.174:3080`（不访问 8000） | 显式传 `--host`、`--api-port`，旧平台再加 `--app-port 8000` |
| `回显中未找到 return 结尾（可能被截断），已跳过` | 回显采集不完整（如终端缓冲截断、只抓了半截） | 重新采集完整 `display current-configuration` 回显；有完整 `.cfg` 时优先用 `.cfg`；`--allow-incomplete`/`--allow-truncated-echo` 仅用于排障验证 |
| `配置中的设备名(X)与文件名/目录(Y)不一致` | 回显里的 `sysname/hostname` 与 GNS3 节点名不同 | 核对回显是否放到了正确的设备目录；脚本按目录/文件名匹配节点，必要时重命名文件或目录 |
| 回显解析后匹配数量少于项目节点 | 部分回显被跳过或缺少设备 | 用 `--dry-run` 查看跳过原因与缺失节点列表；补齐回显或改用完整 `.cfg` 配置集 |
| `--only Q1,Q2` 只命中 Q1/Q2 却多出 Q10 | 旧版按子串匹配会出现 `Q1` 命中 `Q10` | 当前版本已是“精确匹配优先，无同名时子串匹配”；升级到当前脚本 |
| 批量切换时某题失败后后续题没有执行 | 默认遇到失败即停止 | 修复该题配置，或加 `--keep-going` 继续执行其余场景并在结尾汇总失败项 |
| 不同故障场景配置上传后设备名全部不匹配 | 场景配置属于另一套拓扑（如 bank22 的 BoardLeaf1/FW1 与 22 节点 Aegis/Hermes 不同名） | 用 `--dry-run` 核对设备名集合；场景配置必须与已还原项目的节点名一一对应 |
| 切换故障后残留上一题配置 | 某些配置差异需要先恢复正常基线再导入下一题 | 使用 `--baseline`（`restore_fault_configs.py`），或在每题前先 `restore_configs.py --configs <基线>` 重置 |

---

## 9. 退出码与文件清单

### 退出码

`restore_topology.py`：

| 退出码 | 含义 |
|---|---|
| `0` | 成功（校验通过、部署完成；如指定 `--start` 则节点全部启动）；`--probe` 时表示探测完成（含“只有标准 v3 API”的结论） |
| `1` | JSON 校验失败、项目重名（未加 `--reuse-existing`）、项目非空、部署失败、`--api-mode emulation` 后端不可用；`--probe` 时表示 3080 连不上或 v3 也不可用 |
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

`echo_to_configs.py`：

| 退出码 | 含义 |
|---|---|
| `0` | 全部回显解析成功并写出（`--dry-run` 时为全部可解析） |
| `1` | 参数/读取失败，或没有任何可用配置 |
| `2` | 部分回显被跳过（如被截断），其余已写出/可解析 |
| `130` | 用户 Ctrl+C 中断 |

`restore_fault_configs.py`：

| 退出码 | 含义 |
|---|---|
| `0` | 全部场景配置导入完成 |
| `1` | 参数/场景发现/配置收集/登录/项目错误，或 dry-run 存在无匹配/未检查场景 |
| `2` | 至少一个场景失败（配置读取、无匹配、基线导入或场景导入失败） |
| `3` | 目标节点未启动（未加 `--start`）或启动等待失败 |
| `130` | 用户 Ctrl+C 中断 |

### 相关文件

| 文件 | 作用 |
|---|---|
| `restore_topology.py` | 拓扑 JSON → GNS3 项目（节点/链路/校验/启动） |
| `restore_configs.py` | `.cfg`/回显配置 → GNS3 对应节点（匹配/打包/导入/进度） |
| `echo_to_configs.py` | 回显数据（`display current-configuration`）→ 标准 `.cfg` / 扁平 ZIP |
| `restore_fault_configs.py` | 多个故障场景（cfg/zip/回显）在同一项目上批量切换，支持基线重置 |
| `gns3_tools.py` | 原始导出工具（提取节点、链路、端口名，生成拓扑 JSON） |
| `topo_data_replaced1.json` | 精简格式拓扑示例（22 节点 / 34 链路） |
| `1-topo_data_64.json` | 精简格式拓扑（65 节点：58 docker + 7 qemu，95 链路；qemu 无 properties，需脚本补 `platform`，可配 `--qemu-profile`） |
| `2-CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | GNS3 原始项目导出格式（47 节点：39 docker + 8 qemu，59 链路，含完整 properties；也可作 `--qemu-profile` 参考） |
| `CampusNetwork(Hub-spoke)-for-GSMA_topology.json` | 与 `2-...` 内容相同的另一份副本 |
| `net_22nodes/config_files/` | 22 节点对应的 `.cfg` 基准配置示例（22 个） |
| `net_22nodes/config_files.zip` | 带子目录前缀的 ZIP 示例（脚本会自动摊平） |
| `net_22nodes/replay/` | 回显数据示例（replay 结构；其中 3 个 Aegis 回显截断，默认解析出 19 个） |
| `done_zipz_new/network_bank22_question_*_full_configuration/` | 按题目划分的 bank22 故障配置（22 设备，设备名 BoardLeaf1/FW1/...，对应其自身拓扑） |
| `done_zipz_new/network_3_question_*_full_config.zip` | 按题目划分的 network_3 故障配置（32 设备，设备名 Big-Data-Zone1-...，对应其自身拓扑） |

> 安全提醒：`--username/--password` 通过命令行明文传入，会留在终端历史记录中；建议在受控环境使用最小权限账号，并在共享终端执行后清理命令历史。
