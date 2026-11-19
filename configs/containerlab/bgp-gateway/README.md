# Containerlab BGP Gateway 实验

本目录仅用于 Gateway P0 实机验收。退役时先清理已部署的拓扑，再删除本目录及对应的冒烟入口。删除会使本实验的部署和复现命令失效。回归样本和实测引用的保留条件见 [实验文件退役说明](../../../docs/NETWORK_GATEWAY.md#p0-实验文件退役)。

三个 FRR 节点以 eBGP 串联。

```text
R1 (AS65001) ── 192.0.2.0/30 ── R2 (AS65002) ── 192.0.2.4/30 ── R3 (AS65003)
```

R1 使用静态 Null0 路由起源 P1（`10.10.1.0/24`）和控制前缀（`10.20.1.0/24`）。R2 向 R3 应用 `TO-R3 out`。两份 R2 启动配置的唯一差别是 `TO-R3` 序号 10 对 P1 的动作。正常态为 `permit`，过滤态为 `deny`。序号 20 始终允许控制前缀。拓扑各用独立实验名，FRR 配置以只读 bind mount 加载。

## 远程部署和验收

在仓库根目录执行。现有 `rclab` 将拓扑同步到 `server4` 并调用远端 Containerlab。验收客户端通过 Docker 原生 SSH endpoint 执行 Gateway 的只读操作。

```bash
rclab deploy -t bgp-gateway/golden.clab.yml
uv run --no-sync python -m anthill.entrypoints.gateway_smoke --scenario golden --docker-ssh server4

rclab deploy -t bgp-gateway/filtered.clab.yml
uv run --no-sync python -m anthill.entrypoints.gateway_smoke --scenario filtered --docker-ssh server4
```

本地 Linux 上可用 `containerlab deploy -t configs/containerlab/bgp-gateway/golden.clab.yml` 或对应的 `filtered.clab.yml` 部署。验收命令省略 `--docker-ssh` 即使用本地 Docker Unix socket。

冒烟客户端通过 Gateway 发现 R1、R2、R3，然后轮询 R2 的两个邻居、R2 的 P1、R3 的 P1 和控制前缀。连续两轮满足对应场景的预期后，验证配置片段、单邻居读取、Routing RIB 和谓词接口，并重放、校验原始响应及 Span。默认收敛窗口为 60 秒。命令以退出码 1 报告验收失败，可用 `--db` 指定单 Case 的本地证据库。

`installation.clab.yml` 复用 golden 的 R1、R2 与 R3 会话配置，并在 R3 增加 P1 的静态 Null0 路由，用于验证 Loc-RIB 已选路但 Zebra 存在安装竞争的场景。通过 `rclab deploy -t bgp-gateway/installation.clab.yml` 部署。三个拓扑的 Verifier 实机验收见 [实时验证实测](../../../docs/LIVE_VERIFICATION_EVALUATION.md)。

## 清理

```bash
rclab destroy -t bgp-gateway/golden.clab.yml --cleanup
rclab destroy -t bgp-gateway/filtered.clab.yml --cleanup
rclab destroy -t bgp-gateway/installation.clab.yml --cleanup
```

本地实验用对应拓扑路径运行 `containerlab destroy -t ... --cleanup`。本地 SQLite 原始证据继续保存在 `.anthill/network-gateway/`。

架构、能力矩阵和实测记录见 [NetworkToolGateway P0](../../../docs/NETWORK_GATEWAY.md)。
