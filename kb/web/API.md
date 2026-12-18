# 知识库平台 API

给脚本、程序、其他系统直接调用。网页能做的事,接口都能做;权限和你的账号角色完全一致。

- 地址:`https://companywiki.tolead.com`(下文路径都接在它后面)
- 格式:请求和响应都是 JSON(上传附件除外)
- 发给大模型的内容会先经过平台的处理:只带必要的上下文和你的问题/指令,IP、账号、请求头不会发给模型,手机号、邮箱、证件号、密钥等会被脱敏

## 1. 认证:API 密钥

在网页右上角 **API** → **生成密钥**,复制保存(明文只显示一次)。调用时带上:

```
Authorization: Bearer kbk_xxxxxxxx
```

- 密钥代表你本人,权限 = 你的角色;角色被管理员调整后立即生效
- 例外:生成新密钥只能在网页登录后操作,用密钥调会返回 `403`(防止泄露的密钥自己"续命")
- 新建/修改/删除账号、更换模型 key 同样只能在网页上做 <!--role:admin-->
- 丢了或泄露了:在同一处删掉重建。管理员「下线」某人时,他的所有密钥一并作废
- 无效或已删除的密钥返回 `401 {"detail": "未登录或 API 密钥无效"}`

## 2. 角色与权限

| 角色 | 能做什么 | 能调的接口 |
|---|---|---|
| 使用者 `viewer` | 查阅知识、提问 | 使用者接口 |
| 训练者 `trainer` | 另可修改知识:编辑文档、让 AI 按指令改知识 | 另加训练者接口 | <!--role:trainer-->
| 管理员 `admin` | 另可管账号与配置 | 全部 | <!--role:admin-->

越权调用返回 `403`,例如使用者调写接口:`{"detail": "需要训练者权限"}`。

## 3. 通用约定

| 状态码 | 含义 |
|---|---|
| 200 | 成功 |
| 400 | 参数不对,`detail` 说明原因 |
| 401 / 403 | 密钥无效 / 角色不够 |
| 404 | 文档或文件夹不存在 |
| 409 | 保存冲突:别人在你之后改过这篇,响应里 `current` 是最新内容 |

文档用 **路径** 标识,如 `订单/退款流程.md`。

## 4. 使用者接口(查阅与提问)

### 我是谁

`GET /api/me`

```json
{"user": "tom@tolead.com", "role": "trainer", "caps": ["read", "ask", "write"], "llm_available": true}
```

### 目录

`GET /api/tree`

```json
{"folders": ["订单"],
 "docs": [{"path": "订单/退款流程.md", "folder": "订单", "title": "退款流程", "owner": "amy@tolead.com",
           "updated": "2026-12-14 21:14", "updated_by": "amy@tolead.com"}]}
```

### 检索(不调大模型,快)

`GET /api/search?q=退款`

```json
{"hits": [{"path": "订单/退款流程.md", "title": "退款流程", "heading": "超时退款",
           "snippet": "超过 30 天的订单走人工审核,3 个工作日内打款。", "score": 0.61}]}
```

### 读文档

`GET /api/doc?path=订单/退款流程.md`

```json
{"path": "订单/退款流程.md", "title": "退款流程", "owner": "amy@tolead.com",
 "body": "# 退款流程\n\n## 超时退款\n…", "content_hash": "e62847baaebdcd1a",
 "history": [{"rev": "1", "author": "amy@tolead.com", "date": "2026-12-14 21:14", "subject": "新建"}],
 "attachments": [], "chat_history": []}
```

- `content_hash`:保存时要带回来(见 5.1)
- 历史版本对比:`GET /api/diff?path=…&rev=1`
- 附件下载:`GET /api/attachment?path=…&name=文件名`

### 问知识库(AI 作答,带出处)

`POST /api/ask`

```json
{"q": "超过 30 天的订单怎么退款?"}
```

```json
{"available": true,
 "answer": "走人工审核,3 个工作日内打款 [来源 1]",
 "sources": [{"path": "订单/退款流程.md", "title": "退款流程", "heading": "超时退款", "snippet": "…"}],
 "steps": 2}
```

- AI 会自己检索知识库,需要时查数据库、查系统接口;答案里的 `[来源 N]` 对应 `sources` 第 N 条
- 追问:带上之前的问答 `"history": [{"q": "上一个问题", "a": "上一个回答"}]`(最多用最近 3 轮)
- 模型不可用时 `available` 为 `false`,`sources` 里是检索结果
- 带文件提问:先 `POST /api/upload`(表单字段 `file`,单个不超过 20MB)拿到 `{"id": "…", "name": "…"}`,再在本接口加 `"files": ["id1", "id2"]`(最多 5 个)。
  图片会直接给 AI 看;PDF、Word、表格(xlsx/csv)、压缩包、文本、svg 给 AI 的是抽出来的文字。文件只用于这一次回答,24 小时后自动清除
