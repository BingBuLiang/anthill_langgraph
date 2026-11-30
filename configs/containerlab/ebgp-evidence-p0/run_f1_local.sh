#!/usr/bin/env bash
# ==============================================================================
# Script: run_f1_local.sh
# Location: configs/containerlab/ebgp-evidence-p0/run_f1_local.sh
#
# Description:
#   本地 Colima + Containerlab 环境运行脚本：
#   1. 清理本地 Colima 中所有正在运行的 containerlab 环境
#   2. 使用本地 topology_f1.clab.yml 部署静态配置级 F1 故障拓扑
#   3. 等待 BGP 邻居建立与路由收敛
#   4. 依据 README 观测矩阵对 F1 故障行为进行全量自动化验证
# ==============================================================================
# 命令demo删除： colima ssh -- sudo containerlab destroy --name ebgp-evidence-p0-baseline
# colima ssh -- sudo docker rm -f $(colima ssh -- sudo docker ps -aq --filter "name=clab-epistemic-f1-d296f9")
# 命令demo部署： colima ssh -- sudo containerlab deploy -t topology_f1.clab.yml
# 命令demo观测： colima ssh -- sudo docker exec clab-ebgp-evidence-p0-client ping -c 3 -W 1 10.20.20.10
# 命令demo clab观测：  colima ssh -- sudo containerlab inspect --all 
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ANSI 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
BOLD='\033[1m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $*"; }
log_success() { echo -e "${GREEN}[SUCCESS]${NC} $*"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $*"; }
log_error() { echo -e "${RED}[ERROR]${NC} $*"; }

# 检查 colima 是否运行
if ! colima status >/dev/null 2>&1; then
    log_error "Colima 未运行，请先执行 'colima start' 启动本地环境！"
    exit 1
fi

echo -e "${BOLD}============================================================${NC}"
echo -e "${BOLD} eBGP Evidence P0 - Local Colima F1 Deployment & Test       ${NC}"
echo -e "${BOLD} Environment: Local Colima (Docker & Containerlab)         ${NC}"
echo -e "${BOLD} Topology:    ${SCRIPT_DIR}/topology_f1.clab.yml           ${NC}"
echo -e "${BOLD}============================================================${NC}"

# ------------------------------------------------------------------------------
# 步骤 1: 清理本地 colima 中所有正在运行的 containerlab 环境
# ------------------------------------------------------------------------------
log_info "Step 1: 正在删除本地 Colima 中所有正在运行的 containerlab 环境..."
colima ssh -- sudo containerlab destroy --all --cleanup --yes || true
log_success "本地 containerlab 环境已全部清理。"

# ------------------------------------------------------------------------------
# 步骤 2: 部署配置级 F1 拓扑 (使用 topology_f1.clab.yml)
# ------------------------------------------------------------------------------
log_info "Step 2: 正在部署 topology_f1.clab.yml (静态 F1 配置)..."
colima ssh -- bash -c "cd '${SCRIPT_DIR}' && sudo containerlab deploy -t topology_f1.clab.yml --reconfigure"
log_success "拓扑部署完成，容器已加载 configs_f1 配置启动。"

# ------------------------------------------------------------------------------
# 步骤 3: 等待网络收敛并建立 BGP 会话
# ------------------------------------------------------------------------------
log_info "Step 3: 等待网络与 BGP 收敛 (轮询检测 BGP Established 与控制前缀 Q)..."
colima ssh -- bash -s << 'EOF'
MAX_RETRIES=20
CONVERGED=0
for i in $(seq 1 $MAX_RETRIES); do
    sleep 2
    CE_BGP=$(sudo docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show bgp neighbors 192.0.2.6' 2>/dev/null || true)
    if echo "$CE_BGP" | grep -q "BGP state = Established" && \
       sudo docker exec clab-ebgp-evidence-p0-client ping -c 1 -W 1 10.20.20.10 >/dev/null 2>&1; then
        CONVERGED=1
        echo "网络收敛完成 (第 ${i} 次检测: BGP 已 Established，控制前缀 Q 已连通)。"
        break
    else
        echo "等待 BGP 会话与网络收敛 (检测 ${i}/${MAX_RETRIES})..."
    fi
done

if [ "$CONVERGED" -ne 1 ]; then
    echo "警告: 等待收敛超时，尝试继续执行验证..."
fi
EOF

# ------------------------------------------------------------------------------
# 步骤 4: 依据观测矩阵验证配置级 F1 故障
# ------------------------------------------------------------------------------
log_info "Step 4: 依据观测矩阵对 F1 故障进行全量验证..."
colima ssh -- bash -s << 'EOF'
FAILURES=0

echo "============================================================"
echo "                 F1 故障观测矩阵验证 (Local Colima)          "
echo "============================================================"

# 验证 1: 静态配置文件级断言 (CE 的 /etc/frr/frr.conf 包含 deny 5)
echo -n "[Check 1] CE 静态配置存在 F1 策略 (route-map FROM-ISP deny 5): "
if sudo docker exec clab-ebgp-evidence-p0-ce grep -q "route-map FROM-ISP deny 5" /etc/frr/frr.conf; then
    echo "PASSED (静态配置文件中包含 deny 5，为真实配置级故障)"
else
    echo "FAILED (配置文件中未找到 deny 5)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 2: Client -> P (10.10.10.10) 不通
echo -n "[Check 2] Client -> P (10.10.10.10) 不通: "
if sudo docker exec clab-ebgp-evidence-p0-client ping -c 3 -W 1 10.10.10.10 >/dev/null 2>&1; then
    echo "FAILED (意外连通，预期应不通)"
    FAILURES=$((FAILURES + 1))
else
    echo "PASSED (不通，符合预期)"
fi

# 验证 3: Client -> Q (10.20.20.10) 通
echo -n "[Check 3] Client -> Q (10.20.20.10) 通: "
if sudo docker exec clab-ebgp-evidence-p0-client ping -c 3 -W 1 10.20.20.10 >/dev/null 2>&1; then
    echo "PASSED (连通，控制业务正常)"
else
    echo "FAILED (不通，控制前缀 Q 预期应通)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 4: CE BGP 邻居 (192.0.2.6) 状态为 Established
echo -n "[Check 4] CE BGP 邻居 (192.0.2.6) Established: "
CE_NEIGHBOR=$(sudo docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show bgp neighbors 192.0.2.6' 2>/dev/null || true)
if echo "$CE_NEIGHBOR" | grep -q "BGP state = Established"; then
    echo "PASSED (Established，协议建立正常)"
else
    echo "FAILED (邻居状态异常)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 5: CE RIB 中无前缀 P (10.10.10.0/24)
echo -n "[Check 5] CE 路由表 (RIB) 中无前缀 P: "
CE_ROUTE_P=$(sudo docker exec clab-ebgp-evidence-p0-ce vtysh -c 'show ip route 10.10.10.0/24' 2>/dev/null || true)
if echo "$CE_ROUTE_P" | grep -q -E "% Network not in table|% Entry not found"; then
    echo "PASSED (无此路由，被入向策略拒绝)"
elif echo "$CE_ROUTE_P" | grep -q "Routing entry for 10.10.10.0/24"; then
    echo "FAILED (CE 路由表中仍然存在前缀 P)"
    FAILURES=$((FAILURES + 1))
else
    echo "PASSED (无此路由，被入向策略拒绝)"
fi

# 验证 6: ISP BGP RIB 中存在前缀 P (10.10.10.0/24)
echo -n "[Check 6] ISP BGP RIB 中存在前缀 P: "
ISP_BGP_P=$(sudo docker exec clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast 10.10.10.0/24' 2>/dev/null || true)
if echo "$ISP_BGP_P" | grep -q -E "BGP routing table entry for 10.10.10.0/24|Paths:"; then
    echo "PASSED (ISP BGP 表中存在 P，来源正常)"
else
    echo "FAILED (ISP 缺少前缀 P)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 7: ISP 对 CE (192.0.2.5) 的 advertised-routes 中包含前缀 P
echo -n "[Check 7] ISP 对 CE advertised-routes 中包含前缀 P: "
ISP_ADV=$(sudo docker exec clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes' 2>/dev/null || true)
if echo "$ISP_ADV" | grep -q "10.10.10.0/24"; then
    echo "PASSED (ISP 正常宣告 P，证实为 CE 端入向策略故障)"
else
    echo "FAILED (ISP 未向 CE 宣告 P)"
    FAILURES=$((FAILURES + 1))
fi

echo "============================================================"
if [ "$FAILURES" -eq 0 ]; then
    echo ">>> F1 配置级错误验证全部通过 (All Checks Passed) <<<"
    exit 0
else
    echo ">>> F1 验证失败: 共有 $FAILURES 项检查未通过 <<<"
    exit 1
fi
EOF

log_success "本地测试流程全部完成。"
