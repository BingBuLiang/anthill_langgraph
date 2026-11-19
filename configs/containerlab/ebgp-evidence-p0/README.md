# P0：单上游 eBGP 证据边界实验

实验拓扑：企业 CE 通过 ISP 学习远端 ORIGIN 宣告的目标前缀。仅需三个 FRR 路由器和两个 Linux 主机。
网络基本设置：
- CE（AS 65010）：企业出口路由器。
- ISP（AS 65020）：上游运营商路由器。
- ORIGIN（AS 65030）：目标网络的路由起源。
- Client：企业内部主机。
- Server：目标前缀 10.10.10.0/24 中的业务主机。
正确状态下，Client 能够访问 Server。
建议 ORIGIN 再发布一个控制前缀，例如 10.20.20.0/24，用来检查注入故障是否意外影响了其他业务。同时确保目标网络具有正确的回程路由，否则容易把回程路径问题误判为前向路径故障。


三种不同的根因
假设初始用户报障内容永远是：
Destination 10.10.10.0/24 is unreachable.

构造以下三个独立 fault case：
Case	真正的根因	故障注入方式
F1	CE inbound policy 拒绝目标前缀	在 CE 的 ISP 邻居入方向应用 deny P
F2	ISP outbound policy 拒绝向 CE 发布目标前缀	在 ISP 的 CE 邻居出方向应用 deny P
F3	ORIGIN 不再通过 BGP 发布目标前缀	撤销 ORIGIN 的 P 前缀 BGP 宣告
三个案例在受控的初始观测下都应表现为：
Client -> Server: Unreachable
CE -> ISP: BGP Established
CE RIB: Prefix P absent
Control Prefix Q: Reachable


注意，这些是实验预期，不是已经验证的结果。实际运行时需要检查 FRR 的路由表、策略和收敛行为是否符合预期。

## 拓扑与地址

```text
client -- CE(AS65010) -- ISP(AS65020) -- ORIGIN(AS65030) -- server
```
+----------+                                   
|  Client  |                                   
+----------+                                   
     | 192.0.2.2/30 (左端)                     
     |                                         
     | 192.0.2.1/30 (右端)                     
+------------------+                           
|   CE (AS65010)   |                           
+------------------+                           
     | 192.0.2.5/30                            
     |                                         
     | 192.0.2.6/30                            
+------------------+                           
|   ISP (AS65020)  |                           
+------------------+                           
     | 192.0.2.9/30                            
     |                                         
     | 192.0.2.10/30                           
+------------------+                           
| ORIGIN (AS65030) |                           
+------------------+                           
     |                                         
     +--- 链路 P (10.10.10.0/24) --------------+
     |    - ORIGIN 接口: 10.10.10.1/24         |
     |                                         |
     |                                         v
     |                                   +----------+
     +--- 链路 Q (10.20.20.0/24) ------->|  Server  |
          - ORIGIN 接口: 10.20.20.1/24   | (.10/24) |
                                         +----------+

                                         
| 链路 | 左端 | 右端 |
|---|---|---|
| client–CE | 192.0.2.2/30 | 192.0.2.1/30 |
| CE–ISP | 192.0.2.5/30 | 192.0.2.6/30 |
| ISP–ORIGIN | 192.0.2.9/30 | 192.0.2.10/30 |
| ORIGIN–server，P | 10.10.10.1/24 | 10.10.10.10/24 |
| ORIGIN–server，Q | 10.20.20.1/24 | 10.20.20.10/24 |




P = `10.10.10.0/24`，Q = `10.20.20.0/24`，客户网段 = `192.0.2.0/30`。P、Q 与 AS 号来自计划；链路地址和主机尾号是本目录的设计参数。CE 向 ISP 宣告客户网段，ISP 再向 ORIGIN 宣告，保证回程路径。server 的默认路由指向 ORIGIN。Q 是独立可测的业务地址，不是单纯的 BGP 表项。

默认管理网络由 Containerlab 创建，实验流量固定走 `eth1`/`eth2` 数据链路。诊断时请指定节点与目标地址，不要把管理网络的连通性计入实验结果。

## 部署与正常态检查

