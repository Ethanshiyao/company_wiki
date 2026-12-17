# 企业 AI-Native 知识库平台

知识就是 **文件夹 + Markdown 文档**,存在一个关系库实例里(生产 MySQL,本地 SQLite),没有文档类型、没有评审流程。
使用者查阅和提问;训练者编辑文档,或直接用对话让 AI 修改知识。每次修改都记一个署名版本,随时可还原。

## 存储

| 存什么 | 在哪 |
|---|---|
| 文件夹、文档、每个版本的全文、回收站 | `kb_folders` / `kb_docs` / `kb_doc_versions` |
| 账号、角色 | `kb_users` |
| 每个用户的对话、模型请求与结果、压缩摘要(记忆) | `kb_session_events` |
| 会话签名密钥、新鲜度计数 | `kb_settings` |
| 附件字节 | 本地目录 `<KB_WORKSPACE>/.kb/raw/doc-<文档id>/`(大文件不进库) |

用哪个库:`KB_STORE`(`mysql://…` 或 `sqlite:///…`)> `.env` 的 `DB_HOST/DB_PORT/DB_USER/DB_PASSWORD` + 库名 `KB_STORE_DB`(默认 `company_wiki`)> 本地 `<KB_WORKSPACE>/.kb/kb.db`。
`kb init` 建库建表(幂等);账号没有建库权限时会打印 DBA 需要执行的两句 SQL,或者把 `KB_STORE_DB` 设成账号能建表的现有库(表名都带 `kb_` 前缀)。
检索:MySQL 下用全文索引(ngram,中文按二字切)挑候选,再按 `##` 段落打 BM25;SQLite 全量打分。
旧的 git + 文件工作区用 `kb migrate <旧目录>` 一次性导入(文档当前内容、账号、对话、附件;git 历史不导入)。

架构设计见 [DESIGN-v2.md](DESIGN-v2.md)。

## 安装

```bash
pip install -e '.[server,llm,db]'   # Web 后端 + Claude + MySQL 驱动
```

API key 写进项目根 `.env` 的 `ANTHROPIC_API_KEY=...`(或在网页右上角「LLM」徽章里接入,仅管理员可见)。
主模型 `KB_MODEL`(默认 `claude-sonnet-5-5`);配了 `GEMINI_API_KEY` 时,主模型调用失败自动切到 `KB_FALLBACK_MODEL`(默认 `gemini-4-neon`),该次请求后续都用备用。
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
kb init "$KB_WORKSPACE"                     # 幂等:建本地目录 + 建库建表 + 默认管理员
kb serve --host 127.0.0.1 --port 8000       # 打开 http://127.0.0.1:8000
```

> `.env` 里有 `DB_HOST` 时,本地启动也会连那个库;只想本地试用就设 `KB_STORE=sqlite:///$(pwd)/kb-workspace/.kb/kb.db`。
> 本地务必显式设 `KB_WORKSPACE`(或用启动脚本),`.env` 里的值通常指向生产路径。

## 角色

| 角色 | 能做什么 |
|---|---|
| 使用者 viewer | 阅读、检索、在星空上提问、在文档旁和 AI 问答 |
| 训练者 trainer | 以上 + 新建/编辑/移动/删除文档和文件夹、上传附件、还原历史、**对话修改知识** |
| 管理员 admin | 以上 + 管理账号和角色、接入 API key |

脚本和其他系统可以直接调接口:右上角 **API** 生成个人密钥(`Authorization: Bearer kbk_…`,权限同本人角色),同处可看接口文档(源文件 `kb/web/API.md`)。自助注册用公司邮箱(`@tolead.com`)收验证码,一个邮箱一个账号,注册后是使用者;角色由管理员在 👥 面板里改,立即生效。权限在服务端按路由强制,界面隐藏只是体验。

## Web 界面

- **知识星空**(首页):WebGL 星系。**大星是文件夹,绕着它转的小星是其中的文档**;根目录的文档是独立的星。连线是文档间的链接(`[[标题]]` 或 `[文字](路径.md)`)。悬停看摘要,点小星打开文档,点大星在目录里定位。
- **星空问答**:底部提问栏。回答浮在星空上,文中 `[来源 N]` 是可点的编号胶囊;星空只点亮涉及的文档,右侧列出每条出处。
- **文档**:阅读 / 分栏 / 编辑三种视图;保存带乐观锁(别人先改了会提示,不覆盖)。「📎 附件」放原始依据(PDF、图片、表格…),AI 回答时可读取其中文字。「修改历史」看每一版改了什么,并可还原到任一版。
- **AI 助手**(文档右栏):💬 问答只回答;✏️ 修改(仅训练者)让 AI 直接改这篇文档并以你的名义提交。
- **回收站**:删除的文档 30 天内可恢复,附件一起回来。
- 左侧筛选框:输入即按标题/作者筛目录,同时全文检索正文,命中列在目录上方。问 AI 用星空下方的提问栏或文档右侧助手(Enter 发送,Shift+Enter 换行,回答边生成边显示)。明暗主题在左下角切换。

