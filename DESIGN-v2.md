# DESIGN-v2:插件内核 + 事件总线架构(最终定稿)

> 定稿说明:本文档以评审胜出的 kernel-purist 方案为骨架,嫁接两位评审一致点名的设计点
> (contextvar fail-closed、持锁禁 LLM 断言提前、脱敏 dry-run、P5 拆两期、路由注册期断言、
> /api/me caps、isDoc kind 判定、sandbox 剥密钥 env、密钥字面剔除、角色回滚说明、graph 缓存预案)。
> 借鉴来源:dsh(TS/Cordis)与 Claude Code harness 的模式(非代码):
> 「模型可见即已记录」、管线分段+失败补记、permission-check-in-pipeline、
> compaction 本身是日志事件、分层配置。

---

## 0. 执行摘要

v2 把现有单包 FastAPI 应用重构为**插件内核 + 同步事件总线**架构:

- **内核**(`kb/kernel.py` + `kb/config.py`,约 400 行纯 stdlib)只做三件事:插件装载、服务注册表、事件分发。永远不长大。
- **所有功能是插件**(docs/chat/graph/memory/extract/cli/admin/web),**所有可替换能力是 provider**(模型适配器、存储(git)、会话日志、身份、权限、blob、沙箱)。
- **策略全部挂在管线的命名事件上**(脱敏、权限、日志),业务 handler 零权限代码、零日志代码。
- **机器强制取代人工纪律**:contextvars 调用上下文未设置即拒、路由未定级启动即失败、持锁调 LLM 运行时断言直接 raise——三件 fail-closed 把散落 15 处的注释纪律变成结构保证。
- **单进程 + GIT_LOCK 是全系统最硬的不变量**,v2 的事件总线刻意做成同步的以保住它;派生索引与正文同 commit 的铁律由事件时序保证。
- 迁移分 **8 期(P0–P6,P5 拆为 P5a/P5b)共 12 周**,每期独立可发布、每期一个可 revert 的提交序列;丢失的 ~10 个未推送提交(黑洞视觉等)按文档重做,**不计入本工期**,单独排期。

---

## 1. 目标与非目标

### 1.1 目标(用户已确认的六项需求)

1. **完整插件化重构**(非借鉴模式):内核装载功能插件,路由由插件声明式贡献,web 插件只做装配;模型适配器、存储(git)、沙箱、权限、会话日志全部是可替换 provider。
2. **去人工审查**:拆掉 propose/approve 评审队列;「定稿」只保留为状态标记(无 tag、无版本快照,见 §8.2),lint 门禁照跑,git 历史兜底回滚。
3. **三级角色**:viewer(只读+语义问答)/ trainer(对话修改知识+定稿)/ admin(账号权限管理);在现有 pbkdf2+签名 cookie 之上加角色授权,检查点在管线不在业务代码。
4. **统一 LLM 管线**:前端对话框与直接 API 调用(含 CLI)走同一入口;pre 脱敏 → execute(模型适配器)→ post(按用户 append-only JSONL 会话日志);「模型可见即已记录」,每次模型请求可从日志逐字节重建。
5. **每用户隔离**:账号、本地文件(会话/草稿)、记忆上下文、沙箱权限按用户隔离;知识库文档仍全库共享(真相源不分叉)。
6. **星空图谱层级数据模型**:大星=folder、小星=folder 内文档;`{nodes,edges}` 信封不变。视觉逼真化是另一轨道,本设计只定数据契约。

### 1.2 非目标(坚决不做)

- **不引入并发**:无线程池、无 async 任务队列、无多 worker。单进程 + `GIT_LOCK`(进程级 RLock)是现系统已验证的并发模型,v2 保卫它而不是挑战它。升级路径(文件锁 + 多 worker)留在 Storage 协议 `write_txn()` 后面,不污染其它层。
- **不做第三方插件生态**:一等公民插件全在同仓同进程。不用 `importlib.metadata.entry_points`(方案1 原稿保留此通道,评审定性 YAGNI——永远不会有第三方包;真需要时只改内核装载函数一处)。
- **不用 pluggy 等插件框架**:需求只是「一张 dict 注册表 + 一张 dict 事件表」,hookspec/hookimpl 的间接性正是 3am 调试时要诅咒的东西。
- **不做插件沙箱/版本协商/热插拔**;内核不持久化任何东西。
- **不换数据库**:存储仍是 git + markdown + .kb/ 操作态文件。
- **不重构前端 SPA**:125KB 单文件 index.html 只改星图映射与按钮显隐,换代是另一座山。
- **脱敏不用 NER/LLM 判别**:正则 + 例外表 + 字面匹配,确定性、可测试、可审计。
- **丢失提交(黑洞视觉等)不混入架构迁移**:按 DESIGN.md 清单另行重做。

---

## 2. 内核与插件模型

### 2.1 内核(kb/kernel.py,约 300 行 stdlib)

内核只做三件事,坚决不碰 HTTP、git/文件、LLM、认证,无线程无 async 无队列:

```python
# kb/kernel.py
from dataclasses import dataclass, field
from typing import Any, Callable
import contextvars

class Denied(Exception):
    """事件 handler 拒绝(权限/配额),映射为 HTTP 403 或 CLI 报错。"""

@dataclass
class Ctx:
    event: str
    data: dict            # handler 可就地改写(pre 改写语义)
    denied: str | None = None

@dataclass(frozen=True)
class CallCtx:
    """调用上下文,经 contextvars 贯通 web 与 CLI。嫁接自方案2:fail-closed 的根。"""
    user: str
    role: str                         # 'viewer' | 'trainer' | 'admin'
    origin: str                       # 'web' | 'cli'
    session: str | None = None        # 会话 id
    doc: str | None = None            # 当前文档路径(可选)

CALL_CTX: contextvars.ContextVar[CallCtx] = contextvars.ContextVar('kb_call_ctx')
# 设置点只有两处:web 插件的 current_user 依赖、cli 插件的 main() 入口。
# 任何读取方在未设置时 LookupError → 立刻炸,不悄悄产生无主日志。

class Kernel:
    def load(self, cfg: 'Config') -> None:
        """按 cfg.plugins 顺序 importlib.import_module 后调各模块级 register(kernel)。
        顺序即依赖:permissions 先于 web,memory 先于 docs。
        不用 entry_points:一等公民插件需要确定性加载顺序,且 editable 安装
        曾因 iCloud 事故证明 venv 无副本可救,内核不能依赖安装元数据才能启动。"""

    def provide(self, name: str, obj: Any, *, replace: bool = False) -> None:
        """服务注册表写入。重复注册且 replace=False → RuntimeError。"""

    def get(self, name: str) -> Any:
        """未注册即 KeyError,启动期 fail-fast。不做 DI 框架/生命周期/懒加载。"""

    def on(self, event: str, handler: Callable[[Ctx], None], *, priority: int = 100) -> None: ...

    def emit(self, event: str, ctx: Ctx) -> Ctx:
        """同步、按 priority 升序顺序调用。handler 可改 ctx.data 或 raise Denied。
        无线程无队列——同步总线是保住 GIT_LOCK 与『派生索引同 commit』的前提。"""
```

### 2.2 Provider 协议(typing.Protocol,实现零 import 内核)

全部用 `typing.Protocol` 结构化鸭子类型——现有模块(vcs.py/blobstore.py)原样即是合格实现,照抄库内唯一完成态 seam `blobstore.get_blobstore()` 的模式。

#### ModelAdapter(服务名 `model`)

```python
class ModelAdapter(Protocol):
    def available(self) -> bool: ...
    def check(self) -> dict: ...
    def complete(self, system: str, prompt: str, *, effort: str = 'high',
                 max_tokens: int = 32000) -> str: ...
    def complete_blocks(self, system: str, content: list, *, effort: str = 'high',
                        max_tokens: int = 32000) -> str: ...
    def chat(self, system: str, messages: list[dict], *, effort: str = 'medium',
             max_tokens: int = 8000, web: bool = False) -> dict: ...
    def complete_json(self, system: str, prompt: str, schema: dict,
                      *, effort: str = 'high') -> dict: ...
```

- 唯一实现 `AnthropicAdapter`(= 现 kb/llm.py 的 SDK 代码整体搬入 `kb/providers/model_anthropic.py`);`LLMUnavailable` 降级协议原样保留(无 key 时确定性功能照跑)。
- CI 门禁:`grep -r 'import anthropic' kb/` 只允许命中 `providers/model_anthropic.py` 一个文件。

#### Storage(服务名 `storage`,= 现 vcs.py 278 行整体包装)

```python
class Storage(Protocol):
    def write_txn(self) -> ContextManager[None]:
        """= GIT_LOCK(进程级 RLock)。不变量写进 docstring:
        ① LLM 调用绝不进 write_txn;② 派生索引重建在同一 txn 同一 commit。
        # ponytail: 单进程锁,多 worker 需求出现再换文件锁。"""
    def holds_write_lock(self) -> bool:
        """RLock owner 探针(当前线程是否持锁)。LLMPipeline 执行前断言用。"""
    def snapshot(self, paths: list[str], message: str, author: str) -> str: ...
    def show(self, rev: str, path: str) -> str: ...
    def diff(self, path: str, rev_a: str | None, rev_b: str | None) -> str: ...
    def history(self, path: str, limit: int = 50) -> list['Commit']: ...
    def tag(self, name: str, message: str, author: str) -> None: ...
    def freeze_versions(self, slug: str) -> list[str]: ...
    def next_freeze_version(self, slug: str, fork_base: str | None) -> str: ...
    def restore_to(self, path: str, rev: str, author: str) -> str: ...
    def deleted_paths(self, limit: int) -> list[tuple]: ...
```

freeze tag 格式 `kb-freeze/<safe_slug>/vN` 是**对外契约**(版本下拉/历史快照/编译读冻结版/小版本分叉四处依赖),一字不动。

#### SessionLog(服务名 `sessionlog`)

```python
class SessionLog(Protocol):
    def append(self, user: str, type: str, data: dict, *, session: str) -> str:
        """返回事件 id。open(path,'a') 单行 json.dumps+\\n,永远在 GIT_LOCK 外。"""
    def derive_messages(self, user: str, session: str) -> list[dict]:
        """重放 session.* 事件;遇 session.compaction 取摘要+未压缩尾部;
        执行 _pending 滤除、matched/web citations 剥离(既有清洗规则平移)。"""
    def iter(self, user: str, since: str | None = None) -> Iterator[dict]: ...
    def new_session(self, user: str, doc_path: str | None) -> str: ...
```

#### Identity(服务名 `identity`,= 现 auth.py 升格)

```python
class Identity(Protocol):
    def verify_login(self, username: str, password: str) -> str | None: ...
    def make_token(self, username: str, ttl: int = SESSION_TTL) -> str: ...
    def verify_token(self, token: str) -> str | None: ...
    def get_role(self, username: str) -> str: ...   # 每请求从 users.yaml 读(改角色即时生效,既有特性保留)
    def add_user(self, username: str, password: str, role: str) -> None: ...
    def set_role(self, username: str, role: str) -> None: ...
```

token 格式(`username.expiry.sig`,pbkdf2+HMAC)不动——不全员登出。

#### Permissions(服务名 `permissions`)

```python
class Decision(NamedTuple):
    allow: bool
    reason: str | None = None

class Permissions(Protocol):
    def check(self, user: str, role: str, action: str,
              resource_owner: str | None = None) -> Decision: ...
```