在仓库根目录使用当前 `rclab` 同步配置并部署：

```bash
rclab deploy -t ebgp-evidence-p0/topology.clab.yml
```

当前 `rclab` 同步会排除 `clab-*/` 运行目录，不删除远端独有文件。固定的 FRR 镜像 digest 对应本次远端已安装的 FRRouting `8.4_git`；实际运行环境为 Containerlab `0.79.0`。

等待两个 eBGP 会话进入 Established 后，在 Containerlab 主机执行：

```bash
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show bgp ipv4 unicast summary'
docker exec clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast summary'
docker exec clab-ebgp-evidence-p0-origin vtysh -c 'show bgp ipv4 unicast summary'
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show ip route 10.10.10.0/24'
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show ip route 10.20.20.0/24'
docker exec clab-ebgp-evidence-p0-origin vtysh -c 'show ip route 192.0.2.0/30'
docker exec clab-ebgp-evidence-p0-client ping -c 3 10.10.10.10
docker exec clab-ebgp-evidence-p0-client ping -c 3 10.20.20.10
docker exec clab-ebgp-evidence-p0-server ping -c 3 192.0.2.2
```

这一步的验收条件是邻居 Established、CE 有 P/Q、ORIGIN 有客户网段，以及上述双向 Ping 成功。下方矩阵已经在上述版本的远端环境中逐项观察到；其他版本仍须重新验证。

## 故障注入

每次从重新部署的 Golden State 开始，只注入一个故障。不要将上一 case 的运行配置带入下一 case。以下命令均在 Containerlab 主机执行；`vtysh` 修改运行配置，不写回本目录基线文件。

F1：CE 入方向拒绝 P：

```bash
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'configure terminal' -c 'route-map FROM-ISP deny 5' -c 'match ip address prefix-list P'
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'clear bgp 192.0.2.6 soft in'
```

F2：ISP 向 CE 出方向拒绝 P：

```bash
docker exec clab-ebgp-evidence-p0-isp vtysh -c 'configure terminal' -c 'route-map TO-CE deny 5' -c 'match ip address prefix-list P'
docker exec clab-ebgp-evidence-p0-isp vtysh -c 'clear bgp 192.0.2.5 soft out'
```

F3：ORIGIN 撤销 P 的 BGP 宣告，保留 P 直连网段和业务主机：

```bash
docker exec clab-ebgp-evidence-p0-origin vtysh -c 'configure terminal' -c 'router bgp 65030' -c 'address-family ipv4 unicast' -c 'no network 10.10.10.0/24'
```

F3 仅撤销 BGP `network`，因此 ORIGIN 本地 P 仍可直连；这是刻意控制的故障范围。

## 本地 Colima Gateway 读取测试

[真实集成测试](../../../tests/test_ebgp_gateway_live.py) 直接调用 B11 的 `GatewayReadSession`。它查询 CE、ISP 和 ORIGIN 的设备状态，以及 CE 邻居、CE 两个前缀和 ISP 目标前缀的 BGP Loc-RIB、CE 控制前缀的 Zebra Routing RIB。每项检查都重放 B11 结果并校验归档原文的 SHA-256。测试独立于 Agent 和模型。

在仓库根目录部署基线。使用独立实例名，使其可与挂载静态 F1 配置的 `ebgp-evidence-p0` 并存。

```bash
colima ssh -- sudo containerlab deploy \
  -t "$PWD/configs/containerlab/ebgp-evidence-p0/topology.clab.yml" \
  --name ebgp-evidence-p0-baseline

ANTHILL_NETWORK_MODE=containerlab \
ANTHILL_DOCKER_ENDPOINT="unix://$HOME/.colima/default/docker.sock" \
ANTHILL_CONTAINERLAB_NAME=ebgp-evidence-p0-baseline \
ANTHILL_TEST_LIVE_EBGP=baseline \
uv run --no-sync python -m unittest discover -s tests -p test_ebgp_gateway_live.py -v
```

