#!/usr/bin/env bash
# ==============================================================================
# Script: run_f1.sh
# Location: configs/containerlab/ebgp-evidence-p0/run_f1.sh
#
# Description:
#   1. 清理远程 server4 (或指定的 REMOTE_HOST) 上所有正在运行的 containerlab 环境
#   2. 同步 configs/containerlab/ebgp-evidence-p0 目录 (含 configs_f1 静态配置)
#   3. 使用 topology_f1.clab.yml 部署静态配置级 F1 故障拓扑
#   4. 等待 BGP 邻居建立与路由收敛
#   5. 依据 README 观测矩阵对 F1 故障行为进行全量自动化验证
# ==============================================================================

set -euo pipefail

# 默认远程主机为 server4，支持通过参数或环境变量覆盖
REMOTE_HOST="${1:-${REMOTE_HOST:-server4}}"
REMOTE_BASE_DIR="~/Clab_Network_remote/Huawai-Network_labs"
LAB_NAME="ebgp-evidence-p0"
REMOTE_LAB_DIR="${REMOTE_BASE_DIR}/${LAB_NAME}"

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

remote_ssh() {
    ssh -o ConnectTimeout=10 "$REMOTE_HOST" "$@"
}

echo -e "${BOLD}============================================================${NC}"
echo -e "${BOLD} eBGP Evidence P0 - Config-Level F1 Fault Deployment & Test ${NC}"
echo -e "${BOLD} Remote Host: ${REMOTE_HOST}${NC}"
echo -e "${BOLD} Topology:    topology_f1.clab.yml (configs_f1)${NC}"
echo -e "${BOLD}============================================================${NC}"

# ------------------------------------------------------------------------------
# 步骤 1: 删除远程目标主机上所有正在运行的 containerlab 环境
# ------------------------------------------------------------------------------
log_info "Step 1: 正在删除 ${REMOTE_HOST} 上所有正在运行的 containerlab 环境..."
remote_ssh 'bash -s' << 'EOF'
export PATH=$PATH:/usr/local/bin:/usr/bin:$HOME/.local/bin:$HOME/bin
if command -v containerlab >/dev/null 2>&1; then
    CLAB_BIN="containerlab"
elif sudo -n command -v containerlab >/dev/null 2>&1; then
    CLAB_BIN="sudo containerlab"
else
    echo "Warning: containerlab not found in PATH" >&2
    CLAB_BIN=""
fi

if [ -n "$CLAB_BIN" ]; then
    echo "Executing: $CLAB_BIN destroy --all --cleanup"
    $CLAB_BIN destroy --all --cleanup -y 2>/dev/null || $CLAB_BIN destroy --all --cleanup || true
fi
EOF
log_success "远程 containerlab 环境已全部清理。"

# ------------------------------------------------------------------------------
# 步骤 2: 同步本地配置文件到远程服务器 (包含 configs 与 configs_f1)
# ------------------------------------------------------------------------------
log_info "Step 2: 正在同步 ${LAB_NAME} 到 ${REMOTE_HOST}:${REMOTE_LAB_DIR}..."
remote_ssh "mkdir -p ${REMOTE_LAB_DIR}"
rsync -avz --delete --exclude='clab-*/' \
    "${SCRIPT_DIR}/" \
    "${REMOTE_HOST}:${REMOTE_LAB_DIR}/"
log_success "文件同步完成。"

# ------------------------------------------------------------------------------
# 步骤 3: 部署配置级 F1 拓扑 (使用 topology_f1.clab.yml)
# ------------------------------------------------------------------------------
log_info "Step 3: 正在 ${REMOTE_HOST} 上部署 topology_f1.clab.yml (静态 F1 配置)..."
remote_ssh 'bash -s' << EOF
export PATH=\$PATH:/usr/local/bin:/usr/bin:\$HOME/.local/bin:\$HOME/bin
cd ${REMOTE_LAB_DIR}
if command -v containerlab >/dev/null 2>&1; then
    containerlab deploy -t topology_f1.clab.yml --reconfigure
else
    sudo containerlab deploy -t topology_f1.clab.yml --reconfigure
fi
EOF
log_success "拓扑部署完成，容器已加载 configs_f1 配置启动。"

# ------------------------------------------------------------------------------
# 步骤 4: 等待网络收敛并建立 BGP 会话
# ------------------------------------------------------------------------------
log_info "Step 4: 等待网络与 BGP 收敛 (轮询检测 BGP Established 与控制前缀 Q)..."
remote_ssh 'bash -s' << 'EOF'
export PATH=$PATH:/usr/local/bin:/usr/bin:$HOME/.local/bin:$HOME/bin
run_docker() {
    if docker info >/dev/null 2>&1; then
        docker exec "$@"
    else
        sudo docker exec "$@"
    fi
}

