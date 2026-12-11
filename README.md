# 企业 AI-Native 知识库平台 (Knowledge-as-Code)

把企业知识当代码来管:知识是一个 **git 仓库里的 markdown**,版本/diff/评审/冻结复用 git+PR+tag。
两类文档——**项目经验.md**(我们怎么做对/踩坑)与 **工程转化.md**(给外部 coding agent 用的高质量 spec)。
平台**不生成代码**,只保证工程文档质量,再一键递交给 Claude Code / Cursor / Codex。

完整设计见 [DESIGN.md](DESIGN.md)。

## 安装

```bash
pip install -e .          # 确定性命令(lint/oq/graph/export/new/init)
pip install -e '.[llm]'   # 再加 LLM 命令(draft/compile/critic/deposit)
export ANTHROPIC_API_KEY=...   # LLM 命令需要;不设也能用确定性命令(降级为打印 prompt)
```

无 API key 时,`draft/compile/critic/deposit` 会**降级**为把"本应发送给 Claude 的 prompt"写进文件供人工执行,确定性命令完全独立可用。

## 快速开始(本地打开)

**一键启动**(自动挑装了依赖的 Python、用本地示例库、加载 `.env` 的 key、开浏览器):

| 系统 | 怎么做 |
|---|---|
| macOS | Finder 双击 `本地启动.command`(首次被拦 → 右键「打开」一次) |
| Linux | 终端 `./start-linux.sh` |
| Windows | 资源管理器双击 `启动-windows.bat` |

**或手动**:
```bash
pip install -e '.[server,llm]'                  # 装 kb + Web 后端 + LLM
export KB_WORKSPACE="$(pwd)/kb-workspace"        # 用自带示例库(⚠ 见下方"工作区"提醒)
kb serve --host 127.0.0.1 --port 8000            # 打开 http://127.0.0.1:8000
```

> **API key**:写进项目根 `.env` 的 `ANTHROPIC_API_KEY=...`——`kb serve`(含 `--reload`)会自动加载。
> 不接 key 也能浏览/编辑/版本diff/导出/lint/冻结/评审,只是 AI 功能(从原始依据提取、编译、完整性检测、问知识库)关闭。
> **工作区**:`.env` 里的 `KB_WORKSPACE` 通常指**生产路径**(如 `/srv/kb/...`);**本地务必用上面的启动脚本、或显式 `export KB_WORKSPACE=$(pwd)/kb-workspace`**,否则会连到不存在的工作区、看不到本地文档。
> 版本引擎是**本地 git,不是 GitHub**。macOS 的 `本地启动.command` 会**自动初始化工作区**(`kb init` + `git init`,幂等);手动跑则在工作区 `git init` 一次即可启用版本/diff/冻结。

**新建一篇知识**:侧栏类型旁的 `📄` → 走「原始依据优先」:填标题 → 传 raw 证据(+ 单独的说明入口)→ 建好后在「📎 原始依据」点「🧪 从原始依据提取」,生成带**可回溯锚点**的知识文档,owner 审核维护。

## Web 界面

- **星空知识图谱首页**:WebGL 星系(three.js + 自定义着色器,离线打包在 `kb/web/vendor/`,重建方法见该目录 README)。中心是带吸积盘的黑洞,每篇文档是一颗星,按类型着色,连线即引用关系——**hover 星点看摘要,点击打开文档**,滚轮缩放、拖拽旋转。打开文档后点右上 `×` 回到星系。
- **建议关联**:系统按实体与相似度**自动建议**文档间的关联,一键采纳写入(每条边都能追溯到真实依据行),不必手动 @。
- **语义问答**:自然语言问知识库,左右分栏气泡(用户靠右 / AI 靠左);问答与检索共用同一套匹配(含模糊回退),检索有结果问答就有结果。
- **检索 / 体检 / 回收站**:侧栏底部三个 dock 图标;体检生成 SVG 星图 + 孤儿/dangling/bus-factor 报告。
- **明暗双主题**(cosmic-glass 风格,左下角切换);文档行显示 `owner · 更新时间`;编辑乐观锁、版本 diff、评审队列、原始依据上传/提取都在网页内完成。

## 核心循环

```
粗想法/纪要 ──kb draft──▶ 经验.md(骨架 + 自动 emit 开放问题)
                              │  亲历者核验、改标签;研究者答开放问题
                              ▼
                         kb deposit Q<n>  (受限沉淀,署名脚注,正文不改)
                              │  kb lint 自检可证伪性 → 评审冻结(merge+tag)
                              ▼
        kb compile ──▶ 工程转化.md(4 契约块 + TODO(human) + 注入 constraints/shared)
                              │  填 TODO 槽位
                              ▼
        kb critic ──▶ 干跑批评者:扮演 coding agent 逐行标 GUESS/AMBIGUOUS/MISSING
                              │  → 阻塞项自动变成开放问题;答完再 deposit
                              ▼
        kb lint / kb oq gate ──▶ 冻结门禁(4 块齐全 + TODO 清零 + 阻塞问题关闭)
                              ▼
        kb export ──▶ 可粘贴 spec 包(组织约束 + 内联契约 + 资产清单)→ 粘进 Claude Code
```

