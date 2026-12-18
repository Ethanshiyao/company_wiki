"""Web 服务(FastAPI,单进程)。

  * 鉴权只在一处:current_user 依赖 —— 验身份 → 按权限表查路由 → 设置调用上下文(CALL_CTX)。
  * 每条路由必须在 kb/permissions.py 定级且挂了 current_user,否则应用拒绝启动(默认拒)。
  * 业务都在 kb/docs.py(读写)与 kb/assistant.py(AI);这里只做 HTTP 适配。
"""

from __future__ import annotations

import base64
import contextvars
import gzip
import hashlib
import json
import re
import queue
import threading
import time
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute

from . import agent, apitool, assistant, attext, auth, config, docs, llm, mailer, mcp, notes, permissions, refresh, search, sessionlog, sqltool, uploads
from . import kernel as K
from . import workspace as ws

WEB = Path(__file__).parent / "web" / "index.html"
COOKIE = "kb_session"

_MEDIA = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".gif": "image/gif", ".webp": "image/webp", ".mp4": "video/mp4", ".mov": "video/quicktime",
          ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
          ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".csv": "text/csv; charset=utf-8"}


_RANK = {"viewer": 0, "trainer": 1, "admin": 2}
_ROLE_CN = {"viewer": "使用者", "trainer": "训练者", "admin": "管理员"}


def apidoc_for(role: str, md: str) -> str:
    """接口文档只留这个角色能用的部分。
    标记:单独一行 <!--role:X--> … <!--/role--> 包一段;行尾 <!--role:X--> 只管这一行。"""
    rank, out, block = _RANK.get(role, 0), [], None
    for line in md.splitlines():
        m = re.fullmatch(r"\s*<!--role:(\w+)-->\s*", line)
        if m:
            block = m.group(1); continue
        if line.strip() == "<!--/role-->":
            block = None; continue
        tail = re.search(r"\s*<!--role:(\w+)-->\s*$", line)
        need = tail.group(1) if tail else block
        if need and _RANK.get(need, 9) > rank:
            continue
        out.append(line[:tail.start()] if tail else line)
    n = iter(range(1, 100))                     # 删掉整节后重新编号,避免 4 → 6 跳号
    text = re.sub(r"^## \d+\. ", lambda _: f"## {next(n)}. ", "\n".join(out) + "\n", flags=re.M)
    note = f"\n> 下面只列出你的角色(**{_ROLE_CN.get(role, role)}**)能调用的接口。\n"
    return re.sub(r"\n", "\n" + note, text, count=1)