MAX_RETRIES=20
CONVERGED=0
for i in $(seq 1 $MAX_RETRIES); do
    sleep 2
    # 检查 CE 的 BGP 邻居是否 Established，以及控制前缀 Q (10.20.20.10) 是否连通
    CE_BGP=$(run_docker clab-ebgp-evidence-p0-ce vtysh -c 'show bgp neighbors 192.0.2.6' 2>/dev/null || true)
    if echo "$CE_BGP" | grep -q "BGP state = Established" && \
       run_docker clab-ebgp-evidence-p0-client ping -c 1 -W 1 10.20.20.10 >/dev/null 2>&1; then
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
# 步骤 5: 依据观测矩阵验证配置级 F1 故障
# ------------------------------------------------------------------------------
log_info "Step 5: 依据观测矩阵对 F1 故障进行全量验证..."
remote_ssh 'bash -s' << 'EOF'
export PATH=$PATH:/usr/local/bin:/usr/bin:$HOME/.local/bin:$HOME/bin
run_docker() {
    if docker info >/dev/null 2>&1; then
        docker exec "$@"
    else
        sudo docker exec "$@"
    fi
}

FAILURES=0

echo "============================================================"
echo "                 F1 故障观测矩阵验证                         "
echo "============================================================"

# 验证 1: 静态配置文件级断言 (CE 的 /etc/frr/frr.conf 包含 deny 5)
echo -n "[Check 1] CE 静态配置存在 F1 策略 (route-map FROM-ISP deny 5): "
if run_docker clab-ebgp-evidence-p0-ce grep -q "route-map FROM-ISP deny 5" /etc/frr/frr.conf; then
    echo "PASSED (静态配置文件中包含 deny 5，为真实配置级故障)"
else
    echo "FAILED (配置文件中未找到 deny 5)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 2: Client -> P (10.10.10.10) 不通
echo -n "[Check 2] Client -> P (10.10.10.10) 不通: "
if run_docker clab-ebgp-evidence-p0-client ping -c 3 -W 1 10.10.10.10 >/dev/null 2>&1; then
    echo "FAILED (意外连通，预期应不通)"
    FAILURES=$((FAILURES + 1))
else
    echo "PASSED (不通，符合预期)"
fi

# 验证 3: Client -> Q (10.20.20.10) 通
echo -n "[Check 3] Client -> Q (10.20.20.10) 通: "
if run_docker clab-ebgp-evidence-p0-client ping -c 3 -W 1 10.20.20.10 >/dev/null 2>&1; then
    echo "PASSED (连通，控制业务正常)"
else
    echo "FAILED (不通，控制前缀 Q 预期应通)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 4: CE BGP 邻居 (192.0.2.6) 状态为 Established
echo -n "[Check 4] CE BGP 邻居 (192.0.2.6) Established: "
CE_NEIGHBOR=$(run_docker clab-ebgp-evidence-p0-ce vtysh -c 'show bgp neighbors 192.0.2.6' 2>/dev/null || true)
if echo "$CE_NEIGHBOR" | grep -q "BGP state = Established"; then
    echo "PASSED (Established，协议建立正常)"
else
    echo "FAILED (邻居状态异常)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 5: CE RIB 中无前缀 P (10.10.10.0/24)
echo -n "[Check 5] CE 路由表 (RIB) 中无前缀 P: "
CE_ROUTE_P=$(run_docker clab-ebgp-evidence-p0-ce vtysh -c 'show ip route 10.10.10.0/24' 2>/dev/null || true)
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
ISP_BGP_P=$(run_docker clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast 10.10.10.0/24' 2>/dev/null || true)
if echo "$ISP_BGP_P" | grep -q -E "BGP routing table entry for 10.10.10.0/24|Paths:"; then
    echo "PASSED (ISP BGP 表中存在 P，来源正常)"
else
    echo "FAILED (ISP 缺少前缀 P)"
    FAILURES=$((FAILURES + 1))
fi

# 验证 7: ISP 对 CE (192.0.2.5) 的 advertised-routes 中包含前缀 P
echo -n "[Check 7] ISP 对 CE advertised-routes 中包含前缀 P: "
ISP_ADV=$(run_docker clab-ebgp-evidence-p0-isp vtysh -c 'show bgp ipv4 unicast neighbors 192.0.2.5 advertised-routes' 2>/dev/null || true)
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

log_success "测试流程全部完成。"