## AI 是怎么跑的

所有模型调用(网页和 API 都一样)走同一条管线:**权限检查 → 脱敏(去 IP、邮箱、账号等)→ 模型 → 会话日志**。
问答和对话修改由一个 agent loop 驱动。工具按角色发放:

| 工具 | 谁能用 | 作用 |
|---|---|---|
| `search_kb` `read_doc` `read_attachment` | 所有人 | 检索、读文档和附件 |
| `sql_query` | 所有人(配了数据库时) | 只读查 MySQL |
| `api_find` `api_get` | 所有人(配了 OpenAPI 时) | 找接口、调只读 GET 接口 |
| `run_python` | 所有人(本机有 Docker 时) | 统计分析:沙箱里跑 pandas / numpy / scipy |
| `delegate` | 所有人 | 子 agent:新上下文里只读调研(可查库、调接口、做分析),只交回报告 |
| `edit_doc` `create_doc` | 训练者 | 改文档、新建文档,立即生效并留版本 |

写知识时,AI 默认把新内容写进当前文档的合适小节;觉得该单独成篇时只提建议(理由、标题、文件夹),由人决定;人明确要求新文档才新建。
两个对话框(首页星空问答、文档右栏)都有「🔍 查询 / 🎓 训练」切换,只对训练者和管理员显示;查询模式拿不到写工具,使用者请求训练模式服务端返回 403。

上下文快满时自动压缩。每个用户的会话记在 `kb_session_events`,只追加(含每次查库/调接口的语句和结果)。

## 实时数据源

在 `.env` 里配(示例见 `.env.example`),不配就没有对应工具:

- **MySQL**:默认用 `.env` 的 `DB_*`(和知识库存储同一个账号,能看到的业务库都能查);也可用 `KB_MYSQL_DSN` 单独指定。最好给只读账号;账号有写权限时只读靠平台这几层:只放行单条 SELECT/SHOW/DESCRIBE/EXPLAIN、会话只读 + 15 秒超时、最多 200 行且敏感列(手机号、邮箱、证件号、密码等,按列名匹配 `KB_SQL_MASK`)打码。知识库自己的 `kb_` 表一律不许查。需要 `pip install -e '.[db]'`。
- **系统接口**:`KB_OPENAPI_URLS` 填各项目的 OpenAPI/Swagger 地址(逗号分隔,每项可写成 `WMS=https://…` 指定目录名;不写就用域名),`KB_API_TOKEN` 填只读 token;要先登录的系统按名称配 `KB_API_<名称>_USER` / `_PASSWORD`(登录拿 cookie 后再读文档、调接口,失效自动重登)。白名单就是规格本身:只能调规格里声明的 GET;规格随开发更新,5 分钟内自动生效。
- **统计分析**:`run_python` 在一次性 Docker 容器里跑模型写的 Python。取数由宿主用只读账号执行(同样的语句白名单和列打码),结果作为 CSV 只读挂进容器;容器无网络、只读根文件系统、512M 内存、1 CPU、非 root、60 秒超时,拿不到连接串、token 和知识库。先构建一次镜像:`docker build -t kb-sandbox:1 -f deploy/sandbox.Dockerfile deploy`;`KB_SANDBOX=off` 关闭。
- **自动生成知识**:服务启动时和之后每 `KB_REFRESH_HOURS` 小时(默认 24),把表结构写成「系统/数据库/<库>/<表>.md」、把接口规格写成「系统/接口/<系统>/<分组>.md」,以 `system` 身份写入;没变化不写,表/接口没了对应文档进回收站。管理员也可以在「LLM」徽章里点「立即刷新」,或运行 `kb refresh`。
- **AI 解读与人工纠正**:每篇表/接口文档开头有一节「AI 解读」,由模型结合结构、相关的接口或表、「人工补充」和相关业务文档写成。理解错了就在文末「## 人工补充」写正确意思(训练模式下直接对 AI 说也行):这一节刷新时保留、回答时优先于 AI 解读,并让这张表和名字相关的表、接口在下次刷新时按它重新解读。只有输入变了才重新解读(第一次是全部);上次刷新时间记在库里,重启服务不会提前多跑。管理员在「LLM」徽章里能看到解读进度、上次解读和下次刷新时间。
- **脱敏默认开启**:发给模型前去掉 IP、邮箱、手机号、身份证号、密钥,以及「卡号/账号」字样后的长数字(订单号这类业务 ID 不动)。`KB_REDACTION_ENFORCE=0` 改为只记录。

## 命令速查

