#!/usr/bin/env bash
# 双击启动「企业知识库平台」(macOS)。
#  - 用本地 kb-workspace(不被 .env 里生产用的 KB_WORKSPACE=/srv/... 覆盖)
#  - 自动挑一个装了依赖的 Python(项目 .venv → conda ai → python3)
#  - .env 会自动加载:模型 key、DB_*(知识库存储 + AI 只读查库)、接口文档地址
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

# 初始化知识库实例(幂等):建本地目录、建库建表、种默认管理员。存储库按 .env 的 DB_* 选(没有就用本地 SQLite)
mkdir -p "$KB_WORKSPACE"
"$PY" -m kb.cli init "$KB_WORKSPACE" || { read -r -p "初始化失败,按回车关闭…"; exit 1; }

echo "▶ 启动知识库平台   Python: $PY"
echo "  工作区: $KB_WORKSPACE"
echo "  打开 http://127.0.0.1:8000    (停止:回到本窗口按 Ctrl+C)"
( sleep 2; open "http://127.0.0.1:8000" >/dev/null 2>&1 ) &   # 自动开浏览器
exec "$PY" -m kb.cli serve --host 127.0.0.1 --port 8000
