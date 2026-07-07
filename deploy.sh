#!/usr/bin/env bash
#
# 企业知识库平台 — 一键部署/启动脚本(Linux 服务器)
#
#   ./deploy.sh          检查依赖 → 装环境 → 准备工作区 → 启动(前台)
#   ./deploy.sh check    只做依赖/环境检查,不安装、不启动
#   ./deploy.sh setup    检查 + 建 venv + 装依赖 + 准备工作区(不启动,给 systemd 用)
#   ./deploy.sh start    只启动(假设已 setup)
#
# 配置走环境变量,或同目录的 .env(见 .env.example):
#   KB_WORKSPACE  工作区路径(默认 ./kb-workspace)
#   KB_HOST       监听地址(默认 0.0.0.0)
#   KB_PORT       端口(默认 8000)
#   KB_VENV       虚拟环境目录(默认 .venv);KB_NO_VENV=1 则不建 venv
#   ANTHROPIC_API_KEY / KB_SECRET  见 .env.example

set -euo pipefail

cd "$(cd "$(dirname "$0")" && pwd)"   # 切到脚本所在目录(项目根)

# --- 加载 .env(若存在)---
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi

# --- 默认配置 ---
KB_WORKSPACE="${KB_WORKSPACE:-$PWD/kb-workspace}"
KB_HOST="${KB_HOST:-0.0.0.0}"
KB_PORT="${KB_PORT:-8000}"
KB_VENV="${KB_VENV:-.venv}"
PYTHON="${PYTHON:-python3}"

ok()   { printf '  \033[32m[OK]\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '  \033[31m[ERR]\033[0m  %s\n' "$*" >&2; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

# --- 依赖检查 ---
check_deps() {
  step "依赖检查"
  local fail=0

  if command -v "$PYTHON" >/dev/null 2>&1; then
    local pv
    pv="$("$PYTHON" -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
    if "$PYTHON" -c 'import sys;sys.exit(0 if sys.version_info[:2]>=(3,10) else 1)'; then
      ok "Python $pv (>= 3.10)"
    else
      err "Python $pv 过低,需要 >= 3.10"; fail=1
    fi
  else
    err "未找到 $PYTHON,请先安装 Python >= 3.10"; fail=1
  fi

  if command -v git >/dev/null 2>&1; then
    ok "git $(git --version | awk '{print $3}')(版本引擎依赖,纯本地)"
  else
    err "未找到 git。git 是版本/diff/冻结的引擎,必须安装(apt install git / yum install git)"; fail=1
  fi

  if "$PYTHON" -m pip --version >/dev/null 2>&1; then
    ok "pip 可用"
  else
    err "未找到 pip(apt install python3-pip)"; fail=1
  fi

  # 已装环境的话,顺带检查关键包
  if "$PYTHON" -c 'import fastapi,uvicorn' >/dev/null 2>&1; then
    ok "fastapi + uvicorn 已安装"
  else
    warn "fastapi/uvicorn 尚未安装(setup 阶段会装)"
  fi
  if "$PYTHON" -c 'import anthropic' >/dev/null 2>&1; then ok "anthropic 已安装"; else warn "anthropic 未安装(AI 功能需要;setup 会装)"; fi

  if [ -n "${ANTHROPIC_API_KEY:-}" ]; then ok "ANTHROPIC_API_KEY 已设置(AI 功能可用)"; else warn "ANTHROPIC_API_KEY 未设置 → AI 功能关闭,其余功能正常"; fi

  if [ "$fail" -ne 0 ]; then err "依赖检查未通过,请先装好上面标红的项。"; exit 1; fi
  ok "依赖检查通过"
}

# --- venv + 安装 ---
ACTIVATE=""
ensure_venv() {
  if [ "${KB_NO_VENV:-0}" = "1" ]; then
    warn "KB_NO_VENV=1,使用当前 Python,不建虚拟环境"
    return
  fi
  if [ ! -d "$KB_VENV" ]; then
    step "创建虚拟环境 $KB_VENV"
    "$PYTHON" -m venv "$KB_VENV"
    ok "已创建 $KB_VENV"
  fi
  ACTIVATE="$KB_VENV/bin/activate"
  # shellcheck disable=SC1090
  . "$ACTIVATE"
  PYTHON="python"   # venv 内
  ok "已激活 $KB_VENV"
}

install_deps() {
  step "安装依赖"
  "$PYTHON" -m pip install --upgrade pip >/dev/null
  "$PYTHON" -m pip install -r requirements.txt
  "$PYTHON" -m pip install -e .          # 注册 kb 命令
  ok "依赖安装完成"
}

# --- 工作区准备 ---
prepare_workspace() {
  step "准备工作区 $KB_WORKSPACE"
  if [ ! -f "$KB_WORKSPACE/constraints.md" ] || [ ! -d "$KB_WORKSPACE/memory" ]; then
    warn "工作区不存在或结构不全 → kb init"
    "$PYTHON" -m kb.cli init "$KB_WORKSPACE"
  else
    ok "工作区结构就绪"
  fi
  if ! git -C "$KB_WORKSPACE" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    warn "工作区不是 git 仓库 → git init + 初始提交"
    git -C "$KB_WORKSPACE" init -q
    git -C "$KB_WORKSPACE" symbolic-ref HEAD refs/heads/main 2>/dev/null || true
    printf '.kb/\nreport.md\n' > "$KB_WORKSPACE/.gitignore"
    git -C "$KB_WORKSPACE" -c user.name=deploy -c user.email=deploy@kb.local add -A
    git -C "$KB_WORKSPACE" -c user.name=deploy -c user.email=deploy@kb.local commit -q -m "init workspace" || true
    ok "已初始化 git 仓库"
  else
    ok "工作区已是 git 仓库"
  fi
}

verify() {
  step "启动前自检"
  KB_WORKSPACE="$KB_WORKSPACE" "$PYTHON" -m kb.cli lint >/dev/null 2>&1 \
    && ok "kb 可正常读取工作区" \
    || warn "kb lint 有告警(不影响启动,登录后在界面里看)"
  if ! "$PYTHON" -m kb.cli users list >/dev/null 2>&1; then :; fi
  if [ -z "$(KB_WORKSPACE="$KB_WORKSPACE" "$PYTHON" -m kb.cli users list 2>/dev/null | grep -v '还没有')" ]; then
    warn "还没有任何用户 — 首次打开网页会引导你创建管理员(或: kb users add <名> --role admin)"
  fi
}

start_server() {
  if ! "$PYTHON" -c 'import kb' >/dev/null 2>&1; then
    err "kb 尚未安装到当前环境。请先运行: ./deploy.sh setup"; exit 1
  fi
  step "启动服务"
  export KB_WORKSPACE
  echo "  地址: http://$KB_HOST:$KB_PORT   (Ctrl+C 停止)"
  exec "$PYTHON" -m kb.cli serve --host "$KB_HOST" --port "$KB_PORT"
}

# --- 主流程 ---
cmd="${1:-all}"
case "$cmd" in
  check)  check_deps ;;
  setup)  check_deps; ensure_venv; install_deps; prepare_workspace; verify;
          step "完成"; ok "已就绪。前台启动: ./deploy.sh start  或  配置 systemd(见 deploy/kb.service.example)" ;;
  start)  ensure_venv; prepare_workspace; start_server ;;
  all|"") check_deps; ensure_venv; install_deps; prepare_workspace; verify; start_server ;;
  *)      err "未知子命令: $cmd(用 check|setup|start 或不带参数)"; exit 2 ;;
esac
