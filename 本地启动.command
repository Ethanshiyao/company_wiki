#!/usr/bin/env bash
# 双击启动「企业知识库平台」(macOS)。
#  - 用本地 kb-workspace(不被 .env 里生产用的 KB_WORKSPACE=/srv/... 覆盖)
#  - 自动挑一个装了依赖的 Python(项目 .venv → conda ai → python3)
#  - .env 里的 ANTHROPIC_API_KEY 会自动加载(LLM 可用)
set -e
cd "$(cd "$(dirname "$0")" && pwd)"                 # 项目根(脚本所在目录)
export KB_WORKSPACE="${KB_WORKSPACE:-$PWD/kb-workspace}"

PY=""
for c in "./.venv/bin/python" "$HOME/anaconda3/envs/ai/bin/python" "$HOME/miniconda3/envs/ai/bin/python" python3 python; do
  if "$c" -c 'import fastapi' >/dev/null 2>&1; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "✗ 没找到装了依赖的 Python。先建环境再启动:"
  echo "    python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt && pip install -e ."
  read -r -p "按回车关闭…"; exit 1
fi

# 工作区不存在 → 先初始化(kb init 认 KB_WORKSPACE,落到同一个空间);已存在则跳过(幂等)
if [ ! -f "$KB_WORKSPACE/constraints.md" ]; then
  echo "· 初始化工作区: $KB_WORKSPACE"
  "$PY" -m kb.cli init
fi
# 工作区不是 git 仓库 → git init(版本/diff/冻结需要);顺带补个本地 git 身份,免得首次提交失败
if [ ! -d "$KB_WORKSPACE/.git" ] && command -v git >/dev/null 2>&1; then
  echo "· 初始化 git 版本引擎"
  git -C "$KB_WORKSPACE" init -q
  git -C "$KB_WORKSPACE" config user.email >/dev/null 2>&1 || git -C "$KB_WORKSPACE" config user.email "kb@local"
  git -C "$KB_WORKSPACE" config user.name  >/dev/null 2>&1 || git -C "$KB_WORKSPACE" config user.name  "kb-local"
  git -C "$KB_WORKSPACE" add -A >/dev/null 2>&1 && git -C "$KB_WORKSPACE" commit -qm "init kb workspace" >/dev/null 2>&1 || true
fi

echo "▶ 启动知识库平台   Python: $PY"
echo "  工作区: $KB_WORKSPACE"
echo "  打开 http://127.0.0.1:8000    (停止:回到本窗口按 Ctrl+C)"
( sleep 2; open "http://127.0.0.1:8000" >/dev/null 2>&1 ) &   # 自动开浏览器
exec "$PY" -m kb.cli serve --host 127.0.0.1 --port 8000