实现是两张静态表:`ACTION_MIN_ROLE: dict[str, str]`(~50 个 action = 路由名/CLI 子命令名 → 最低角色)与 `ACTION_OWNER_SCOPED: set[str]`(owner-or-admin 细则)。详见 §5。

#### BlobStore(服务名 `blobs`,现 blobstore.py 零改动,只换注册方式)

```python
class BlobStore(Protocol):
    def put(self, ns: str, name: str, data: bytes) -> str: ...
    def get(self, ns: str, name: str) -> bytes: ...
    def delete(self, ns: str, name: str) -> None: ...
    def list(self, ns: str) -> list[str]: ...
```

#### Sandbox(服务名 `sandbox`,从零立的 seam)

```python
class Sandbox(Protocol):
    def run(self, argv: list[str], *, stdin: bytes = b'', timeout: int = 60,
            cwd: Path | None = None) -> subprocess.CompletedProcess: ...
```

默认实现 `LocalSubprocessSandbox` = `subprocess.run` 加两项实质增强(嫁接自方案3):
1. **timeout**(现状没有);
2. **剥离子进程环境中的密钥**:`env = {k: v for k, v in os.environ.items() if k not in ('ANTHROPIC_API_KEY', 'KB_SECRET')}`——extract 的 antiword/libreoffice 不需要也不应继承密钥。

`# ponytail: 无真隔离,出现不可信代码执行需求再上容器/seatbelt。`

### 2.3 功能插件(全部在 kb/plugins/,各模块一个 register(kernel))

| 插件 | 职责 | 要点 |
|---|---|---|
| **web** | FastAPI 装配:create_app 工厂、鉴权管线、异常映射 | 自己零业务路由。各功能插件 append `RouteSpec(method, path, handler, action)` 到 `kernel.get('web.routes')`;create_app 遍历注册,每条自动套 `Depends(current_user)`(设置 CALL_CTX)+ `permissions.check(action)`。**注册期断言(嫁接):action 不在 ACTION_MIN_ROLE 表内 → 启动失败(默认拒)**。8s 轮询 /api/version 保留。 |
| **docs** | 文档生命周期:save(乐观锁 409)/draft/compile/critic/deposit/extract_from_raw/folder/contract/canonical/freeze;lint+oq 门禁 | 构造注入 `DocsPlugin(storage, llm, blobs)`。freeze:lint errors==0 且 oq.gate 通过 → `with storage.write_txn(): status=Frozen; snapshot(); storage.tag(freeze_tag, msg_with_semantic_diff)`。保存后 `kernel.emit('doc.saved', ctx)` **在 txn 内**。 |
| **chat** | 文档对话 + 全库 ask 合并进 LLMPipeline | 历史从 40 条覆盖写 JSON 换成 session log 投影(替换 load_chat/save_chat/_chat_file 三函数);BM25 选段、matched 跳转、web citations 字段原样保留;/api/ask 从此也落盘。 |
| **graph** | 星图投影唯一生产者 | 详见 §7。 |
| **memory** | 全库派生记忆(entities/index/conflicts)确定性重建 + 每用户记忆投影 | `kernel.on('doc.saved', refresh, priority=50)`——同步、在 write_txn 内,保「派生索引与正文同 commit」铁律。用户记忆 = 会话日志 compaction 摘要投影,不另设存储。 |
| **extract** | 上传文本抽取 | `EXTRACTORS: dict[str, Callable]` 注册表化;.doc 路径走 Sandbox provider。 |
| **cli** | CLI 收编进同一管线 | main() 经 kernel 启动(profile='cli'),解析 --by 后查 users.yaml 角色并 `CALL_CTX.set(...)`;无此用户即拒。dispatch 前走同一 Permissions 表;serve 子命令保持单 worker 硬编码。 |
| **admin** | 账号与角色管理 | /api/users CRUD(action='admin.users');API key 改写 `<ws>/.kb/config.yaml` patch 层并 `kernel.provide('model', AnthropicAdapter(cfg), replace=True)` 热重建——杀掉 /api/apikey 写 os.environ 的模式。 |

---

## 3. 事件模型

三类事件,点分命名,**全部同步分发**(单进程,与 GIT_LOCK 共存是硬前提)。

### 3.1 session.*(持久化类,唯一会写盘的事件)

`session.user_message / session.model_request / session.model_response / session.model_error / session.tool_result / session.compaction / session.imported`

唯一消费者是 SessionLog provider,按用户 append 到 JSONL——**事件即日志行**。失败补记:execute 抛异常时 post 段仍 append `session.model_error`,日志结构永远成对完整(dsh 的 tool-result 补记模式)。

### 3.2 llm.pre / llm.post(可拦截管线类)

handler 可改写 `ctx.data`(脱敏改写发给模型的最终文本)或 `raise Denied`(权限/配额拒绝)。挂载:RedactionHook(priority=10)、PermissionHook(priority=0)。

### 3.3 领域类 doc.* / folder.* / user.*

`doc.saved / doc.frozen / doc.deleted / doc.moved / folder.created / user.role_changed`

**不持久化**(git 历史即记录),用于插件间解耦:memory.refresh 订阅 doc.saved(同步、txn 内);graph 无需订阅(读时投影)。

### 3.4 分发机制

内核一张 `dict[str, list[(priority, handler)]]`,emit 按 priority 升序顺序调用。
`# ponytail: 同步总线,吞吐瓶颈出现再上队列,且那之前必须先把 GIT_LOCK 换成文件锁。`
前端新鲜度仍用 /api/version 轮询(令牌瘦身为 git HEAD),不引入 SSE。

---

## 4. 统一 LLM 管线与脱敏

### 4.1 入口与数据结构