## 命令速查

| 命令 | 作用 | 需 LLM |
|---|---|---|
| `kb init [path]` | 初始化工作区(缺省依次认 `KB_WORKSPACE` → 当前目录,与其它命令一致) | |
| `kb new <经验\|工程转化\|canonical\|contract> <slug>` | 从模板建文档 | |
| `kb lint [path]` | 确定性门禁(经验可证伪性 / 工程 4 块·TODO·交叉引用),error 即退出码 1 | |
| `kb oq sync` | 校验锚点 ↔ 问题文件双向一致 | |
| `kb oq gate <doc>` | 冻结门禁(阻塞问题清零 + 无 TODO + 无残留锚点) | |
| `kb oq new <doc> <question>` | 新建开放问题并插锚点 | |
| `kb graph build` | 编译档1 图,报告 dangling | |
| `kb graph report` | 生成 `report.md` 待办(孤儿/bus-factor/循环/dangling) | |
| `kb graph blast-radius <decision>` | 改某决策的影响半径 | |
| `kb export <slug> [--out f]` | 导出可粘贴 spec 包 | |
| `kb draft <源文件> <slug>` | 把粗想法起草成经验骨架 + 开放问题 | ✓ |
| `kb compile <slug>` | 经验 → 工程转化 spec | ✓ |
| `kb critic <slug>` | 干跑批评者 → 阻塞性开放问题 | ✓ |
| `kb deposit <Qid>` | 把开放问题答案受限沉淀进文档 | ✓ |
| `kb freeze <doc>` | 跑门禁+lint,通过则提交并打 git tag(= 冻结) | |
| `kb propose <doc> --by X` | 提交改动给 owner 评审(自研评审,非 GitHub PR) | |
| `kb approve <pid> --by owner [--lazy]` | owner 批准提案并提交 | |
| `kb proposals` | 列出评审队列 | |
| `kb serve [--port N]` | 启动 Web 系统(FastAPI + 登录)。`--reload` 开发热加载 | |

## 仓库结构

```
constraints.md      组织技术约束(注入每次 compile/export)
index.md            内容目录
经验/<slug>/经验.md     6 段骨架 + 行内 [事实]/[判断]/[一次性]/[规律] 标签
工程转化/<slug>/工程转化.md  4 个机器可读契约块 + TODO(human) 槽位
调研/<slug>/调研.md     调研纪要(同样进图谱/实体索引/相似推荐)
shared/contracts/   共享契约(被 @contract:id 引用,导出时内联)
questions/Q<n>.md    开放问题(与正文锚点 <!-- OQ:Qn --> 双向绑定)
memory/             entities.md(规范锚点)· conflicts.md(矛盾台账)· people.md(在职/离职)
```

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
- **身份**:用户名+密码登录(pbkdf2 哈希)+ 签名 cookie 会话;owner/评审/署名全部用登录身份,不再是自填名字。
- **并发安全**:git 写操作进程内串行化(单 worker);多人改同一篇用乐观锁(保存带 base-hash,冲突报 409 不覆盖)。
- **存储不变**:git + markdown,无数据库。
- **TLS / 反向代理**:交给前置的 nginx/Caddy 终止 HTTPS(单 worker 跑在其后);安全组只开 80/443,别直接暴露 8000。
- **密钥 / 默认值**:生产务必设**固定的 `KB_SECRET`**(不设则每次重启会话失效、大家被登出);改掉默认管理员密码 `KB_ADMIN_PASSWORD` 与自助注册邀请码 `KB_INVITE_CODE`。
- **备份**:`kb-workspace` 就是你的"数据库"(git 仓库),放在持久盘并定期备份(如 EBS 快照);原始依据(raw)大文件现存 `.kb/raw`(不进 git),后续可切 S3(设 `KB_S3_BUCKET`)。
- 仍未做(按需再加):细粒度权限矩阵、SSO、限流、密码重置、跨大量素材的语义检索。

## 测试

```bash
python -m pytest tests/ -q
```

## 当前状态(v1)

已实现:确定性核心(lint/oq/graph/export)+ LLM 编译链路(draft/compile/critic/deposit)+ Web 系统(星空图谱首页、建议关联、语义问答、检索/体检/回收站、评审队列、版本 diff、乐观锁)。
未做(按设计推迟):漂移信号 spec-lock、向量检索、知识图谱档2/3、入口集成。见 DESIGN.md §12。