- 想边生成边拿结果,加 `"stream": true`(见第 6 节)

### 围绕某篇文档对话

`POST /api/chat`

```json
{"path": "订单/退款流程.md", "text": "这里说的人工审核由谁负责?"}
```

```json
{"reply": "…", "sources": […], "edited": 0, "edits": [], "steps": 1}
```

同一篇文档的对话会记住上下文;清空:`POST /api/chat/clear {"path": "…"}`。同样可以加 `"files": […]` 带上已上传的文件。

<!--role:trainer-->
## 5. 训练者接口(修改知识)

### 5.1 保存文档

`POST /api/save`

```json
{"path": "订单/退款流程.md", "body": "完整的新内容…", "base_hash": "读文档时拿到的 content_hash"}
```

```json
{"rev": "3", "content_hash": "84d4b2a30683bcc7"}
```

`base_hash` 和库里当前版本对不上(别人刚改过)返回 `409`,不会覆盖;拿响应里的 `current` 合并后重试。

### 5.2 让 AI 按指令改知识

`POST /api/chat` 加 `"mode": "edit"`:

```json
{"path": "订单/退款流程.md", "text": "把打款时限改成 5 个工作日,并补一句节假日顺延", "mode": "edit"}
```

```json
{"reply": "已修改「超时退款」一节…", "edited": 1,
 "edits": [{"path": "订单/退款流程.md", "rev": "4"}], "steps": 3}
```

- AI 默认把内容写进这篇文档;它认为应该另起一篇时只会提建议,你明确要求新建才会新建
- `POST /api/ask` 同样支持 `"mode": "edit"`,不指定文档,由 AI 找最相关的文档去改
- 训练模式下带 `"files"`:可以让 AI 把上传的文件存成某篇文档的附件(例如"把这份 PDF 存到退款流程下面"),`edits` 里会列出存到了哪篇
- 使用者带 `"mode": "edit"` 返回 `403`

### 5.3 文档与文件夹

| 接口 | 请求 | 返回 |
|---|---|---|
| `POST /api/doc/new` | `{"folder": "订单", "title": "新文档"}` | `{"path": "订单/新文档.md"}` |
| `POST /api/doc/rename` | `{"path": "…", "title": "新标题"}` | `{"ok": true}` |
| `POST /api/doc/move` | `{"path": "…", "folder": "目标文件夹"}` | `{"path": "新路径"}` |
| `POST /api/doc/delete` | `{"path": "…"}` | `{"ok": true}`(进回收站) |
| `GET /api/deleted` | | `{"items": [...]}` 回收站 |
| `POST /api/restore` | `{"path": "…"}` | `{"ok": true}` 从回收站恢复 |
| `POST /api/restore_to` | `{"path": "…", "rev": "2"}` | `{"rev": "5"}` 还原到某个版本(生成新版本) |
| `POST /api/folder/new` | `{"path": "订单/售后"}` | `{"ok": true}` |
| `POST /api/folder/rename` | `{"path": "订单/售后", "name": "退换货"}` | `{"path": "订单/退换货"}` |
| `POST /api/folder/delete` | `{"path": "…"}` | `{"ok": true}` |
| `POST /api/attachment/upload` | 表单:`path` + `file` | 附件信息,外加解析结果:`how`(`text` 抽取文字 / `vision` 识图转写 / `none` 没读出来)、`err`、`chars`。图片和扫描件要调模型,可能要十几秒 |
| `POST /api/attachment/delete` | `{"path": "…", "name": "文件名"}` | `{"ok": true}` |

「系统/」下是自动生成的文档,不收附件(上传返回 `400`);依据文件请挂到 `业务/<系统名>/` 下的文档上。

### 5.4 知识条目、AI 建议与知识缺口

| 接口 | 请求 | 返回 |
|---|---|---|
| `GET /api/notes` | 可带 `?status=active\|review\|void\|suggest` | `{"notes": [...], "gaps": [...], "report": …}`。`suggest` 是 AI 回答时的推断,等人确认;`gaps` 是被问到却没有确定答案的对象和主题(只记次数) |
| `GET /api/notes/pending` | | `{"suggest": 1, "review": 0, "gaps": 3}` 待处理数量 |
| `POST /api/note` | `{"targets": ["路径#字段"], "body": "…", "replaces": 旧条目 id(可选)}` | `{"id": 12}` |
| `POST /api/note/status` | `{"id": 12, "status": "active" \| "void"}` | `{"ok": true}`(对 AI 建议传 `void` 即忽略) |
| `POST /api/note/confirm` | `{"id": 12, "body": "改过的文字(可选)"}` | `{"ok": true}` 把一条 AI 建议确认为有效条目,署你的名字 |
| `POST /api/gap/delete` | `{"id": 3}` | `{"ok": true}` 忽略一条知识缺口 |