| 命令 | 作用 |
|---|---|
| `kb init [path]` | 初始化工作区(缺省认 `KB_WORKSPACE` → 当前目录) |
| `kb serve [--host H] [--port N] [--reload]` | 启动 Web 系统 |
| `kb ask "问题"` | 命令行问知识库 |
| `kb users list` / `add <名> --role R --password P` / `role <名> --role R` / `delete <名>` | 账号管理 |
| `kb refresh` | 按数据库表结构 / OpenAPI 规格刷新「系统/」下的文档 |
| `kb dump-config` | 打印生效配置(密钥打码) |

## 部署给团队用(Linux 服务器,生产模式)

**一键安装 / 更新(AWS EC2:Amazon Linux 2023 或 Ubuntu 22.04+)** —— 新机器和更新旧版本都是这一条,重复跑安全:

```bash
curl -fsSL https://raw.githubusercontent.com/Ethanshiyao/company_wiki/master/install.sh | sudo bash
```

- **第一次**:装好系统包、建服务账号 `kb`、把代码拉到 `/srv/kb`、装依赖,然后生成 `/srv/kb/.env`(会话密钥和初始管理员密码已自动填好)就停下。
  按提示 `sudo nano /srv/kb/.env` 填数据库(`DB_*`、`KB_STORE_DB`)和模型 key,**再跑一次同一条命令**即完成:建实例、构建统计分析沙箱镜像、注册 systemd 服务(开机自启、崩溃重启)、健康检查。
- **以后更新**:还是同一条命令(或 `sudo bash /srv/kb/install.sh`)。拉最新代码 → 更新依赖 → 升级实例 → 重启服务;`.env` 和数据不动。
- 绑域名:`.env` 里设 `KB_DOMAIN=kb.example.com`(本机有 nginx 时),安装脚本会写一个反代站点并重载 nginx,证书沿用 nginx 已有的;同时把 `KB_HOST` 设成 `127.0.0.1`。
- 装到别的目录:第一次用 `curl … | sudo KB_DIR=/tolead/kb bash`,目录会记在 `/etc/kb-install.env`,以后更新不用再带。端口被占用时脚本会停下,在 `.env` 改 `KB_PORT` 再跑。
- 部署别的分支或 tag:`curl … | sudo KB_REF=v1.2 bash`;不要统计分析沙箱(不装 Docker):`sudo KB_SANDBOX=off bash …`。
- 日志 `journalctl -u kb -f`,状态 `systemctl status kb`。EC2 安全组要放行 `KB_PORT`(默认 8000),或者前面挂 nginx/Caddy 走 443。

**手动 / 前台运行**(不用 systemd 时):`./deploy.sh`(检查+装依赖+准备工作区+前台启动),子命令 `check` / `setup` / `start`。

**Docker**(另一条路):

```bash
docker build -t kb .
docker run -p 8000:8000 -v /srv/kb-data:/data --env-file .env kb
```

> `kb serve` 用 FastAPI + uvicorn + 登录鉴权(需 `pip install -r requirements.txt`)。`--reload` 仅开发用。
> 首次打开网页会引导创建管理员(或 `kb users add <名> --role admin`)。TLS 交给前置 nginx/Caddy。

生产要点(都已内建/或交给宿主层):
- **身份**:用户名+密码登录(pbkdf2 哈希)+ 签名 cookie 会话;每个版本都署登录用户的名。
- **并发安全**:写入走数据库事务 + 行锁;多人改同一篇用乐观锁(保存带 base-hash,冲突报 409 不覆盖)。多台服务器可共用一个库(附件目录需共享盘)。
- **TLS / 反向代理**:交给前置的 nginx/Caddy 终止 HTTPS(单 worker 跑在其后);安全组只开 80/443,别直接暴露 8000。
- **会话**:登录发随机令牌,服务器端只存它的哈希(`kb_auth_sessions`),没有签名密钥要保管;退出、删号、重设密码、管理员在 👥 面板「下线」都立即作废对应登录。HTTPS 下 cookie 自动加 Secure。
- **注册 / 默认值**:配好 `KB_SMTP_*` 才能自助注册(见 `.env.example`);改掉默认管理员密码 `KB_ADMIN_PASSWORD`。
- **备份**:备份存储库(`company_wiki`)+ 附件目录 `<KB_WORKSPACE>/.kb/raw`。
- 仍未做(按需再加):SSO、限流、密码重置、按用户隔离的工作区、向量检索。

## 测试

```bash
python -m pytest tests/ -q
```

## 当前状态(v2)

已实现:数据库存储(MySQL / SQLite)、文件夹 + Markdown 知识模型、三级角色、统一 LLM 管线(权限 + 脱敏 + 会话日志)、agent loop(工具按角色、子 agent、上下文压缩)、知识星空 + 星空问答、附件、修改历史与还原、回收站。
实时数据源:只读查 MySQL、按 OpenAPI 调只读接口、表结构与接口清单自动生成为知识文档。
未做:星空画面逼真化、按用户隔离工作区、沙箱里出图。见 DESIGN-v2.md 路线图。