```python
# kb/pipeline.py(由内核以服务名 'llm' 提供)
@dataclass
class LLMRequest:
    purpose: str      # 'doc_chat'|'ask'|'draft'|'compile'|'critic'|'deposit'
                      # |'extract'|'semantic_diff'|'insight'|'contradiction'
    verb: str         # 'complete'|'complete_blocks'|'chat'|'complete_json'
    system: str
    payload: dict     # prompt / messages / content / schema 按 verb 取用
    doc_path: str | None = None
    # 注意:没有 user/origin 字段——身份一律从 CALL_CTX 读,防手工传参漏传。

class LLMPipeline:
    def execute(self, req: LLMRequest) -> 'LLMResponse':
        # 【第 0 行,fail-closed 两连,嫁接自方案2】
        ctx = CALL_CTX.get()              # 未设置 → LookupError 直接炸:不存在匿名 LLM 调用
        assert not storage.holds_write_lock(), "LLM 调用禁止在 GIT_LOCK 内"  # 持锁禁 LLM,P2 上线当天生效
        # 【pre】
        ectx = kernel.emit('llm.pre', Ctx('llm.pre', data={'req': req, 'call': ctx}))
        sessionlog.append(ctx.user, 'session.model_request', redacted(req), session=ctx.session)
        # 【execute】
        try:
            result = adapter_dispatch(req)        # ModelAdapter 对应 verb;LLMUnavailable 原样穿透
        except Exception as e:
            sessionlog.append(ctx.user, 'session.model_error',
                              {'purpose': req.purpose, 'error': str(e)}, session=ctx.session)
            raise                                  # 失败补记后原样 re-raise
        # 【post】
        sessionlog.append(ctx.user, 'session.model_response', {...}, session=ctx.session)
        kernel.emit('llm.post', ...)
        return result
```

### 4.2 强制走此入口的手段(四道,全部机器强制)

1. **薄 shim 保签名(嫁接自方案2,废除方案1 的签名 churn)**:`kb/llm.py` 的 `complete/complete_blocks/chat/complete_json` 四个模块级函数**保留原签名**,内部构造 LLMRequest 调 `pipeline.execute`——commands.py 的 10 个 call site **零改动**即被收编;真 SDK 代码移入 `providers/model_anthropic.py`。
2. **contextvar fail-closed**:execute 第一行读 CALL_CTX,未设置即炸。设置点只有 web 的 current_user 依赖与 cli.main 两处;新调用点漏设上下文会立刻 500 而不是悄悄产生无主日志。
3. **持锁禁 LLM 运行时断言**:`storage.holds_write_lock()`(RLock owner 探针)为真即 raise——「LLM 在锁外」从 15 处注释变成一行结构保证,**P2 管线上线当天生效**(评审点名:不等 P5)。
4. **CI grep 守门**:`import anthropic` 全仓库只出现在 adapter 一个文件。

### 4.3 脱敏(llm.pre 的 RedactionHook)

作用于「发给模型的最终拼装文本」(system + payload),**不改工作区原文**。规则(确定性正则 + 字面匹配,按序):

1. **环境密钥值字面精确剔除(嫁接自方案3)**:启动时从 env 读 `ANTHROPIC_API_KEY`/`KB_SECRET` 实际值,在文本中做字面精确匹配替换 `[REDACTED:secret]`——防手滑把真 key 粘进对话。正则兜形状,字面匹配兜已知值。
2. 形状类正则:IPv4/IPv6、邮箱、`sk-ant-\S+` 及 32+ 位高熵 token、形如账号/卡号的长数字串 → `[REDACTED:<type>]`。
3. **署名例外表**:frontmatter 的 owner/author/source_person 与 git author 用户名是产品核心(溯源),保留用户名但剥离 `@kb.local` 域部分。
4. **结构性保证**:users.yaml、.kb/secret 的内容从不被任何 prompt 拼装函数读取(prompts.py 迁移时审计一次即固化,不靠正则兜)。

**dry-run 一周(嫁接自方案2)**:P2 上线首周 RedactionHook 只在日志中记录「将被替换的命中」(`session.model_request.data.redaction_hits`),**不改实际发送内容**;审计一周误伤(署名/正文合法邮箱样例)、迭代例外表后,切配置开关 `redaction.enforce: true` 转真脱敏。避免上线即污染日志或误伤溯源字段。

### 4.4 日志即模型可见内容

post 段记录的是**脱敏后的请求**——每次模型请求可从日志逐字节重建(「模型可见即已记录」的定义)。LLMUnavailable 降级分支照走:无模型时确定性功能(lint/freeze/浏览)不受连坐。

---

## 5. 角色权限矩阵

### 5.1 三级角色与 action 粒度矩阵

action = 路由名 / CLI 子命令名,静态表 `ACTION_MIN_ROLE: dict[str, str]`(~50 条):