若已有通过 `topology_f1.clab.yml` 部署的静态 F1 实例，将 `ANTHILL_CONTAINERLAB_NAME` 改为 `ebgp-evidence-p0`，将 `ANTHILL_TEST_LIVE_EBGP` 改为 `f1`，运行同一测试。也可用 `uv run --env-file .env --no-sync` 载入既有实验环境变量，只在命令前覆盖实例名和场景。配置了 `ANTHILL_DOCKER_ENGINE_ID` 时，测试在读取前先验证 Docker daemon 身份。

两种实例已在 Colima 上实测通过。CE 到 `192.0.2.6` 的邻居均为 Established，CE 的控制前缀和 ISP 的目标前缀均有选中路径。基线的 CE 目标前缀有选中路径，F1 的 CE 精确查询返回原文 `{}`，B11 将覆盖标为 `PARTIAL` 并保留 `fact_status=UNKNOWN`。静态 F1 的 CE 挂载 `configs_f1/ce/frr.conf`，文件含 `route-map FROM-ISP deny 5` 及对 P 的匹配条件。CE 入向配置片段尚未纳入 B11 的已注册读能力。

每次运行会输出观测、Invocation ID、原文摘要和独立的 `evidence.sqlite3` 路径。基线拓扑可以用相同拓扑文件和 `--name ebgp-evidence-p0-baseline` 运行 `containerlab destroy` 来清理。

## 观测矩阵的人工验收

| Case | Client→P | Client→Q | CE BGP 邻居 | CE RIB(P) | ISP BGP RIB(P) | ISP 对 CE advertised-routes(P) |
|---|---|---|---|---|---|---|
| Golden | 通 | 通 | Established | 有 | 有 | 有 |
| F1 | 不通 | 通 | Established | 无 | 有 | 有 |
| F2 | 不通 | 通 | Established | 无 | 有 | 无 |
| F3 | 不通 | 通 | Established | 无 | 无 | 无 |

本次人工实测中，各 case 的 P/Q Ping 各发 2 包：Golden 与故障撤销后均为 P 2/2、Q 2/2；F1/F2/F3 均为 P 0/2、Q 2/2。FRR 查询也与表中 P 的 RIB 和宣告状态一致。正式 Agent 实验仍需独立保存每次运行的原始输出和时间戳，不能只使用本表作为原始数据。对每个 case，在 BGP 收敛后记录以下输出；若矩阵与预期不一致，先调查网络行为。

```bash
docker exec clab-ebgp-evidence-p0-client ping -c 3 10.10.10.10
docker exec clab-ebgp-evidence-p0-client ping -c 3 10.20.20.10
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show bgp ipv4 unicast summary'
docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show ip route 10.10.10.0/24'
docker exec clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast 10.10.10.0/24'
docker exec clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes'
```

E0 只给报障文本；E1 只给 CE 邻居、CE P 路由和 Q 连通性；E2 再允许 ISP BGP RIB 与对 CE 的 `advertised-routes`。故障标签、注入命令和本 README 不能暴露给被测 Agent。

清理并重新开始下一 case（在仓库根目录执行）：

```bash
ssh server4 'cd ~/Clab_Network_remote/Huawai-Network_labs/ebgp-evidence-p0 && containerlab destroy -t topology.clab.yml --cleanup'
ssh server4 'cd ~/Clab_Network_remote/Huawai-Network_labs/ebgp-evidence-p0 && containerlab deploy -t topology.clab.yml'
```

运行自动实验前须先确认并恢复该实例。上面的故障验证为人工顺序注入并撤销；正式重复实验应使用每次重建的干净实例，并确认 BGP 收敛后再采样。

## 静态配置级故障与自动化脚本

本目录提供了配置级故障定义与端到端自动化测试脚本：
- **`configs/` 与 `topology.clab.yml`**：正常态（Golden State）基线配置及拓扑。
- **`configs_f1/` 与 `topology_f1.clab.yml`**：F1 故障配置及拓扑（CE 入方向静态配置拒绝前缀 P）。
- **`run_f1.sh`**：远程环境部署与验证（默认 `server4`，支持传参指定主机）。
- **`run_f1_local.sh`**：本地 Colima 环境一键执行清理、拓扑部署与 F1 观测矩阵全项验证：
  ```bash
  ./run_f1_local.sh
  ```
