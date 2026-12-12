# 企业 AI-Native 知识库平台

知识就是 **git 仓库里的文件夹 + Markdown 文档**,没有文档类型、没有评审流程。
使用者查阅和提问;训练者编辑文档,或直接用对话让 AI 修改知识。每次修改都是一个署名的 git 提交,随时可还原。

架构设计见 [DESIGN-v2.md](DESIGN-v2.md)。

## 安装

```bash
pip install -e '.[server,llm]'   # Web 后端 + Claude
```

API key 写进项目根 `.env` 的 `ANTHROPIC_API_KEY=...`(或在网页右上角「LLM」徽章里接入,仅管理员可见)。
不接 key 也能浏览、编辑、检索、看历史;问答会退化成"列出检索到的相关片段"。

## 快速开始(本地打开)

| 系统 | 怎么做 |
|---|---|
| macOS | Finder 双击 `本地启动.command`(首次被拦 → 右键「打开」一次) |
| Linux | 终端 `./start-linux.sh` |
| Windows | 资源管理器双击 `启动-windows.bat` |

**或手动**:
```bash
export KB_WORKSPACE="$(pwd)/kb-workspace"
kb init "$KB_WORKSPACE"                     # 幂等:建 .kb/ + git init
kb serve --host 127.0.0.1 --port 8000       # 打开 http://127.0.0.1:8000
```

> 工作区就是一个普通文件夹:里面的子文件夹和 `.md` 文件就是知识库。`.kb/` 放账号、会话、附件、配置,**不进 git**。
> 本地务必显式设 `KB_WORKSPACE`(或用启动脚本),`.env` 里的值通常指向生产路径。

## 角色

| 角色 | 能做什么 |
|---|---|
| 使用者 viewer | 阅读、检索、在星空上提问、在文档旁和 AI 问答 |
| 训练者 trainer | 以上 + 新建/编辑/移动/删除文档和文件夹、上传附件、还原历史、**对话修改知识** |
| 管理员 admin | 以上 + 管理账号和角色、接入 API key |

自助注册(需邀请码)得到的是使用者;角色由管理员在 👥 面板里改,立即生效。权限在服务端按路由强制,界面隐藏只是体验。

## Web 界面

- **知识星空**(首页):WebGL 星系。**大星是文件夹,绕着它转的小星是其中的文档**;根目录的文档是独立的星。连线是文档间的链接(`[[标题]]` 或 `[文字](路径.md)`)。悬停看摘要,点小星打开文档,点大星在目录里定位。
- **星空问答**:底部提问栏。回答浮在星空上,文中 `[来源 N]` 是可点的编号胶囊;星空只点亮涉及的文档,右侧列出每条出处。
- **文档**:阅读 / 分栏 / 编辑三种视图;保存带乐观锁(别人先改了会提示,不覆盖)。「📎 附件」放原始依据(PDF、图片、表格…),AI 回答时可读取其中文字。「修改历史」看每一版改了什么,并可还原到任一版。
- **AI 助手**(文档右栏):💬 问答只回答;✏️ 修改(仅训练者)让 AI 直接改这篇文档并以你的名义提交。
- **回收站**:删除的文档 30 天内可恢复,附件一起回来。
- 顶栏检索:输入即全库检索,回车让 AI 作答。明暗主题在左下角切换。

## AI 是怎么跑的

所有模型调用(网页和 API 都一样)走同一条管线:**权限检查 → 脱敏(去 IP、邮箱、账号等)→ 模型 → 会话日志**。
问答和对话修改由一个 agent loop 驱动:模型可以调用 `search_kb` / `read_doc` / `read_attachment` / `delegate`(子 agent,只读),训练者额外有 `edit_doc`。上下文快满时自动压缩。
每个用户的会话记在 `.kb/sessions/<用户>/` 下,只追加。脱敏默认只记录不生效,设 `KB_REDACTION_ENFORCE=1` 开启。

