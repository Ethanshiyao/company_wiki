#!/usr/bin/env bash
#
# 企业知识库平台 — 一键安装 / 更新(Amazon Linux 2023、Ubuntu 22.04+)
#
# 新机器和旧版本更新都是同一条命令,重复跑是安全的:
#
#   curl -fsSL https://raw.githubusercontent.com/Ethanshiyao/company_wiki/master/install.sh | sudo bash
#
# 装过之后也可以:sudo bash /srv/kb/install.sh
#
# 它做的事:装系统包 → 建服务账号 kb → 拉最新代码到 /srv/kb → 装 Python 依赖 → 首次生成 .env
#           → 建/升级知识库实例 → 构建统计分析沙箱镜像 → 写 systemd 服务并重启 → 健康检查
#
# 可选环境变量(一般不用改):
#   KB_DIR=/srv/kb        安装目录(代码 + .venv + .env + 本地工作区);第一次装时定下,之后会记住,更新不用再传
#   KB_USER=kb            运行服务的系统账号
#   KB_REF=master         部署哪个分支 / tag
#   KB_REPO=...           代码仓库地址
#   KB_SANDBOX=off        不装 Docker、不提供 AI 统计分析
#
set -euo pipefail

# 记住第一次安装时的目录/账号:之后不带参数的更新命令也装回原处,不会在 /srv/kb 另装一份
REMEMBER=/etc/kb-install.env
if [ -z "${KB_DIR:-}" ] && [ -f "$REMEMBER" ]; then . "$REMEMBER"; fi
KB_DIR="${KB_DIR:-/srv/kb}"
KB_USER="${KB_USER:-kb}"
KB_REF="${KB_REF:-master}"
KB_REPO="${KB_REPO:-https://github.com/Ethanshiyao/company_wiki.git}"
SERVICE=kb

ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
as_kb() { runuser -u "$KB_USER" -- env -C "$KB_DIR" HOME="$KB_HOME" "$@"; }
envval() { [ -f "$KB_DIR/.env" ] && grep -E "^$1=" "$KB_DIR/.env" | head -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//' || true; }

# 整个流程包在函数里:bash 先读完再执行,脚本自己被 git 更新也不会读到半截
main() {
  [ "$(id -u)" = 0 ] || die "请用 sudo 运行:sudo bash $0"

  if [ "${1:-}" != "--updated" ]; then
    packages
    service_user
    fetch_code
    # 用刚拉下来的最新版脚本跑剩下的步骤(新版本可能加了步骤)
    exec env KB_DIR="$KB_DIR" KB_USER="$KB_USER" KB_REF="$KB_REF" KB_REPO="$KB_REPO" ${KB_SANDBOX:+KB_SANDBOX="$KB_SANDBOX"} \
      bash "$KB_DIR/install.sh" --updated
  fi
  KB_HOME="$(getent passwd "$KB_USER" | cut -d: -f6)"
  pick_python
  python_env
  env_file
  instance
  sandbox
  systemd_service
  nginx_site
  health
}

packages() {
  step "系统包"
  if command -v dnf >/dev/null; then
    dnf install -y -q git iproute python3.11 python3.11-pip >/dev/null   # 不装 curl:AL2023 自带 curl-minimal,再装 curl 会冲突
  elif command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq git curl iproute2 python3 python3-venv python3-pip >/dev/null
  else
    die "只支持 Amazon Linux 2023 / Ubuntu(找不到 dnf 或 apt-get)"
  fi
  ok "git、python 就绪"
}

service_user() {
  if ! id -u "$KB_USER" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "/var/lib/$KB_USER" --shell "$(command -v nologin || echo /sbin/nologin)" "$KB_USER"
    ok "已建服务账号 $KB_USER"
  fi
  KB_HOME="$(getent passwd "$KB_USER" | cut -d: -f6)"
}

fetch_code() {
  step "代码($KB_REF → $KB_DIR)"
  local parent; parent="$(dirname "$KB_DIR")"; mkdir -p "$parent"
  runuser -u "$KB_USER" -- test -x "$parent" \
    || die "服务账号 $KB_USER 进不了 $parent(权限 $(stat -c %a "$parent"))。可以:chmod o+x $parent,或换个 KB_DIR"
  if [ -d "$KB_DIR/.git" ]; then
    chown -R "$KB_USER:$KB_USER" "$KB_DIR"
    local before; before="$(as_kb git rev-parse --short HEAD)"
    as_kb git fetch -q origin "$KB_REF"
    as_kb git reset -q --hard FETCH_HEAD      # 服务器上不改代码;.env / .venv / kb-workspace 被 .gitignore 排除,不受影响
    local after; after="$(as_kb git rev-parse --short HEAD)"
    [ "$before" = "$after" ] && ok "已是最新 $after" || ok "已更新 $before → $after"
  else
    [ -e "$KB_DIR" ] && [ -n "$(ls -A "$KB_DIR" 2>/dev/null)" ] && die "$KB_DIR 已存在且不是本项目的 git 目录,请换 KB_DIR 或先清理"
    mkdir -p "$KB_DIR"; chown "$KB_USER:$KB_USER" "$KB_DIR"
    runuser -u "$KB_USER" -- env HOME="$KB_HOME" git clone -q --branch "$KB_REF" "$KB_REPO" "$KB_DIR"
    ok "已克隆到 $KB_DIR($(as_kb git rev-parse --short HEAD))"
  fi
  printf 'KB_DIR=%q\nKB_USER=%q\n' "$KB_DIR" "$KB_USER" > "$REMEMBER"
}

pick_python() {
  PY=""
  for c in python3.12 python3.11 python3; do
    if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then PY="$(command -v "$c")"; break; fi
  done
  [ -n "$PY" ] || die "需要 Python >= 3.10"
}

python_env() {
  step "Python 依赖"
  local venv="$KB_DIR/.venv"
  # venv 绑定建它时的解释器版本;系统 Python 换了就重建
  if [ -x "$venv/bin/python" ] && [ "$("$venv/bin/python" -c 'import sys;print(sys.version_info[:2])')" != "$("$PY" -c 'import sys;print(sys.version_info[:2])')" ]; then
    rm -rf "$venv"; warn "Python 版本变了,重建虚拟环境"
  fi
  [ -d "$venv" ] || as_kb "$PY" -m venv "$venv"
  as_kb "$venv/bin/pip" install -q --upgrade pip
  as_kb "$venv/bin/pip" install -q -r requirements.txt
  as_kb env PYTHONWARNINGS=ignore "$venv/bin/pip" install -q -e .   # 静掉 setuptools 的 editable 提示
  ok "依赖已装到 $venv($("$venv/bin/python" -V))"
}

env_file() {
  step "配置 .env"
  if [ -f "$KB_DIR/.env" ]; then ok "沿用现有 $KB_DIR/.env"; return; fi
  local secret admin
  secret="$("$PY" -c 'import secrets;print(secrets.token_hex(32))')"
  admin="$("$PY" -c 'import secrets;print(secrets.token_urlsafe(12))')"
  sed -e "s|^KB_WORKSPACE=.*|KB_WORKSPACE=$KB_DIR/kb-workspace|" -e "s|^# KB_SECRET=.*|KB_SECRET=$secret|" \
      "$KB_DIR/.env.example" > "$KB_DIR/.env"
  printf '\n# 首次安装生成的初始管理员密码(账号 admin,只在实例里还没有任何账号时生效;登录后请修改)\nKB_ADMIN_PASSWORD=%s\n' "$admin" >> "$KB_DIR/.env"
  chown "$KB_USER:$KB_USER" "$KB_DIR/.env"; chmod 600 "$KB_DIR/.env"
  printf '\n'
  warn "已生成 $KB_DIR/.env(会话密钥、初始管理员密码已自动填好)"
  warn "请填写数据库与模型配置:DB_HOST / DB_USER / DB_PASSWORD / KB_STORE_DB、ANTHROPIC_API_KEY 等"
  warn "  sudo nano $KB_DIR/.env"
  warn "填好后再跑一次同一条安装命令即可完成安装并启动。"
  warn "初始管理员:admin / $admin"
  exit 0
}

instance() {
  step "知识库实例"
  local ws; ws="$(envval KB_WORKSPACE)"; ws="${ws:-$KB_DIR/kb-workspace}"
  mkdir -p "$ws"; chown "$KB_USER:$KB_USER" "$ws"
  as_kb .venv/bin/python -m kb.cli init "$ws" | sed 's/^/  /' || die "kb init 失败(看上面的提示;常见是数据库连不上或账号没有建表权限)"
}

sandbox() {
  local mode="${KB_SANDBOX:-$(envval KB_SANDBOX)}"
  [ "$mode" = "off" ] && { warn "KB_SANDBOX=off,跳过统计分析沙箱"; return; }
  step "统计分析沙箱(Docker)"
  if ! command -v docker >/dev/null; then
    if command -v dnf >/dev/null; then dnf install -y -q docker >/dev/null; else apt-get install -y -qq docker.io >/dev/null; fi
  fi
  systemctl enable --now docker >/dev/null 2>&1 || true
  usermod -aG docker "$KB_USER"    # 服务账号要能起沙箱容器
  local img; img="$(envval KB_SANDBOX_IMAGE)"; img="${img:-kb-sandbox:1}"
  if docker build -q -t "$img" -f "$KB_DIR/deploy/sandbox.Dockerfile" "$KB_DIR/deploy" >/dev/null; then ok "沙箱镜像 $img 就绪"
  else warn "沙箱镜像构建失败,AI 统计分析不可用(其余功能正常)"; fi
}

systemd_service() {
  step "系统服务"
  local host port; host="$(envval KB_HOST)"; port="$(envval KB_PORT)"; HOST="${host:-0.0.0.0}"; PORT="${port:-8000}"
  # 端口被别的程序占着(同机的其他服务)就停下,否则健康检查会误把别人的服务当成我们
  if command -v ss >/dev/null && [ -n "$(ss -Hltn "sport = :$PORT" 2>/dev/null)" ] && ! systemctl is-active -q "$SERVICE" 2>/dev/null; then
    ss -ltnp "sport = :$PORT" 2>/dev/null | sed 's/^/  /'
    die "端口 $PORT 已被其他程序占用。在 $KB_DIR/.env 里改 KB_PORT=别的端口(如 8100),再跑一次"
  fi
  if [ ! -d /run/systemd/system ]; then
    warn "当前环境没有 systemd,跳过。前台启动:cd $KB_DIR && sudo -u $KB_USER .venv/bin/kb serve --host $HOST --port $PORT"
    NO_SYSTEMD=1; return
  fi
  cat > "/etc/systemd/system/$SERVICE.service" <<EOF
# 由 install.sh 生成,重跑安装会覆盖;配置改 $KB_DIR/.env
[Unit]
Description=Enterprise Knowledge Base Platform
After=network-online.target docker.service
Wants=network-online.target

[Service]
User=$KB_USER
Group=$KB_USER
WorkingDirectory=$KB_DIR
ExecStart=$KB_DIR/.venv/bin/python -m kb.cli serve --host $HOST --port $PORT
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=full
# 不开 PrivateTmp:统计分析沙箱把临时目录挂给 Docker 守护进程,私有 /tmp 它看不到

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable -q "$SERVICE"
  systemctl restart "$SERVICE"
  ok "已(重)启动 $SERVICE.service"
}

# .env 里设了 KB_DOMAIN 且本机有 nginx:写一个只认这个域名的站点,反代到 127.0.0.1:KB_PORT。
# 证书默认沿用本机 nginx 里已有的第一对(KB_SSL_CERT / KB_SSL_KEY 可覆盖);nginx -t 不过就撤掉,不影响其他站点。
nginx_conf_value() {   # 生效配置里某指令的第一个值(跳过注释行;同一行写多条指令也认)
  nginx -T 2>/dev/null | grep -vE '^[[:space:]]*#' | grep -oE "(^|[[:space:];{])$1[[:space:]]+[^;]+" | head -1 \
    | sed -E "s/^.*$1[[:space:]]+//; s/[\"']//g"
}

nginx_site() {
  DOMAIN="$(envval KB_DOMAIN)"
  [ -n "$DOMAIN" ] || return 0
  step "nginx 站点 $DOMAIN"
  command -v nginx >/dev/null || { warn "本机没有 nginx,跳过(KB_DOMAIN 需要 nginx)"; DOMAIN=""; return; }
  local cert key conf="/etc/nginx/conf.d/kb-$DOMAIN.conf"
  cert="$(envval KB_SSL_CERT)"; key="$(envval KB_SSL_KEY)"
  [ -n "$cert" ] || cert="$(nginx_conf_value ssl_certificate)"
  [ -n "$key" ]  || key="$(nginx_conf_value ssl_certificate_key)"
  if [ ! -f "$cert" ] || [ ! -f "$key" ]; then warn "找不到证书,请在 .env 里设 KB_SSL_CERT / KB_SSL_KEY 后重跑"; DOMAIN=""; return; fi
  cat > "$conf" <<NGINX
# 由 install.sh 生成,重跑安装会覆盖;改域名/证书改 $KB_DIR/.env
server {
    listen 80;
    server_name $DOMAIN;
    return 301 https://\$host\$request_uri;
}
server {
    listen 443 ssl;
    server_name $DOMAIN;
    ssl_certificate     $cert;
    ssl_certificate_key $key;
    client_max_body_size 100m;                 # 附件上传
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_http_version 1.1;
        proxy_buffering off;                   # AI 回答是流式的,不能攒着
        proxy_read_timeout 600s;               # 多步查库/分析可能要几分钟
    }
}
NGINX
  if nginx -t >/dev/null 2>&1; then
    systemctl reload nginx 2>/dev/null || nginx -s reload
    ok "已写 $conf 并重载 nginx(证书 $cert)"
  else
    nginx -t 2>&1 | sed 's/^/  /'; rm -f "$conf"
    warn "nginx 配置检查没通过,已撤掉 $conf,其他站点不受影响"; DOMAIN=""
  fi
}

health() {
  [ "${NO_SYSTEMD:-0}" = 1 ] && return
  step "健康检查"
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PORT/api/state" 2>/dev/null | grep -q '"llm_available"'; then
      ok "服务正常:http://127.0.0.1:$PORT/"
      local ip; ip="$(curl -fsS -m 2 -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' 2>/dev/null \
        | xargs -I{} curl -fsS -m 2 -H 'X-aws-ec2-metadata-token: {}' http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null || true)"
      if [ -n "${DOMAIN:-}" ]; then ok "访问地址:https://$DOMAIN/"
      elif [ -n "$ip" ]; then ok "公网访问:http://$ip:$PORT/(需要安全组放行 $PORT 端口)"; fi
      printf '\n  日志:journalctl -u %s -f    状态:systemctl status %s    更新:sudo bash %s/install.sh\n' "$SERVICE" "$SERVICE" "$KB_DIR"
      return
    fi
    sleep 1
  done
  journalctl -u "$SERVICE" -n 40 --no-pager || true
  die "服务 30 秒内没起来,看上面的日志"
}

main "$@"