每次修改都会署上你的名字,记一个版本,可以在历史里对比和还原。
<!--/role-->

## 6. 流式输出

`/api/ask`、`/api/chat` 加 `"stream": true`,响应变成一行一个 JSON(NDJSON):

```
{"t": "step", "n": 1}
{"t": "tool", "name": "search_kb"}
{"t": "delta", "text": "走人工"}
{"t": "delta", "text": "审核…"}
{"t": "done", "data": { …和非流式的返回一样… }}
```

出错时最后一行是 `{"t": "error", "status": 403, "detail": "…"}`。

## 7. 示例

```bash
curl -s https://companywiki.tolead.com/api/ask \
  -H "Authorization: Bearer $KB_KEY" -H "Content-Type: application/json" \
  -d '{"q": "超过 30 天的订单怎么退款?"}'
```

```python
import requests

KB = "https://companywiki.tolead.com"
H = {"Authorization": "Bearer kbk_xxxxxxxx"}

r = requests.post(f"{KB}/api/ask", json={"q": "超过 30 天的订单怎么退款?"}, headers=H, timeout=120)
print(r.json()["answer"])

# 流式
with requests.post(f"{KB}/api/ask", json={"q": "…", "stream": True}, headers=H, stream=True, timeout=300) as r:
    for line in r.iter_lines():
        ev = __import__("json").loads(line)
        if ev["t"] == "delta":
            print(ev["text"], end="", flush=True)
```

## 8. 在自己的 agent 里用(MCP)

不想开网页,可以把知识库接进自己的 agent(Claude Code、Claude 桌面版、Cursor 等支持 MCP 的客户端),在它的对话框里直接查询和修改。

- 地址:`https://companywiki.tolead.com/mcp`(MCP 的 Streamable HTTP 方式)
- 认证:请求头 `Authorization: Bearer kbk_xxxxxxxx`,就是第 1 节的 API 密钥;只认密钥,不走网页登录
- 权限 = 你的角色,和网页、接口完全一致

Claude Code:

```bash
claude mcp add --transport http company-wiki https://companywiki.tolead.com/mcp --header "Authorization: Bearer kbk_xxxxxxxx"
```

配置文件里能直接写远程地址的客户端(Cursor 等):

```json
{"mcpServers": {"company-wiki": {"url": "https://companywiki.tolead.com/mcp", "headers": {"Authorization": "Bearer kbk_xxxxxxxx"}}}}
```

配置文件里只能写本地命令的客户端(如 Claude 桌面版的 `claude_desktop_config.json`),用 `mcp-remote` 转接(需要本机有 Node.js):

```json
{"mcpServers": {"company-wiki": {"command": "npx", "args": ["-y", "mcp-remote", "https://companywiki.tolead.com/mcp", "--header", "Authorization: Bearer kbk_xxxxxxxx"]}}}
```

接上之后 agent 能用的工具:

| 工具 | 做什么 |
|---|---|
| `ask_kb` | 向知识库提问,AI 查完库再回答,带出处(等同 `POST /api/ask`) |
| `search_kb` | 检索文档,不调 AI |
| `read_doc` | 读一篇文档的全文和它的人工补充 |
| `save_note` | 记一条知识条目:纠正或补充某张表、字段、接口的含义 | <!--role:trainer-->
| `train_kb` | 用一句话让知识库的 AI 去改知识(等同训练模式) | <!--role:trainer-->
| `save_doc` | 整篇覆盖一篇已有文档(版本对不上会拒绝,不会覆盖别人的修改) | <!--role:trainer-->

注意:
- 密钥只放在 agent 的请求头里,由你电脑上的客户端直接发给知识库;你的 IP、账号和密钥不会进入 agent 背后的模型。前提是别把密钥贴进对话,也别让 agent 读存着密钥的配置文件。
- 密钥等同你的账号,不要写进会提交到代码仓库的配置文件(如项目里的 `.mcp.json`)。
- 工具返回的文档内容会进入你所用 agent 背后的模型服务;平台的脱敏只管平台自己调用模型的那部分。知识条目的记录人账号不会随结果带出去。

<!--role:admin-->
## 9. 管理员接口

| 接口 | 说明 |
|---|---|
| `GET /api/users` | 账号列表(含在线数) |
| `POST /api/users` | 新建 `{"username", "password", "role"}` 或改角色 `{"username", "role"}` |
| `POST /api/users/logout` | 强制下线 `{"username"}`:作废他的所有登录和 API 密钥 |
| `POST /api/users/delete` | 删除账号 `{"username"}` |
| `POST /api/refresh` | 立即按数据库表结构 / 接口文档刷新「系统/」下的文档 |
| `GET /api/datasources` | 数据源状态 |
<!--/role-->