## 命令速查

| 命令 | 作用 |
|---|---|
| `kb init [path]` | 初始化工作区(缺省认 `KB_WORKSPACE` → 当前目录) |
| `kb serve [--host H] [--port N] [--reload]` | 启动 Web 系统 |
| `kb ask "问题"` | 命令行问知识库 |
| `kb users list` / `add <名> --role R --password P` / `role <名> --role R` / `delete <名>` | 账号管理 |
| `kb dump-config` | 打印生效配置(密钥打码) |

## 部署给团队用(Linux 服务器,生产模式)

**一键脚本**(检查依赖 → 建虚拟环境 → 装依赖 → 准备工作区 → 启动):

```bash
# 服务器上(Python>=3.10 + git 即可,脚本会检查并提示)
cd /srv/kb                       # 项目目录
cp .env.example .env && vi .env  # 配 KB_WORKSPACE / KB_HOST / KB_PORT / ANTHROPIC_API_KEY
./deploy.sh                      # 一键:检查+安装+准备+启动(前台)
```

子命令:
- `./deploy.sh check` — 只检查依赖/环境(不安装、不启动)
- `./deploy.sh setup` — 检查 + 建 venv + 装依赖 + 准备工作区(不启动,给 systemd 用)
- `./deploy.sh start` — 只启动(已 setup 过)

**常驻(开机自启、崩溃重启)** —— 用 systemd:

```bash
./deploy.sh setup                                       # 先装好
sudo cp deploy/kb.service.example /etc/systemd/system/kb.service
sudo vi /etc/systemd/system/kb.service                  # 改 User / 路径 / 端口
sudo systemctl daemon-reload && sudo systemctl enable --now kb
journalctl -u kb -f                                     # 看日志
```

**Docker**(另一条路):

```bash
docker build -t kb .
docker run -p 8000:8000 -v /srv/kb-workspace:/data/kb-workspace \
  -e ANTHROPIC_API_KEY=... -e KB_SECRET=... kb
```

> `kb serve` 用 FastAPI + uvicorn + 登录鉴权(需 `pip install -r requirements.txt`)。`--reload` 仅开发用。
> 首次打开网页会引导创建管理员(或 `kb users add <名> --role admin`)。TLS 交给前置 nginx/Caddy。

生产要点(都已内建/或交给宿主层):
- **身份**:用户名+密码登录(pbkdf2 哈希)+ 签名 cookie 会话;每次提交都署登录用户的名。
- **并发安全**:git 写操作进程内串行化(单 worker);多人改同一篇用乐观锁(保存带 base-hash,冲突报 409 不覆盖)。
- **存储不变**:git + markdown,无数据库。
- **TLS / 反向代理**:交给前置的 nginx/Caddy 终止 HTTPS(单 worker 跑在其后);安全组只开 80/443,别直接暴露 8000。
- **密钥 / 默认值**:生产务必设**固定的 `KB_SECRET`**(不设则每次重启会话失效、大家被登出);改掉默认管理员密码 `KB_ADMIN_PASSWORD` 与自助注册邀请码 `KB_INVITE_CODE`。
- **备份**:`kb-workspace` 就是你的"数据库"(git 仓库),放在持久盘并定期备份;附件在 `.kb/raw`、账号和会话在 `.kb/`(都不进 git),要一起备份。
- 仍未做(按需再加):SSO、限流、密码重置、按用户隔离的工作区、向量检索。

## 测试

```bash
python -m pytest tests/ -q
```

## 当前状态(v2)

已实现:文件夹 + Markdown 知识模型、三级角色、统一 LLM 管线(权限 + 脱敏 + 会话日志)、agent loop(工具按角色、子 agent、上下文压缩)、知识星空 + 星空问答、附件、修改历史与还原、回收站。
未做:星空画面逼真化、按用户隔离工作区与沙箱、脱敏默认生效。见 DESIGN-v2.md 路线图。