| 能力 | viewer | trainer | admin |
|---|:---:|:---:|:---:|
| **读**:GET /、/api/state、/api/me、/api/docs、/api/doc(含 version=vN 快照)、/api/diff、/api/export、/api/graph、/api/questions、/api/similar、/api/version、/api/search、/api/deleted | ✓ | ✓ | ✓ |
| **问答**:POST /api/ask、/api/chat、/api/chat/clear(经 LLM 管线,PermissionHook 限 purpose ∈ {doc_chat, ask}) | ✓ | ✓ | ✓ |
| **写**:/api/save、/api/draft、/api/compile、/api/critic、/api/deposit、/api/extract、/api/doc/shell、/api/restore、/api/folder/*、/api/contract/new、/api/canonical/new、/api/link/*、/api/raw/*、/api/note、/api/oq/new、/api/oq/answer | – | ✓ | ✓ |
| **owner 细则**(第二维 `ACTION_OWNER_SCOPED: set[str]`):/api/restore_to、/api/fork、/api/delete、/api/doc/move、/api/doc/rename、/api/raw/delete、/api/oq/delete | – | owner | ✓ |
| **定稿**:/api/freeze | – | ✓ | ✓ |
| **管理**:/api/users CRUD、角色变更、/api/apikey(改走 config patch)、/api/llm/check、邀请码管理 | – | – | ✓ |

### 5.2 检查点位置(三道闸,全在管线,业务 handler 零权限代码)

1. **web 侧唯一收口**:web 插件装配路由时自动附加 `Depends(require(action))`;**装配 RouteSpec 时断言 action ∈ ACTION_MIN_ROLE,否则启动失败(默认拒,嫁接)**——新路由漏定级直接起不来,取代方案1 原稿的「3角色×全路由测试矩阵」人工穷举(测试矩阵保留为回归网,但不再是唯一防线)。
2. **CLI 侧**:kernel 分发器 dispatch 前同一 `permissions.check`。
3. **LLM 侧第三道闸**:llm.pre 的 PermissionHook(viewer 只允许 purpose ∈ {doc_chat, ask}),防任何路径漏定级时 viewer 借问答入口触发生成类 purpose。

### 5.3 /api/me 回传 caps(嫁接自方案3)

```json
GET /api/me → {"username": "...", "role": "trainer",
               "caps": ["read", "ask", "write", "freeze"]}
```

前端按 caps 显隐按钮,**替代** canEdit/canAdmin 硬编码谓词——权限矩阵改动不再要求同步改 SPA 谓词逻辑;后端 403 是真闸,前端显隐只是体验。

### 5.4 存量迁移与存储

- role 存 users.yaml,枚举 `viewer/trainer/admin`;存量 `member` 一次性迁移为 `trainer`(行为不收紧,无人突然失权);新注册(邀请码)默认 `viewer`;admin 只能由 admin 授予。
- token 只含 username,role 每请求从盘上读——改角色即时生效(既有特性,别优化掉)。

---

## 6. 会话日志与每用户记忆

### 6.1 格式与布局

每行一个 JSON 对象,UTF-8,append-only:

```json
{"v": 1, "id": "<uuid7>", "ts": "<ISO8601>", "session": "<session_id>",
 "type": "session.model_request", "user": "<name>", "origin": "web",
 "data": {"purpose": "doc_chat", "verb": "chat", "system_redacted": "...",
          "messages_redacted": [...], "doc": "经验/xx/经验.md"}}
```

- 布局:`<ws>/.kb/sessions/<safe_user>/<session_id>.jsonl`(safe_user 复用 blobstore.safe_name;目录 0700)。按用户目录隔离,读 API 只允许 `ctx.user == 目标用户`,admin 不开后门。
- `.kb/` 已在工作区 .gitignore 内——**会话日志绝不进 git**;P5a 加测试断言 `.kb/sessions` 被 ignore(误提交 = 聊天记录永久入库,git 按设计不物删)。
- 写入:`open(path, 'a')` 单行写,单进程单 worker 下 append 原子,**永远在 GIT_LOCK 外**。
- session_id 按 (user, doc_path) 或显式新会话生成。

### 6.2 版本化(dsh 代际规则)

`v` 字段只向前迁移:读到旧 v 用迁移函数升格后投影;**已写行永不改写、不重命名**。

### 6.3 compaction 本身是日志事件(Claude Code 模式)

`derive_messages(user, session)` 顺序重放 `session.user_message / session.model_response` 行;遇 `session.compaction` 行(`data = {summary, tail_from_id}`)则取摘要 + 未压缩尾部替代之前全部。压缩是日志事件,所以**任何时刻的模型输入都可从日志逐字节重建**。投影时执行既有清洗规则:_pending 滤除、matched/web citations 剥离(不喂模型)。

### 6.4 每用户记忆

用户级记忆 = 该用户各会话最近 compaction 摘要的**只读投影**,由 chat 插件组装 LLMRequest 时拼入(经 llm.pre 脱敏)——不设第二存储,文档仍是唯一真相源。

### 6.5 旧数据断代

旧 `.kb/chats/<user>/<sha1>.json`(40 条覆盖写)只读归档至 `.kb/archive/chats/`;附一次性导入脚本把存量转成 `type=session.imported` 行,用户可选执行。draft/compile/critic/deposit/ask 的历史本无日志可迁,从 P2 上线起「可见即已记录」成立。

---

## 6A. Agent loop(对齐 deepseek-harness agent-loop / compaction / subagent 与 Claude Code)

原方案只有单发管线(pre → execute → post)。实现时补上了 agent loop:**turn → step**,一个 step = 一次模型调用 +
它发起的全部工具调用;没有工具调用即结束本 turn。代码在 `kb/agent.py`(循环、工具、子 agent)与 `kb/compaction.py`。

### 6A.1 循环与工具

| 项 | 规则 |
|---|---|
| 模型调用 | 每一步都走 §4 统一管线(`purpose` 透传),循环里没有管线外的调用;助手内容块(含思考块)原样回传下一轮 |
| 工具注册表 | 内核服务 `tools`;每个工具带最低角色。`search_kb` / `read_doc` / `delegate` = viewer,`edit_doc` = trainer |
| 两道权限 | ① 发给模型的工具表先按角色过滤(使用者根本看不到 `edit_doc`);② 执行前 `tool.pre` 钩子再校验,硬调也拒 |
| 失败语义 | 工具报错/被拒 → 作为 `is_error` 的 tool_result 还给模型,循环继续,不中断整轮 |
| 沙箱 | 工具只能碰工作区内 `.md`;挡目录穿越与 `.kb/`、`.git/` |
| 写入 | `edit_doc`:精确替换(old 必须恰好出现 1 次)→ 写盘 → 提交(署名=调用者)。锁内不调模型 |
| 日志 | 每次工具调用/结果各一行:`session.tool_call` / `session.tool_result` |
| 上限 | 主 agent 8 步,子 agent 6 步;到上限给出已有结论并说明停在哪 |
| 入口 | `/api/ask`(星图问答)与 `/api/chat/edit`(训练者对话修改)都跑这个循环 |

### 6A.2 上下文压缩(对齐 dsh compaction seam / Claude Code auto-compact + microcompact)

- **时机**:每一步成功之后、下一次请求之前检查压力(不是每 turn 一次——工具密集的一轮自己就会撑大上下文)。
  占用取上一次调用的真实 usage(无则按字数估),预算 `context_budget`(默认 150k,可配)。
- **先裁剪后摘要**:占用 ≥ 80% → 先把保留段之外的大块工具结果原地裁短(不调模型);裁完已低于阈值就不再摘要。
- **保留走查**:从尾往头原样保留约 16% 预算的尾部;切点必须工具配对平衡(不拆开 tool_use 和它的 tool_result),最新的不可分单元永远保留。
- **头部单检查点**:被压掉的部分(含旧检查点)合并成一段摘要,以 user 消息放在最前;摘要必须比被替换内容小,否则放弃。
- **溢出恢复**:模型适配器把「上下文超限」归一化为 `ContextOverflow`;循环收到后强制做一次最大裁减(只留最新单元)并重试一次;
  没有压出任何变化就原样抛出原错误。
- **记录**:每次压缩写 `session.compaction`(trigger、裁剪数、前后大小、摘要)。agent 运行内的压缩带 `scope=agent`,不影响文档对话的 UI 历史投影。
- 文档对话的多轮历史改用同一个 `compaction` 服务(按预算的 1/3 判断压力),替代原来的「满 40 条压一次」。

### 6A.3 子 agent(对齐 dsh subagent seam / Claude Code Task 工具)

- 工具 `delegate(task)`:把一个独立调研子任务交给子 agent,父上下文里只出现这次调用和子 agent 的最终报告。
- **全新上下文**(spawn,不 fork 父对话);**身份与角色原样继承、只能收窄不能放大**(同 dsh policy inheritance);
  子 agent 只拿只读工具(`search_kb`/`read_doc`),深度上限 1(不能再派子 agent)。
- 出处表与父共享,`[来源 N]` 编号全局一致。
- 子过程写独立会话文件 `<父会话>.sub-*.jsonl`,带 `session.subagent_start/end`;父日志只有 tool_call/tool_result。
- 暂不做:后台/可续跑子 agent、并行写入型子 agent、跨进程子 agent——等真有长任务需求再加。

---

## 7. 星空图谱 folder 层级数据契约

### 7.1 API 契约

`GET /api/graph` 信封不变:`{report, nodes, edges}`。

```
nodes: [{id, kind: 'Folder'|'Doc', subkind, title, summary, status, deg}]
edges: [{s, d, rel}]            # 新增 rel='contains'(folder → 成员文档)
```

- **Folder 大星**:`id='folder/<name>'`,title=folder 名,summary=成员列表摘要,deg=成员数(驱动星体大小)。
- **Doc 小星**:kind 统一为 `'Doc'`;原 Experience/Engineering/Research/… 保留为 `subkind` 字段供 hover/过滤。
- 原 attaches_to/supersedes/references/… 边保留(仍是知识关联的真相)。
- 无 folder 的文档挂到按顶级类型目录生成的**隐式 folder**,保证每颗小星有大星。

### 7.2 数据源与铁律

数据源 = `memory/folders.json` + `frontmatter.folder`(已有登记,**零迁移**)。磁盘 `<类型>/<slug>/` 布局**绝不动**——否则旧 freeze tag 路径全部失效(侦察红线)。

### 7.3 改动面

- 后端:`graph.build()`(读 folders.json、产 Folder 节点与 contains 边)+ `to_dict()` + `app._node_hover` 补 Folder 分支,共一个文件 + 一处 hover。
- 前端 4 处:`galaxy.src.js` 节点映射段(L149-161,轨道从 idx%3 改为按 contains 边分簇:folder 居环、成员绕其排列)与 KIND 色表(L13,按 kind 二值着色);`index.html` 的 GKIND 图例(L1426)与 starmapMarkup/_gLayout SVG 回退。
- **isDoc 根治(嫁接自方案3)**:从 id 正则 `/^(经验|工程转化|调研)\//` 改为 `node.kind === 'Doc'` 判定——顺手拆雷,去掉隐式命名契约,而不是用 'folder/' 前缀绕开正则(前缀仍保留,但不再是正确性依赖)。
- **工程纪律固化(嫁接)**:esbuild 重打包命令写进 **Makefile**(`make galaxy`),「只改 src 页面无变化」的已知陷阱变成一条 make 目标。
- 保留三个既有行为:节点上限 400、edges 先按已知 id 过滤、mount 前自 unmount 释放 WebGL 上下文。
- **性能预案(嫁接)**:graph.build 首页全量重算,若 folder 聚合加重导致 8s 轮询卡顿,给 /api/graph 加 **HEAD-keyed 缓存**(按 git rev 失效的一行 lru)。预案,不预先实现。

视觉逼真化(黑洞等)属另一轨道,本设计只锁数据契约(kind 二档已为其预留)。

---

## 8. 拆审查清单与定稿

### 8.1 删除清单

1. `kb/review.py` 整文件(162 行:Proposal dataclass + propose/approve/reject/lazy_eligible/resolve_pending)。
2. app.py 路由:/api/propose、/api/approve、/api/reject、/api/proposals、/api/merge(approve 语义已无对象);/api/doc 响应的 `pending{raw,since,mine}` 与 `proposals[]` 两字段;/api/docs 的 `pending_review` 标记;/api/version 新鲜度令牌中的 proposals 目录 mtime 分量(只剩 git HEAD)。
3. cli.py 三个子命令:cmd_propose / cmd_approve / cmd_review_list。
4. index.html:pendingBanner()(L762)、propose/submitPropose/approve/reject/approveDoc 函数族及对应按钮(单文件 SPA 无模块隔离,漏删引用会整页白屏——删后全页冒烟)。
5. vcs.py 的 merged_baseline/set_merged 与 `kb-merged/<slug>` 可移动 tag **停止推进**(函数先留着给历史 tag 读,下个大版本删);推进点只剩 freeze 与 fork。
6. 存量数据:`kb-workspace/.kb/proposals/P1-P14.json` 一次性归档到 `.kb/archive/proposals/`(用户数据,只移不删)。

### 8.2 定稿只是状态标记(2026-12 用户修订)

原方案保留的 freeze tag 全链路**一并删除**:不再有版本下拉、历史快照(`git show tag:path`)、编译读冻结版、forkbase 小版本分叉,
也不再打 `kb-freeze/*` / `kb-merged/*` tag。「定稿」= 门禁(lint error 清零 + oq.gate)通过 → `status=Frozen` → 提交;
之后正文再被改动(编辑或对话修改),状态自动回到 Draft。编译读当前内容。回滚兜底 = git 历史 + restore_to(已存在)。

### 8.3 能力平移

review 里唯一有用的能力 **semantic_diff** 仍作为独立能力保留(经统一管线)。lazy-approval 语义消失。

---

## 9. 配置分层

```python
# kb/config.py
@dataclass(frozen=True)
class Config:
    workspace: Path
    profile: str                 # 'web' | 'cli' | 'headless'
    plugins: list[str]           # 装载清单,顺序即依赖
    model: str
    secret_path: Path
    redaction_enforce: bool      # False = dry-run 只记命中
    ...

def load(profile: str = 'web') -> Config:
    """defaults ← profile ← <ws>/.kb/config.yaml(patch 层) ← 环境变量(KB_* 自动映射)。
    dict 深合并。"""

def dump(self) -> dict:
    """含每个键的来源层——dump-config 子命令的可观测输出。"""
```

- 收拢现散落的 `KB_WORKSPACE / KB_SECRET / KB_MODEL / KB_INVITE_CODE / ANTHROPIC_API_KEY` 等 os.environ.get;现有键名全部保留为 env 覆盖层,零部署变更。
- **杀掉 /api/apikey 写 os.environ 的模式**:key 只经 Config 进 ModelAdapter 构造器;admin 改 key = 写 .kb/config.yaml patch 层(0600)+ 热重建 adapter(`provide(..., replace=True)`)。
- 不做 dsh 式 bundle 多宿主分层:单部署形态,defaults/profile/patch/env 四层够用。

---

## 10. 迁移路线图(每期独立可发布,每期一个可 revert 的提交序列)

总工期 **12 周**。方案1 原 P5(3 周单阶段)按绞杀节奏拆为 P5a/P5b 两个独立发布(嫁接自方案2),消掉最大单阶段爆炸半径;代价 +0.5 周,诚实计入。丢失的 ~10 个未推送提交(黑洞视觉等)按 P0 清单**另行排期,不计入本表**。

| 期 | 内容 | 周 | 依赖 |
|---|---|---|---|
| **P0 抢救与回归网** | 从 origin(33d45f4)重克隆恢复本地仓库,迁出 iCloud Desktop;对照 DESIGN.md 登记丢失的 ~10 个未推送提交清单(单独排期);**轮换 .env 里暴露的 ANTHROPIC_API_KEY**;改掉 admin/0086 与默认邀请码;补行为快照测试:lint 门禁、乐观锁 409、freeze tag 读快照+safe_slug、reindex 幂等且同 commit、登录 token 往返、/api/doc 聚合体形状。不改任何架构。发布 = 能跑的 v1 + 测试。 | 1 | – |
| **P1 内核+配置落地(休眠共存)** | kb/kernel.py + kb/config.py 入库;app.py/cli.py 启动改为 kernel.load(cfg) 但所有功能仍直接 import,行为零变化;dump-config 子命令;os.environ 散读收拢进 Config。 | 1.5 | P0 |
| **P2 统一 LLM 管线+JSONL 会话日志** | llm.py 四动词 SDK 代码移入 AnthropicAdapter provider,**四个模块级函数保留为薄 shim(签名不变,commands.py 10 个 call site 零改动)**;LLMPipeline 上线:**CALL_CTX fail-closed(web Depends 与 cli.main 各设一次)**、**持锁禁 LLM 断言当天生效**、失败补记;**RedactionHook dry-run 一周后切真脱敏**;chat 历史断代切 JSONL(旧 json 归档+可选导入脚本);/api/ask 从此落盘;CLI 收编同管线;CI grep 守门。对用户唯一可见变化:对话历史从 40 条上限变完整。 | 2 | P1 |
| **P3 三级角色** | auth.py role 枚举 viewer/trainer/admin,存量 member→trainer;Permissions 静态表 + require(action) Depends 替换 app.py ~15 处内联判定;**路由注册期断言:无 action 定级即启动失败**;CLI dispatch 同表检查;**GET /api/me 回传 role+caps,SPA 按 caps 显隐**;新注册默认 viewer;3角色×全路由测试矩阵作回归网。token 格式不动(不登出)。**回滚说明(发布说明里明示):revert 后 users.yaml 的新 role 值对旧代码 get_role 仍可读,viewer 将暂时获得 member(=trainer)权限,直到再次前滚。** | 1.5 | P2 |
| **P4 拆评审队列** | 删 review.py、5 条路由、CLI 3 子命令、SPA pendingBanner 一族与 pending/proposals 字段;kb-merged tag 停止推进;存量 P*.json 归档;semantic_diff 平移为 freeze tag 变更摘要;freeze 链路与 tag 格式原样保留;/api/version 令牌瘦身。回滚 = revert + 归档目录移回。 | 1 | P3 |
| **P5a 四 provider 升格注册(行为零变化)** | vcs→Storage(含 write_txn/holds_write_lock 契约)、blobstore→BlobStore、auth→Identity、extract 的 subprocess→Sandbox(**含剥离 ANTHROPIC_API_KEY/KB_SECRET env + timeout**)注册进内核;调用方改经 kernel.get;加测试断言 .kb/sessions 被 gitignore。纯接线,每 provider 一个独立提交,逐个可 revert。 | 1.5 | P4 |
| **P5b 功能插件化+事件订阅制** | commands.py 拆为 docs/chat/graph/memory/extract 插件,web 路由表声明式化(RouteSpec+注册期断言已在 P3 就位);doc.saved 等领域事件上线,memory.refresh 改订阅制(同步、txn 内,同 commit 铁律用测试锁死);Workspace.for_user(u) 隔离 .kb/sessions 与用户记忆投影;admin 插件(/api/apikey 改 config patch)。行为不变,结构换血。 | 2 | P5a |
| **P6 星图层级数据模型** | graph.build/to_dict 产出 Folder 大星+contains 边+kind 二值化(subkind 保留);隐式 folder 覆盖无归属文档;galaxy.src.js 分簇布局+色表,**isDoc 改 kind 判定**;index.html GKIND 图例与 SVG 回退;**esbuild 重打包命令进 Makefile**;若轮询卡顿按预案加 HEAD-keyed 缓存。 | 1.5 | P5b |

关键顺序决策:安全项(管线收口 P2、角色 P3)在结构重组(P5)**之前**完成——fail-closed 三件套(contextvar、注册期断言、持锁断言)最迟 P3 全部在位,不等最危险的 P5b 才补。

---

## 11. 风险与回滚

| # | 风险 | 缓解 | 回滚 |
|---|---|---|---|
| 1 | **源码丢失不可恢复**(本地 .git 损毁,origin 33d45f4 可能落后丢失的本地 master) | P0 先行;与用户确认无其它机器副本;丢失特性按 DESIGN.md 清单重做,不混入迁移 | 不适用(P0 本身是恢复) |
| 2 | **GIT_LOCK 语义**:多 worker/异步会击穿单进程 RLock,index.lock 竞态、提案重号、users.yaml 丢写 | 事件总线同步;serve 硬编码单 worker;write_txn 协议 docstring 写明不变量;P0 快照测试 | revert 任何引入并发的提交 |
| 3 | **慢 LLM 拖进写锁冻住全员保存**(有既往 bug 先例) | `holds_write_lock()` 断言 P2 当天生效;管线不包事务,维持「先 LLM 后锁」两段式 | 断言本身零行为变化,无需回滚 |
| 4 | **派生索引与正文分属两 commit**(事件化 reindex 的诱惑) | memory.refresh 订阅同步、在 txn 内;测试锁死「同 commit」 | revert P5b 对应提交 |
| 5 | **脱敏误伤署名/正文合法邮箱** | dry-run 一周只记命中;署名例外表迭代;enforce 是配置开关 | 关 `redaction.enforce` 即回 dry-run,日志仍齐全 |
| 6 | **角色定级漏一条 = 越权或误 403** | 注册期断言(无 action 不启动)+ llm.pre 第三道闸 + 3角色×全路由测试矩阵 | revert P3;**副作用明示:viewer 暂获 member 权限,发布说明已写** |
| 7 | **乐观锁哈希链断裂**:frontmatter.Document.save 字节保真与 sha256[:16] 任何变化 → 全员保存误报 409 | P5b 明令不动 frontmatter 序列化;P0 快照测试含 409 路径 | revert |
| 8 | **freeze tag/safe_slug 失配** → 历史冻结版全部失联 | tag 格式与 safe_slug 定为对外契约写进 Storage 协议;P0 快照测试 | 不发生(契约不动) |
| 9 | **kb-merged 基线摘除波及** /api/doc diff、authors_since、next_freeze_version | P4 三处同步摘除;forkbase 判定回归测试(P0 覆盖) | revert P4 + 归档移回 |
| 10 | **会话日志误入 git**(密码哈希/聊天永久入库且不可物删) | .kb/ gitignore 既有防线不动;P5a 测试断言;目录 0700 | 预防性,不可回滚故前置断言 |
| 11 | **前端陷阱**:只改 galaxy.src.js 不重打包页面无变化;单文件 SPA 漏删引用白屏 | Makefile 固化 esbuild 命令;P4/P6 全页冒烟 | revert(旧前端可渲染新数据,未知 kind 落 '?' 色) |
| 12 | **chat 清洗规则丢失污染模型输入**(_pending/matched/web) | 规则平移进 derive_messages,P2 测试断言投影输出不含这些字段 | revert P2 |
| 13 | **contextvar fail-closed 上线初期把漏设调用点炸成 500** | 设计意图:越权与漏记的代价高于显式报错;P2 全命令冒烟覆盖 web+CLI 两个设置点 | 无需回滚,修漏设点即可 |
| 14 | **graph.build 加 folder 后变重,8s 轮询卡顿** | contains 边 O(文档数)可控;预案 HEAD-keyed lru 缓存一行 | 加缓存而非回滚 |

### 接受的代价(定稿确认)

1. 总工期 12 周,比「借鉴模式」路线长——换来边界从此清晰,每个 seam 可独立替换、独立测试。
2. 同步总线 + 单进程是吞吐天花板;升级路径收在 Storage.write_txn 后面。
3. 自研 400 行内核无社区文档,靠内核极小(两张 dict)兜住可维护性。
4. 脱敏正则会有漏网与误伤,但确定性、可审计;NER 是将来 llm.pre 一行注册的事。
5. 会话历史断代(导入脚本可选),换 JSONL 代际干净。
6. viewer 收紧的好处要等管理员手动降级才兑现(存量全为 trainer)。
7. 前端 SPA 不重构;丢失提交按文档重做、单独排期。
