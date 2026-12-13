"""Web 服务(FastAPI,单进程)。

  * 鉴权只在一处:current_user 依赖 —— 验身份 → 按权限表查路由 → 设置调用上下文(CALL_CTX)。
  * 每条路由必须在 kb/permissions.py 定级且挂了 current_user,否则应用拒绝启动(默认拒)。
  * 业务都在 kb/docs.py(读写)与 kb/assistant.py(AI);这里只做 HTTP 适配。
"""

from __future__ import annotations

import contextvars
import json
import queue
import threading
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute

from . import apitool, assistant, auth, config, docs, llm, permissions, refresh, search, sqltool
from . import kernel as K
from . import workspace as ws

WEB = Path(__file__).parent / "web" / "index.html"
COOKIE = "kb_session"

_MEDIA = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".gif": "image/gif", ".webp": "image/webp", ".mp4": "video/mp4", ".mov": "video/quicktime",
          ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
          ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8", ".csv": "text/csv; charset=utf-8"}


def create_app(workspace: ws.Workspace) -> FastAPI:
    app = FastAPI(title="企业知识库平台", docs_url=None, redoc_url=None, openapi_url=None)
    w, root = workspace, workspace.root
    cfg = config.load("web", root)
    kernel = K.boot(cfg)
    w.db.create_schema()          # 幂等:新实例自动建表
    auth.ensure_default_admin(root, password=cfg.admin_password)
    threading.Thread(target=search.tokens, args=("预热分词词典",), daemon=True).start()   # 首次提问省掉 ~0.5s 词典加载

    async def current_user(request: Request) -> str:
        """必须是 async:contextvar 设在请求任务里,之后在线程池跑的同步端点才看得到。"""
        token = request.cookies.get(COOKIE)
        user = auth.verify_token(root, token) if token else None
        if not user or not auth.user_exists(root, user):
            raise HTTPException(401, "未登录")
        role = auth.get_role(root, user)
        route = request.scope.get("route")
        d = permissions.check_route(role, request.method, getattr(route, "path", request.url.path))
        if not d.allow:
            raise HTTPException(403, d.reason)
        K.CALL_CTX.set(K.CallCtx(user=user, role=role, origin="web"))
        return user

    # --- 静态 ---
    @app.get("/", response_class=HTMLResponse)
    def index():
        return WEB.read_text(encoding="utf-8")

    @app.get("/vendor/{name}")
    def vendor(name: str):
        vdir = (WEB.parent / "vendor").resolve()
        p = (vdir / name).resolve()
        if p.parent != vdir or not p.exists():
            raise HTTPException(404, "not found")
        return FileResponse(p, headers={"Cache-Control": "no-cache"})   # 按扩展名推断类型(js / jpg)

    # --- 账号 ---
    def _login(response: Response, user: str) -> None:
        response.set_cookie(COOKIE, auth.make_token(root, user), httponly=True, samesite="lax", max_age=auth.SESSION_TTL)

    @app.get("/api/state")
    def state(request: Request):
        token = request.cookies.get(COOKIE)
        user = auth.verify_token(root, token) if token else None
        role = auth.get_role(root, user) if user else None
        return {"authenticated": bool(user), "user": user, "role": role,
                "caps": permissions.caps(role) if user else [], "llm_available": llm.available()}

    @app.post("/api/register")
    def register(response: Response, body: dict = Body(...)):
        """凭邀请码自助注册,默认是使用者(只读 + 问答)。"""
        if (body.get("invite_code") or "").strip() != cfg.invite_code:
            raise HTTPException(403, "邀请码不正确")
        name, pw = (body.get("username") or "").strip(), body.get("password") or ""
        if not name or len(pw) < 4:
            raise HTTPException(400, "用户名必填,密码至少 4 位")
        if auth.user_exists(root, name):
            raise HTTPException(409, f"用户名『{name}』已存在")
        auth.add_user(root, name, pw, role="viewer")
        _login(response, name)
        return {"ok": True, "user": name, "role": "viewer"}

    @app.post("/api/login")
    def login(response: Response, body: dict = Body(...)):
        role = auth.verify_login(root, body.get("username", ""), body.get("password", ""))
        if not role:
            raise HTTPException(401, "用户名或密码错误")
        _login(response, body["username"])
        return {"ok": True, "user": body["username"], "role": role}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(user: str = Depends(current_user)):
        role = auth.get_role(root, user)
        return {"user": user, "role": role, "caps": permissions.caps(role), "llm_available": llm.available()}

    # --- 读 ---
    @app.get("/api/tree")
    def tree(user: str = Depends(current_user)):
        return docs.tree(w)

    @app.get("/api/doc")
    def doc(path: str, user: str = Depends(current_user)):
        return docs.get(w, path) | {"chat_history": assistant.history(w, user, path)}

    @app.get("/api/diff")
    def diff(path: str, rev: str, user: str = Depends(current_user)):
        return {"diff": docs.diff(w, path, rev)}

    @app.get("/api/graph")
    def graph(user: str = Depends(current_user)):
        return docs.graph(w)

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
        return _maybe_stream(body, lambda: assistant.ask(w, body.get("q", ""), user, mode, history=body.get("history")))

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
        return _maybe_stream(body, lambda: assistant.chat(w, body.get("path", ""), body.get("text", ""), user, mode))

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
    async def attachment_upload(path: str = Form(...), file: UploadFile = File(...), user: str = Depends(current_user)):
        return docs.attach(w, path, file.filename or "file", await file.read())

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
                "redaction_enforce": c.redaction_enforce}

    @app.post("/api/refresh")
    def refresh_now(user: str = Depends(current_user)):
        return refresh.run(w)

    @app.on_event("startup")
    def _start_refresh():
        refresh.start_scheduler(w)

    @app.get("/api/users")
    def users_list(user: str = Depends(current_user)):
        return {"users": [{"username": n, "role": auth.norm_role(i.get("role"))}
                          for n, i in sorted(auth.load_users(root).items())]}

    @app.post("/api/users")
    def users_upsert(body: dict = Body(...), user: str = Depends(current_user)):
        """建账号(给 password)或改角色(只给 role)。"""
        name, role, pw = (body.get("username") or "").strip(), body.get("role") or "viewer", body.get("password") or ""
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