def create_app(workspace: ws.Workspace) -> FastAPI:
    app = FastAPI(title="企业知识库平台", docs_url=None, redoc_url=None, openapi_url=None)
    w, root = workspace, workspace.root
    cfg = config.load("web", root)
    kernel = K.boot(cfg)
    w.db.create_schema()          # 幂等:新实例自动建表
    docs.ensure_business(w)       # KB_SYSTEMS 里配的系统:建好 业务/<系统名>
    auth.ensure_default_admin(root, password=cfg.admin_password)
    threading.Thread(target=search.tokens, args=("预热分词词典",), daemon=True).start()   # 首次提问省掉 ~0.5s 词典加载

    # 凭证和账号只能在网页登录后管理:否则泄露的密钥能自己再生成新密钥/新管理员账号,删了旧密钥也收不回
    WEB_ONLY = {"/api/keys", "/api/users", "/api/users/delete", "/api/apikey"}

    async def current_user(request: Request) -> str:
        """必须是 async:contextvar 设在请求任务里,之后在线程池跑的同步端点才看得到。"""
        authz = request.headers.get("authorization", "")
        if authz[:7].lower() == "bearer ":                       # 脚本/程序:API 密钥
            user, origin = auth.verify_api_key(root, authz[7:].strip()), "api"
        else:                                                    # 浏览器:登录 cookie
            token = request.cookies.get(COOKIE)
            user, origin = (auth.verify_token(root, token) if token else None), "web"
        if not user or not auth.user_exists(root, user):
            raise HTTPException(401, "未登录或 API 密钥无效")
        role = auth.get_role(root, user)
        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)
        d = permissions.check_route(role, request.method, path)
        if not d.allow:
            raise HTTPException(403, d.reason)
        if origin == "api" and request.method == "POST" and path in WEB_ONLY:
            raise HTTPException(403, "API 密钥不能生成密钥、管理账号或改模型 key,请在网页登录后操作")
        K.CALL_CTX.set(K.CallCtx(user=user, role=role, origin=origin))
        return user

    def _writer(user: str) -> bool:
        return permissions.at_least(auth.get_role(root, user), "trainer")

    # --- MCP:让各人自己的 agent(Claude Code、Claude 桌面版、Cursor …)直接查询和修改知识库 ---
    def _mcp_tools(user: str) -> list[mcp.Tool]:
        """工具直接调下面网页接口的同一批函数:权限、脱敏、日志都是同一套。"""
        S = {"type": "string"}
        HIST = {"type": "array", "description": "接着上一轮说时才给:之前几轮的问答,按时间顺序", "items": {
            "type": "object", "properties": {"q": S, "a": S}, "required": ["q", "a"]}}
        need = lambda path: permissions.ROUTE_MIN_ROLE[("POST", path)]    # noqa: E731 — 和网页接口同一张权限表

        def answer(r: dict) -> str:
            src = "\n".join(f"[{i}] {s['title']} ({s['path']})" for i, s in enumerate(r.get("sources") or [], 1))
            done = "\n".join(f"已修改: {e['path']} {e.get('rev', '')}".rstrip() for e in r.get("edits") or [])
            head = r.get("answer") or "(AI 暂时不可用,下面是检索到的相关文档)"
            return "\n\n".join(x for x in (head, done, "出处:\n" + src if src else "") if x)

        def t_search(a):
            hits = do_search(a["query"], user)["hits"]
            return mcp.anon("\n\n".join(f"{h['title']} · {h.get('heading', '')} ({h['path']})\n{h.get('snippet', '')}" for h in hits)) or "没有命中"

        def t_read(a):
            d = doc(a["path"], user)
            live_ = [n for n in d["notes"] if n["status"] in ("active", "review")]
            return f"# {d['title']}\npath: {d['path']}\ncontent_hash: {d['content_hash']}\n\n{d['body']}" + mcp.anon(notes.section(live_, d["path"]))

        def t_save_note(a):
            nid = note_save({"targets": a["targets"], "body": a["body"], "replaces": a.get("replaces")}, user)["id"]
            return f"已记为知识条目 #{nid},立即对所有人生效"

        def t_save_doc(a):
            r = save({"path": a["path"], "body": a["body"], "base_hash": a["base_hash"]}, user)
            if isinstance(r, JSONResponse):
                raise ValueError("这篇文档刚被别人改过,没有覆盖。请重新 read_doc 拿到最新内容和 content_hash,合并后再保存")
            return f"已保存,版本 {r['rev']},新的 content_hash: {r['content_hash']}"

        return [
            mcp.Tool("ask_kb", "向公司知识库提问。AI 会检索文档、表结构、接口说明,必要时只读查业务数据库,然后回答并给出处。"
                               "业务规则、流程、字段含义、数据口径这类问题优先用它。",
                     {"question": S, "history": HIST}, ["question"], "viewer",
                     lambda a: answer(ask({"q": a["question"], "history": a.get("history")}, user))),
            mcp.Tool("search_kb", "在知识库里检索文档(不调用 AI,快)。返回命中的文档路径、标题和片段。",
                     {"query": S}, ["query"], "viewer", t_search),
            mcp.Tool("read_doc", "读一篇文档的全文,连同人确认过的「人工补充」。同时返回 content_hash(save_doc 时要用)。",
                     {"path": {"type": "string", "description": "文档路径,如 业务/CBS/退款流程.md(来自 search_kb 或 ask_kb 的出处)"}},
                     ["path"], "viewer", t_read),
            mcp.Tool("save_note", "记一条知识条目:对某张表、某个字段、某个接口或某篇文档的纠正或补充(如「pay_status=2 表示已全额退款」)。"
                                  "立即对所有人生效,刷新不会冲掉。一条只说一件事。",
                     {"targets": {"type": "array", "items": S, "description": "挂在哪些对象上:文档路径,针对字段写成 路径#字段名"},
                      "body": S, "replaces": {"type": "integer", "description": "要取代的旧条目编号(read_doc 里的 #N),没有就不填"}},
                     ["targets", "body"], need("/api/note"), t_save_note),
            mcp.Tool("train_kb", "用一句话让知识库的 AI 去修改知识:它自己找到该改的文档或对象,改完报告改了什么。"
                                 "给它一整份材料入库时,它会先回一份归档方案;同意的话再调一次,在 history 里带上上一轮的问答,并说「按你的方案执行」。",
                     {"instruction": S, "history": HIST}, ["instruction"], "trainer",
                     lambda a: answer(ask({"q": a["instruction"], "mode": "edit", "history": a.get("history")}, user))),
            mcp.Tool("save_doc", "整篇覆盖一篇已有文档的正文。先 read_doc 拿到 content_hash 作为 base_hash;别人刚改过会拒绝,不会覆盖。"
                                 "不要用在「系统/」下的自动文档上(刷新会重写),对它们的纠正用 save_note。",
                     {"path": S, "body": {"type": "string", "description": "完整的新正文(Markdown)"}, "base_hash": S},
                     ["path", "body", "base_hash"], need("/api/save"), t_save_doc),
        ]

    @app.post("/mcp")
    def mcp_endpoint(request: Request, body=Body(...), user: str = Depends(current_user)):
        if request.headers.get("authorization", "")[:7].lower() != "bearer ":     # 只认 API 密钥,不认浏览器 cookie(防跨站借用登录态)
            raise HTTPException(401, "MCP 端点需要 API 密钥: Authorization: Bearer kbk_…")
        tools, role = _mcp_tools(user), auth.get_role(root, user)
        out = [r for m in (body if isinstance(body, list) else [body]) if (r := mcp.handle(m, tools, role)) is not None]
        if not out:
            return Response(status_code=202)                                       # 只有通知:收到即可
        return JSONResponse(out if isinstance(body, list) else out[0])

    # --- 静态 ---
    @app.get("/", response_class=HTMLResponse)
    def index():
        return WEB.read_text(encoding="utf-8")

    _gz: dict[str, bytes] = {}          # etag → gzip 后的内容(只留最新几份)
    _boot = format(time.time_ns(), "x")  # 每次启动不同:升级后浏览器旧缓存的星图不会被 304 沿用

    def _cached(request: Request, etag: str, build, media: str) -> Response:
        h = {"ETag": etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=h)
        if etag not in _gz:
            if len(_gz) > 8:
                _gz.clear()
            _gz[etag] = gzip.compress(build(), 6)
        if "gzip" in request.headers.get("accept-encoding", ""):
            return Response(_gz[etag], media_type=media, headers=h | {"Content-Encoding": "gzip"})
        return Response(gzip.decompress(_gz[etag]), media_type=media, headers=h)

    @app.get("/vendor/{name}")
    def vendor(name: str, request: Request):
        vdir = (WEB.parent / "vendor").resolve()
        p = (vdir / name).resolve()
        if p.parent != vdir or not p.exists():
            raise HTTPException(404, "not found")
        st = p.stat()
        if p.suffix != ".js":                     # 图片本身已压缩,原样给
            return FileResponse(p, headers={"Cache-Control": "no-cache"})
        return _cached(request, f'"v{st.st_mtime_ns}-{st.st_size}"', lambda: p.read_bytes(), "application/javascript")

    # --- 账号 ---
    def _login(request: Request, response: Response, user: str) -> None:
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"   # nginx 后面也认
        response.set_cookie(COOKIE, auth.make_token(root, user), httponly=True, samesite="lax",
                            secure=https, max_age=auth.SESSION_TTL)

    @app.get("/api/state")
    def state(request: Request):
        token = request.cookies.get(COOKIE)
        user = auth.verify_token(root, token) if token else None
        role = auth.get_role(root, user) if user else None
        return {"authenticated": bool(user), "user": user, "role": role,
                "caps": permissions.caps(role) if user else [], "llm_available": llm.available(),
                "avatar": bool(user and w.db.one("SELECT 1 FROM kb_settings WHERE k = ?", (_av_key(user),)))}

    def _email(raw) -> str:
        e = auth.normalize_email(raw, cfg.email_domain)      # 不是公司邮箱 → ValueError → 400
        if auth.user_exists(root, e):
            raise HTTPException(409, "这个邮箱已经注册过,请直接登录")   # 一个邮箱只能注册一个账号
        return e

    @app.post("/api/register/code")
    def register_code(body: dict = Body(...)):
        """给公司邮箱发 6 位验证码。"""
        if not mailer.configured(cfg):
            raise HTTPException(503, "管理员还没有配置发信邮箱(KB_SMTP_*),暂时无法注册")
        email = _email(body.get("email"))
        code = auth.issue_code(root, email)
        try:
            mailer.send(cfg, email, "企业知识库注册验证码",
                        f"你的验证码是 {code},{auth.CODE_TTL // 60} 分钟内有效。\n如果不是你本人操作,请忽略这封邮件。")
        except Exception as e:  # noqa: BLE001 —— 发信失败不能留下一个用户收不到的码
            auth.drop_code(root, email)
            raise HTTPException(502, f"验证码发送失败:{type(e).__name__} {str(e)[:200]}".strip()) from e
        return {"ok": True, "ttl": auth.CODE_TTL, "cooldown": auth.CODE_COOLDOWN}

    @app.post("/api/register")
    def register(request: Request, response: Response, body: dict = Body(...)):
        """邮箱 + 验证码 + 密码注册;账号名就是邮箱,默认是使用者(只读 + 问答)。"""
        email, pw = _email(body.get("email")), body.get("password") or ""
        if len(pw) < 8:
            raise HTTPException(400, "密码至少 8 位")
        auth.check_code(root, email, body.get("code", ""))
        if auth.user_exists(root, email):                     # 两个窗口同时注册
            raise HTTPException(409, "这个邮箱已经注册过,请直接登录")
        auth.add_user(root, email, pw, role="viewer")
        _login(request, response, email)
        return {"ok": True, "user": email, "role": "viewer"}

    @app.post("/api/login")
    def login(request: Request, response: Response, body: dict = Body(...)):
        name = (body.get("username") or "").strip()
        name = name.lower() if "@" in name else name           # 邮箱不分大小写
        if "@" not in name and not auth.user_exists(root, name):  # 只填邮箱前缀:补上公司域名
            name = f"{name.lower()}@{cfg.email_domain.lower()}"
        role = auth.verify_login(root, name, body.get("password", ""))
        if not role:
            raise HTTPException(401, "账号或密码错误")
        _login(request, response, name)
        return {"ok": True, "user": name, "role": role}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        auth.revoke_token(root, request.cookies.get(COOKIE))   # 服务器端作废,cookie 被人拿走也没用了
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(user: str = Depends(current_user)):
        role = auth.get_role(root, user)
        return {"user": user, "role": role, "caps": permissions.caps(role), "llm_available": llm.available()}

    # --- 知识条目(训练者的修正/补充)与关联 ---
    @app.get("/api/notes")
    def notes_list(status: str = "", user: str = Depends(current_user)):
        ns, writer = notes.listing(w, status), _writer(user)
        return {"notes": ns if writer else [n for n in ns if n["status"] != "suggest"],     # AI 建议和缺口只给训练者看
                "report": refresh.change_report(w), "gaps": notes.gaps(w) if writer else []}

    @app.get("/api/notes/pending")
    def notes_pending(user: str = Depends(current_user)):
        return notes.pending(w)

    @app.post("/api/note/confirm")
    def note_confirm(body: dict = Body(...), user: str = Depends(current_user)):
        try:
            notes.confirm(w, int(body.get("id") or 0), user, body.get("body") or "")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @app.post("/api/gap/delete")
    def gap_delete(body: dict = Body(...), user: str = Depends(current_user)):
        notes.gap_drop(w, int(body.get("id") or 0))
        return {"ok": True}

    @app.post("/api/note")
    def note_save(body: dict = Body(...), user: str = Depends(current_user)):
        try:
            return {"id": notes.save(w, body.get("targets") or [], body.get("body", ""), user, body.get("replaces"))}
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/note/status")
    def note_status(body: dict = Body(...), user: str = Depends(current_user)):
        try:
            notes.set_status(w, int(body.get("id") or 0), body.get("status", ""), body.get("reason") or f"{user} 操作", user)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @app.post("/api/link/delete")
    def link_delete(body: dict = Body(...), user: str = Depends(current_user)):
        notes.unlink(w, body.get("a", ""), body.get("b", ""))
        return {"ok": True}

    # --- 头像:前端裁成小图(≤60KB 的 jpeg/png/webp data URL)存 kb_settings ---
    def _av_key(u: str) -> str:
        return "av:" + hashlib.sha1(u.encode()).hexdigest()

    @app.get("/api/avatar")
    def avatar_get(u: str, request: Request, user: str = Depends(current_user)):
        r = w.db.one("SELECT v FROM kb_settings WHERE k = ?", (_av_key(u),))
        if not r:
            raise HTTPException(404, "no avatar")
        head, b64 = r[0].split(",", 1)
        etag = '"a' + hashlib.sha1(b64.encode()).hexdigest()[:16] + '"'
        h = {"ETag": etag, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=h)
        return Response(base64.b64decode(b64), media_type=head[5:].split(";")[0], headers=h)

    @app.post("/api/avatar")
    def avatar_set(body: dict = Body(...), user: str = Depends(current_user)):
        data = str(body.get("data") or "")
        k = _av_key(user)
        with w.db.tx():
            w.db.q("DELETE FROM kb_settings WHERE k = ?", (k,))
            if data:
                m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", data)
                if not m or len(data) > 60000:
                    raise HTTPException(400, "头像需为 jpeg/png/webp,且不超过 45KB")
                base64.b64decode(m.group(2), validate=True)
                w.db.q("INSERT INTO kb_settings (k, v) VALUES (?, ?)", (k, data))
        return {"ok": True}

    # --- 自己的 API 密钥 + 接口文档 ---
    @app.get("/api/keys")
    def keys_list(user: str = Depends(current_user)):
        return {"keys": auth.list_api_keys(root, user)}

    @app.post("/api/keys")
    def keys_create(body: dict = Body(...), user: str = Depends(current_user)):
        """生成一把新密钥。明文只返回这一次,丢了只能删掉重建。"""
        return auth.create_api_key(root, user, body.get("name", ""))

    @app.post("/api/keys/delete")
    def keys_delete(body: dict = Body(...), user: str = Depends(current_user)):
        if not auth.delete_api_key(root, user, body.get("id", "")):
            raise HTTPException(404, "没有这把密钥")
        return {"ok": True}

    @app.get("/api/apidoc")
    def apidoc(user: str = Depends(current_user)):
        return {"body": apidoc_for(K.CALL_CTX.get().role, (WEB.parent / "API.md").read_text(encoding="utf-8"))}

    # --- 读 ---
    @app.get("/api/tree")
    def tree(user: str = Depends(current_user)):
        return docs.tree(w)

    @app.get("/api/doc")
    def doc(path: str, user: str = Depends(current_user)):
        d = docs.get(w, path)
        if not _writer(user):
            d["notes"] = [n for n in d["notes"] if n["status"] != "suggest"]
        return d | {"chat_history": assistant.history(w, user, path)}

    @app.get("/api/diff")
    def diff(path: str, rev: str, user: str = Depends(current_user)):
        return {"diff": docs.diff(w, path, rev)}

    @app.get("/api/graph")
    def graph(request: Request, user: str = Depends(current_user)):
        # 星图对所有人一样;按写入版本号缓存,没人改过就 304,不再每次重读上千篇正文
        return _cached(request, f'"g{_boot}-{w.db.version()}"', lambda: json.dumps(docs.graph(w), ensure_ascii=False).encode(), "application/json")

    @app.get("/api/search")
    def do_search(q: str, user: str = Depends(current_user)):
        return {"hits": search.search(w, q, k=12, per_doc=True)}

    @app.get("/api/version")
    def version(user: str = Depends(current_user)):
        """新鲜度令牌:每次写入 +1,变了 = 有人改过东西,前端据此刷新。"""
        return {"v": w.db.version()}

    @app.get("/api/attachment")
    def attachment(path: str, name: str, user: str = Depends(current_user)):
        p = docs.attachment_path(w, path, name)
        return FileResponse(p, media_type=_MEDIA.get(p.suffix.lower(), "application/octet-stream"),
                            filename=p.name, content_disposition_type="inline")

    # --- AI ---
    def _maybe_stream(body: dict, fn):
        """body.stream=true → NDJSON 流:{"t":"step"|"tool"|"delta",...} 若干行,最后一行 {"t":"done","data":结果} 或 {"t":"error"}。
        工作在后台线程里跑(带着本请求的调用上下文),事件经队列交给响应生成器。"""
        if not body.get("stream"):
            return fn()
        q: queue.Queue = queue.Queue()

        def work():
            K.STREAM.set(q.put)
            try:
                q.put({"t": "done", "data": fn()})
            except HTTPException as e:
                q.put({"t": "error", "status": e.status_code, "detail": e.detail})
            except Exception as e:  # noqa: BLE001 — 流已经开始,错误只能作为一行事件交给前端
                q.put({"t": "error", "status": 500, "detail": f"{type(e).__name__}: {e}"})

        threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True).start()

        def lines():
            while True:
                ev = q.get()
                yield json.dumps(ev, ensure_ascii=False, default=str) + "\n"
                if ev["t"] in ("done", "error"):
                    return
        return StreamingResponse(lines(), media_type="application/x-ndjson", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/ask")
    def ask(body: dict = Body(...), user: str = Depends(current_user)):
        mode = _mode(body, user)
        run = str(body.get("run") or "")[:64]
        return _maybe_stream(body, lambda: assistant.ask(w, body.get("q", ""), user, mode, history=body.get("history"), run=run,
                                                         files=body.get("files")))

    @app.post("/api/upload")
    async def upload(file: UploadFile = File(...), user: str = Depends(current_user)):
        """随对话上传的文件:暂存,返回 id;发消息时把 id 放进 files。"""
        try:
            return uploads.put(w, user, file.filename or "file", await file.read())
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/ask/inject")
    def ask_inject(body: dict = Body(...), user: str = Depends(current_user)):
        """回答进行中又说了一句:并进那次运行(只能并进自己的);已经答完则返回 ok=False,前端当成新问题接着问。"""
        text = (body.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "内容为空")
        ok = agent.inject(user, str(body.get("run") or ""), text)
        if ok:
            sessionlog.SessionLog(root).append(user, "session.user_message", {"mode": "inject", "chars": len(text)}, session="ask")
        return {"ok": ok}

    def _mode(body: dict, user: str) -> str:
        """训练模式只给训练者和管理员;使用者传 edit 直接 403(前端也不显示这个按钮)。"""
        if body.get("mode") != "edit":
            return "ask"
        if not permissions.check_purpose(auth.get_role(root, user), "chat_edit").allow:
            raise HTTPException(403, "训练模式只对训练者和管理员开放")
        return "edit"

    @app.post("/api/chat")
    def chat(body: dict = Body(...), user: str = Depends(current_user)):
        mode = _mode(body, user)
        return _maybe_stream(body, lambda: assistant.chat(w, body.get("path", ""), body.get("text", ""), user, mode, files=body.get("files")))

    @app.post("/api/chat/clear")
    def chat_clear(body: dict = Body(...), user: str = Depends(current_user)):
        assistant.clear(w, user, body.get("path", ""))
        return {"ok": True}

    # --- 写(训练者)---
    @app.post("/api/save")
    def save(body: dict = Body(...), user: str = Depends(current_user)):
        try:
            return docs.save(w, body["path"], body.get("body", ""), body.get("base_hash", ""), user)
        except docs.Conflict as e:
            return JSONResponse({"detail": str(e), "current": e.current}, status_code=409)

    @app.post("/api/doc/new")
    def doc_new(body: dict = Body(...), user: str = Depends(current_user)):
        return {"path": docs.create(w, body.get("folder", ""), body.get("title", ""), user)}

    @app.post("/api/doc/rename")
    def doc_rename(body: dict = Body(...), user: str = Depends(current_user)):
        docs.rename(w, body["path"], body.get("title", ""), user)
        return {"ok": True}

    @app.post("/api/doc/move")
    def doc_move(body: dict = Body(...), user: str = Depends(current_user)):
        return {"path": docs.move(w, body["path"], body.get("folder", ""), user)}

    @app.post("/api/doc/delete")
    def doc_delete(body: dict = Body(...), user: str = Depends(current_user)):
        docs.delete(w, body["path"], user)
        return {"ok": True}

    @app.get("/api/deleted")
    def deleted(user: str = Depends(current_user)):
        return {"items": docs.trash(w)}

    @app.post("/api/restore")
    def restore(body: dict = Body(...), user: str = Depends(current_user)):
        docs.restore(w, body["path"], user)
        return {"ok": True}

    @app.post("/api/restore_to")
    def restore_to(body: dict = Body(...), user: str = Depends(current_user)):
        return {"rev": docs.restore_to(w, body["path"], body["rev"], user)}

    @app.post("/api/folder/new")
    def folder_new(body: dict = Body(...), user: str = Depends(current_user)):
        docs.folder_new(w, body.get("path", ""), user)
        return {"ok": True}

    @app.post("/api/folder/rename")
    def folder_rename(body: dict = Body(...), user: str = Depends(current_user)):
        return {"path": docs.folder_rename(w, body["path"], body.get("name", ""), user)}

    @app.post("/api/folder/delete")
    def folder_delete(body: dict = Body(...), user: str = Depends(current_user)):
        docs.folder_delete(w, body["path"], user)
        return {"ok": True}

    @app.post("/api/attachment/upload")
    def attachment_upload(path: str = Form(...), file: UploadFile = File(...), user: str = Depends(current_user)):
        data = file.file.read()
        try:
            out = docs.attach(w, path, file.filename or "file", data)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        a = attext.index(w, path, out["name"], data)          # 解析成文字(图片、扫描件走模型识图):进检索、给 AI 读
        return {**out, "how": a["how"], "err": a["err"], "chars": len(a["text"])}

    @app.post("/api/attachment/delete")
    def attachment_delete(body: dict = Body(...), user: str = Depends(current_user)):
        docs.detach(w, body["path"], body["name"])
        return {"ok": True}

    # --- 管理员 ---
    @app.post("/api/apikey")
    def apikey(body: dict = Body(...), user: str = Depends(current_user)):
        key = (body.get("key") or "").strip()
        if key:
            from .providers.model_anthropic import AnthropicAdapter
            config.write_patch(root, api_key=key)
            kernel.provide("model", AnthropicAdapter(key, cfg.model), replace=True)
        return {"llm_available": llm.available()}

    @app.get("/api/llm/check")
    def llm_check(user: str = Depends(current_user)):
        return llm.check()

    @app.get("/api/config")
    def config_dump(user: str = Depends(current_user)):
        return {"config": config.load("web", root).dump(), "plugins": kernel.plugins}

    @app.get("/api/datasources")
    def datasources(user: str = Depends(current_user)):
        c = kernel.cfg
        return {"mysql": sqltool.configured(), "openapi": apitool.urls(), "refresh_hours": c.refresh_hours,
                "redaction_enforce": c.redaction_enforce, "refresh": refresh.status(w)}

    @app.post("/api/refresh")
    def refresh_now(user: str = Depends(current_user)):
        """后台跑(全量解读要几十分钟,不能挂着请求);进度看 /api/datasources 的 refresh。"""
        if refresh.STATUS["running"]:
            raise HTTPException(409, "正在刷新中,稍后再试")

        def bg():
            try:
                refresh.run(w)
            except Exception as e:  # noqa: BLE001
                print(f"[refresh] 失败: {type(e).__name__}: {e}")
        threading.Thread(target=bg, name="kb-refresh-now", daemon=True).start()
        return {"started": True}

    @app.on_event("startup")
    def _start_refresh():
        refresh.start_scheduler(w)

    @app.get("/api/users")
    def users_list(user: str = Depends(current_user)):
        return {"users": auth.dashboard(root), "days": 7}

    @app.post("/api/users")
    def users_upsert(body: dict = Body(...), user: str = Depends(current_user)):
        """建账号(给 password)或改角色(只给 role)。"""
        name, role, pw = (body.get("username") or "").strip(), body.get("role") or "viewer", body.get("password") or ""
        name = name.lower() if "@" in name else name           # 邮箱账号统一小写,防止大小写不同重复建号
        if not name:
            raise HTTPException(400, "用户名必填")
        if role not in permissions.ROLES:
            raise HTTPException(400, f"未知角色: {role}")
        if auth.user_exists(root, name) and not pw:
            auth.set_role(root, name, role)
        else:
            if len(pw) < 4:
                raise HTTPException(400, "新建账号需给密码(至少 4 位)")
            auth.add_user(root, name, pw, role=role)
        return {"ok": True, "username": name, "role": role}

    @app.post("/api/users/logout")
    def users_logout(body: dict = Body(...), user: str = Depends(current_user)):
        """强制下线:作废这个账号的全部登录(账号保留,重新登录即可)。"""
        return {"ok": True, "revoked": auth.revoke_user(root, body.get("username", ""))}

    @app.post("/api/users/delete")
    def users_delete(body: dict = Body(...), user: str = Depends(current_user)):
        if body.get("username") == user:
            raise HTTPException(400, "不能删除自己")
        auth.delete_user(root, body.get("username", ""))
        return {"ok": True}

    # --- 错误 → 干净的 4xx ---
    for exc, code in ((ValueError, 400), (PermissionError, 403), (K.Denied, 403),
                      (FileNotFoundError, 404)):
        app.add_exception_handler(exc, lambda r, e, code=code: JSONResponse({"detail": str(e)}, status_code=code))

    @app.exception_handler(Exception)
    def _any(request: Request, exc: Exception):
        import traceback
        traceback.print_exc()
        return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)

    # 默认拒:每条路由必须定级(或显式公开),受保护路由必须挂 current_user。漏一条 → 起不来。
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        guarded = any(d.call is current_user for d in r.dependant.dependencies)
        for m in r.methods - {"HEAD", "OPTIONS"}:
            if (m, r.path) in permissions.PUBLIC:
                continue
            if (m, r.path) not in permissions.ROUTE_MIN_ROLE:
                raise RuntimeError(f"路由未定级,拒绝启动: {m} {r.path}(在 kb/permissions.py 给它一个最低角色)")
            if not guarded:
                raise RuntimeError(f"路由未挂鉴权依赖,拒绝启动: {m} {r.path}")
    return app


def get_app() -> FastAPI:
    """uvicorn --factory 用(热加载子进程靠 KB_WORKSPACE 找工作区,并自行加载 .env)。"""
    ws.load_dotenv()
    return create_app(ws.discover())


def run(workspace: ws.Workspace, host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    import os

    import uvicorn
    print(f"知识库平台启动: http://{host}:{port}\n存储: {workspace.db.label()}\n本地目录: {workspace.root}")
    print(f"LLM: {'可用' if llm.available() else '未接入(设 ANTHROPIC_API_KEY,或管理员在界面接入)'}")
    if reload:
        os.environ["KB_WORKSPACE"] = str(workspace.root)
        uvicorn.run("kb.app:get_app", factory=True, host=host, port=port, reload=True,
                    reload_dirs=[str(Path(__file__).parent)])
    else:
        uvicorn.run(create_app(workspace), host=host, port=port, workers=1)
