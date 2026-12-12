"""Web app (FastAPI + uvicorn) — the single server for the platform.

Key properties:
  * real login (kb.auth) — identity is trustworthy, so owner/approval/attribution
    actually mean something;
  * a process-wide write lock so concurrent git commits don't race on index.lock;
  * optimistic concurrency on save (base-hash check) so two editors can't silently
    clobber each other.

Storage: git + markdown (no database). Run single-worker behind a reverse proxy
that terminates TLS. See README → 部署.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
import threading
import uuid
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute

from . import auth, commands, config, export, extract, graph, lint, llm, memory, oq, permissions, vcs
from . import kernel as K
from . import workspace as ws
from .frontmatter import load, parse

WEB = Path(__file__).parent / "web" / "index.html"
COOKIE = "kb_session"
GIT_LOCK = vcs.GIT_LOCK  # 共享的进程级写锁(见 vcs.GIT_LOCK):AI 命令在锁外算 LLM、只锁 git 写段


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _badge(status: str) -> str:
    s = str(status).lower()
    return "🟢" if s == "frozen" else ("🔵" if s == "reviewed" else "🟡")


def _has_blocking_q(workspace: ws.Workspace, doc_path: Path) -> bool:
    """这篇文档自己的问题集里,有没有未解决的阻塞性开放问题。"""
    for qf in workspace.question_files_for(doc_path):
        q = load(qf)
        if bool(q.get("blocks_freeze", True)) and str(q.get("status", "open")) not in ("resolved", "wont_confirm", "answered"):
            return True
    return False


def _effective_status(workspace: ws.Workspace, path: Path, doc) -> str:
    """自动判定信任等级:Frozen(已冻结)/ Reviewed(lint 全绿 + 无阻塞问题,待冻结)/ Draft。
    人不手填,由内容+本文档问题集自动算(DESIGN §3)。契约/canonical 无此流程,沿用 frontmatter。"""
    fm = str(doc.get("status", "Draft"))
    if fm.lower() == "frozen":
        return "Frozen"
    if _doc_type(path) in ("经验", "工程转化", "调研"):
        if _has_blocking_q(workspace, path):
            return "Draft"
        if not any(f.level == "error" for f in lint.lint_path(path, workspace)):
            return "Reviewed"
        return "Draft"
    return fm


def _media_type(name: str) -> str:
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    return {
        ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".mp4": "video/mp4", ".mov": "video/quicktime",
        ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
        ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
        ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".csv": "text/csv; charset=utf-8",
    }.get(ext, "application/octet-stream")


def _doc_type(path: Path) -> str:
    if path.name == "经验.md":
        return "经验"
    if path.name == "工程转化.md":
        return "工程转化"
    if path.name == "调研.md":
        return "调研"
    if "contracts" in str(path):
        return "契约"
    return "canonical"


def _answer_text(body: str) -> str:
    """文末 '## 答案' 之后的正文(作答内容)。"""
    if "## 答案" not in body:
        return ""
    return body.split("## 答案", 1)[1].strip()


def _title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("# ").strip() or fallback
        if s and not s.startswith("<!--"):
            return s[:40]
    return fallback


def _body_gist(body: str, limit: int = 120) -> str:
    """取正文里第一段"人话",给星图 hover 摘要用(跳过标题/引用/代码块/表格/注释)。"""
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ">", "---", "```", "|", "<!--", "$ref", "@contract")):
            continue
        s = re.sub(r"\[\[src:[^\]]+\]\]", "", s)          # 去掉溯源锚点标记
        s = re.sub(r"[*_`#\[\]]", "", s).strip()
        if len(s) >= 4:
            return s[:limit] + ("…" if len(s) > limit else "")
    return ""


def _node_hover(workspace: ws.Workspace, nid: str, kind: str) -> dict:
    """给星图节点补 title + summary,让鼠标悬停能看到对应文档/概念的摘要。"""
    try:
        if kind in ("Experience", "Engineering", "Research") and nid.endswith(".md"):
            p = workspace.root / nid
            if p.exists():
                doc = load(p)
                fm = doc.frontmatter
                title = str(fm.get("title") or Path(nid).parent.name or nid)
                summary = str(fm.get("summary") or "").strip() or _body_gist(doc.body)
                return {"title": title, "summary": summary, "status": str(fm.get("status") or "")}
        if kind == "Contract":
            cf = workspace.contracts_dir / f"{nid}.md"
            if cf.exists():
                doc = load(cf)
                summary = str(doc.frontmatter.get("summary") or "").strip() or _body_gist(doc.body)
                return {"title": f"共享契约 · {nid}", "summary": summary}
            return {"title": f"共享契约 · {nid}", "summary": "（契约文件缺失）"}
        if kind == "Decision":
            return {"title": f"决策锚点 · {nid}", "summary": "canonical 决策点 —— 经验/工程转化挂载于此"}
        if kind == "Person":
            return {"title": nid, "summary": "贡献者 / 相关人"}
    except Exception:
        pass
    return {"title": nid, "summary": "未声明的引用 —— 需在 entities.md 或契约中声明"}


def create_app(workspace: ws.Workspace) -> FastAPI:
    app = FastAPI(title="企业知识库平台", docs_url=None, redoc_url=None, openapi_url=None)
    root = workspace.root
    cfg = config.load("web", root)
    kernel = K.boot(cfg)                         # 装配插件:模型适配器 / 会话日志 / 权限 / LLM 管线
    # 默认配置:种入管理员账号(默认 admin/0086,可用 KB_ADMIN_PASSWORD 覆盖)。免"首次登录建管理员"。
    auth.ensure_default_admin(root, password=cfg.admin_password)
    commands.migrate_flat_questions(workspace)   # 旧扁平问题集 → 各文档独立问题集(幂等)
    INVITE_CODE = cfg.invite_code                # 注册邀请码

    # --- auth plumbing ---
    async def current_user(request: Request) -> str:
        """全站唯一的鉴权收口:验身份 → 按路由查权限表 → 设置调用上下文(LLM 管线据此记日志/判权限)。
        必须是 async:这样 contextvar 设在请求任务里,之后在线程池跑的同步端点才看得到。
        业务 handler 里不再写角色判断(owner 细则除外)。"""
        token = request.cookies.get(COOKIE)
        user = auth.verify_token(root, token) if token else None
        if not user or not auth.user_exists(root, user):
            raise HTTPException(status_code=401, detail="未登录")
        role = auth.get_role(root, user)
        route = request.scope.get("route")
        d = permissions.check_route(role, request.method, getattr(route, "path", request.url.path))
        if not d.allow:
            raise HTTPException(status_code=403, detail=d.reason)
        K.CALL_CTX.set(K.CallCtx(user=user, role=role, origin="web"))
        return user

    def abspath(rel: str) -> Path:
        p = (root / rel).resolve()
        if root not in p.parents and p != root:
            raise HTTPException(400, "路径越界")
        return p

    def require_owner(p: Path, user: str, action: str = "操作") -> None:
        """owner 本人或管理员才能改这篇文档的东西(与 merge/freeze/删除一致)。"""
        owner = str(load(p).frontmatter.get("owner", "")) if p.exists() and p.suffix == ".md" else ""
        if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
            raise HTTPException(403, f"只有 owner『{owner or '?'}』或管理员能{action}")

    # --- static SPA ---
    @app.get("/", response_class=HTMLResponse)
    def index():
        return WEB.read_text(encoding="utf-8")

    @app.get("/vendor/{name}")
    def vendor(name: str):
        """本地自带的前端依赖(如 three.js 打包的 WebGL 星系),离线可用、不走 CDN。"""
        from fastapi.responses import FileResponse
        vdir = (WEB.parent / "vendor").resolve()
        p = (vdir / name).resolve()
        if p.parent != vdir or not p.exists():   # 只允许 vendor 目录下的文件,防目录穿越
            raise HTTPException(404, "not found")
        # no-cache:浏览器每次带 ETag 重新验证,重打包后无需手动强刷
        return FileResponse(p, media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    # --- auth endpoints ---
    @app.get("/api/state")
    def state(request: Request):
        token = request.cookies.get(COOKIE)
        user = auth.verify_token(root, token) if token else None
        return {
            "authenticated": bool(user),
            "user": user,
            "role": auth.get_role(root, user) if user else None,
            "caps": permissions.caps(auth.get_role(root, user)) if user else [],
            "workspace": str(root),
            "llm_available": llm.available(),
            "git": vcs.is_repo(root),
        }

    @app.post("/api/register")
    def register(response: Response, body: dict = Body(...)):
        """凭邀请码自助注册,默认是使用者(viewer,只读+问答);要改知识需管理员升为训练者。注册成功即登录。"""
        if (body.get("invite_code") or "").strip() != INVITE_CODE:
            raise HTTPException(403, "邀请码不正确")
        username, pw = (body.get("username") or "").strip(), body.get("password") or ""
        if not username or len(pw) < 4:
            raise HTTPException(400, "用户名必填,密码至少 4 位")
        if auth.user_exists(root, username):
            raise HTTPException(409, f"用户名『{username}』已存在,请直接登录或换一个")
        auth.add_user(root, username, pw, role="viewer")
        token = auth.make_token(root, username)
        response.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=auth.SESSION_TTL)
        return {"ok": True, "user": username, "role": "viewer"}

    @app.post("/api/login")
    def login(response: Response, body: dict = Body(...)):
        role = auth.verify_login(root, body.get("username", ""), body.get("password", ""))
        if not role:
            raise HTTPException(401, "用户名或密码错误")
        token = auth.make_token(root, body["username"])
        response.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=auth.SESSION_TTL)
        return {"ok": True, "user": body["username"], "role": role}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(user: str = Depends(current_user)):
        role = auth.get_role(root, user)
        return {"user": user, "role": role, "caps": permissions.caps(role), "llm_available": llm.available()}

    # --- docs (read) ---
    @app.get("/api/docs")
    def docs(user: str = Depends(current_user)):
        out = []
        canon = sorted((root / "canonical").glob("*.md")) if (root / "canonical").exists() else []
        for path in (workspace.experience_docs() + workspace.engineering_docs()
                     + workspace.research_docs() + workspace.contract_files() + canon):
            doc = load(path)
            status = _effective_status(workspace, path, doc)  # 自动判定 Draft/Reviewed/Frozen
            is_dir = ws.is_unit_doc(path)
            slug = path.parent.name if is_dir else path.stem
            out.append({
                "path": workspace.rel(path), "type": _doc_type(path), "slug": slug,
                "title": str(doc.get("title") or "").strip() or (slug if is_dir else _title(doc.body, path.stem)),
                "status": status, "owner": doc.get("owner", ""), "badge": _badge(status),
                "folder": str(doc.get("folder", "") or ""),   # 归档文件夹(类型下分组)
                "updated": path.stat().st_mtime,              # 侧栏显示「owner · 更新时间」
            })
        return {"docs": out, "folders": workspace.load_folders()}

    @app.get("/api/doc")
    def doc(path: str, user: str = Depends(current_user)):
        p = abspath(path)
        is_dir = ws.is_unit_doc(p)
        slug = p.parent.name if is_dir else p.stem
        d = load(p)
        status = _effective_status(workspace, p, d)
        qs = []
        for qf in workspace.question_files_for(p):
            qd = load(qf)
            st = str(qd.get("status", "open"))
            qs.append({"id": qf.stem, "question": _title(qd.body, qf.stem),
                       "status": st, "source_person": qd.get("source_person", ""),
                       "blocks_freeze": bool(qd.get("blocks_freeze", True)),
                       "raised_by_user": str(qd.get("raised_by_user", "") or ""),
                       "answer": _answer_text(qd.body) if st in ("answered", "resolved") else "",
                       "answered_by": qd.get("assignee", "") or ""})
        hist = [vars(c) for c in vcs.history(root, path)] if vcs.is_repo(root) else []
        return {"path": path, "type": _doc_type(p), "slug": slug,
                "title": str(d.frontmatter.get("title") or "").strip() or slug,   # 显示标题(可 owner 重命名);slug 仍是稳定 id
                "owner": str(d.frontmatter.get("owner", "")),
                "is_admin": auth.get_role(root, user) == "admin",
                "chat_history": commands.load_chat(workspace, user, path),
                "sources": commands.load_sources(workspace, p),   # 原始依据(raw)清单 —— 溯源底账
                "note": commands.get_note(workspace, p),          # 说明.md(人填的 raw 上下文)
                "frontmatter": d.frontmatter, "body": d.body,
                "raw": d.render(), "content_hash": _hash(d.render()), "status": status, "badge": _badge(status),
                "read_only": False,
                "lint": [{"level": f.level, "message": f.message} for f in lint.lint_path(p, workspace)],
                "questions": qs, "history": hist,
                "related": memory.related_anchors(workspace, d),
                "gate": vars(oq.gate(workspace, p)) if _doc_type(p) in ("经验", "工程转化") else None}

    @app.get("/api/diff")
    def diff(path: str, a: str | None = None, b: str | None = None, rev: str | None = None,
             user: str = Depends(current_user)):
        if rev:  # 某次提交改了什么(vs 父提交/空树)—— 原始文本 diff,不调 LLM、不烧 token
            raw = vcs.diff_commit(root, workspace.rel(abspath(path)), rev) if vcs.is_repo(root) else ""
            return {"raw": raw, "semantic": "", "available": False}
        return commands.semantic_diff(workspace, abspath(path), a, b)

    @app.get("/api/export", response_class=PlainTextResponse)
    def export_spec(slug: str, download: int = 0, user: str = Depends(current_user)):
        text = export.export(workspace, abspath(f"工程转化/{slug}/工程转化.md"))
        headers = {}
        if download:   # 让浏览器下载为 .md 而不是在标签页里打开
            from urllib.parse import quote
            fn = quote(f"{slug}-spec.md")
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{fn}"
        return PlainTextResponse(text, headers=headers, media_type="text/markdown; charset=utf-8")

    @app.get("/api/graph")
    def graph_report(user: str = Depends(current_user)):
        g = graph.build(workspace)
        data = g.to_dict()
        for n in data["nodes"]:
            n.update(_node_hover(workspace, n["id"], n["kind"]))
        return {"report": graph.report(workspace, g), **data}

    @app.get("/api/questions")
    def questions(user: str = Depends(current_user)):
        out = []
        for qf in workspace.question_files():
            qd = load(qf)
            out.append({"id": qf.stem, "question": _title(qd.body, qf.stem),
                        "status": str(qd.get("status", "open")), "type": qd.get("question_type", ""),
                        "source_person": qd.get("source_person", "")})
        s = oq.sync(workspace)
        return {"questions": out, "consistent": s.ok, "report": s.report()}

    @app.get("/api/deleted")
    def deleted(user: str = Depends(current_user)):
        return {"deleted": workspace.deleted_doc_units()}

    @app.get("/api/similar")   # 去重卡:创建"第一屏"查已有相似文档(确定性,无 LLM)
    def similar(slug: str = "", claim: str = "", anchor: str = "", user: str = Depends(current_user)):
        return {"similar": memory.similar_docs(workspace, slug=slug, claim=claim, anchor=anchor)}

    @app.post("/api/restore")
    def restore_doc(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            if not any(u["path"] == body["path"] for u in workspace.deleted_doc_units()):
                raise HTTPException(410, "该文档不在可恢复列表中(可能已超 30 天被自动清除,或已恢复)")
            rev = vcs.restore(root, body["path"], author=user)
        return {"ok": True, "restored": body["path"], "from": rev[:8]}

    @app.post("/api/restore_to")
    def restore_to(body: dict = Body(...), user: str = Depends(current_user)):
        """把文档还原到某个历史版本(前向还原,不改写历史)。owner/管理员可操作。"""
        with GIT_LOCK:
            p = abspath(body["path"])
            if not p.exists():
                raise HTTPException(404, "文档不存在")
            owner = str(load(p).frontmatter.get("owner", "")) if p.suffix == ".md" else ""
            if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
                raise HTTPException(403, f"只有 owner『{owner or '?'}』或管理员能还原历史版本")
            new_rev = vcs.restore_to(root, workspace.rel(p), body["rev"], author=user)
        return {"ok": True, "rev": new_rev[:8], "changed": bool(new_rev)}

    # --- writes (locked; identity from session, not client) ---
    @app.post("/api/save")
    def save(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            p = abspath(body["path"])
            current = _hash(load(p).render()) if p.exists() else None
            base = body.get("base_hash")
            if base and current and base != current:
                raise HTTPException(409, "别人已经改过这篇了,请刷新后重新编辑(避免覆盖)")
            raw = body["raw"]
            if p.exists() and p.suffix == ".md":   # 定稿后的文档被改了 → 状态回到 Draft
                old, new = load(p), parse(raw)
                if str(old.get("status", "")).lower() == "frozen" and new.body != old.body:
                    commands.unfreeze_on_edit(new.frontmatter)
                    raw = new.render()
            body = {**body, "raw": raw}
            p.write_text(raw, encoding="utf-8")
            if vcs.is_repo(root):
                vcs.snapshot(root, [body["path"]], f"edit {body['path']} (by {user})", author=user)
            return {"ok": True, "content_hash": _hash(body["raw"])}

    @app.post("/api/compile")
    def compile_(body: dict = Body(...), user: str = Depends(current_user)):
        # 不在此持锁:compile_spec 内部只锁"写盘+提交",LLM 在锁外跑(不阻塞别人保存)
        out = commands.compile_spec(workspace, body["slug"], body.get("out_slug"),
                                    src_type=body.get("src_type", "经验"))
        return {"ok": True, "path": workspace.rel(out), "llm": llm.available()}

    @app.post("/api/critic")
    def critic(body: dict = Body(...), user: str = Depends(current_user)):
        return commands.critic(workspace, body["slug"])   # 完整性检测:只读 + LLM,不写 git,无需锁

    @app.post("/api/chat")
    def chat(body: dict = Body(...), user: str = Depends(current_user)):
        return commands.chat(workspace, body["path"], body.get("messages", []), user=user, web=bool(body.get("web")))

    @app.post("/api/chat/edit")
    def chat_edit(body: dict = Body(...), user: str = Depends(current_user)):
        """训练者通过对话修改知识:AI 给出精确替换 → 直接写入并提交(署名=当前用户)。权限表限 trainer 以上。"""
        return commands.chat_edit(workspace, body["path"], body.get("text", ""), user)

    @app.post("/api/chat/clear")
    def chat_clear(body: dict = Body(...), user: str = Depends(current_user)):
        commands.clear_chat(workspace, user, body["path"])
        return {"ok": True}

    @app.post("/api/extract")
    def extract_file(body: dict = Body(...), user: str = Depends(current_user)):
        try:
            data = base64.b64decode(body.get("b64", ""))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"文件解码失败: {e}")
        text = extract.extract_text(body.get("filename", ""), data)
        return {"text": text, "chars": len(text)}

    @app.post("/api/draft")
    def draft(body: dict = Body(...), user: str = Depends(current_user)):
        # 唯一临时文件:端点不再持锁,共享文件名会被并发起草互相覆盖 → 每次用独立名,用完即删
        kbdir = root / ".kb"; kbdir.mkdir(parents=True, exist_ok=True)
        tmp = kbdir / f"draft_source_{uuid.uuid4().hex}.txt"
        tmp.write_text(body["text"], encoding="utf-8")
        try:
            fn = commands.draft_research if body.get("type") == "调研" else commands.draft  # 调研=更轻的骨架
            out = fn(workspace, tmp, body["slug"], user, folder=body.get("folder", ""))     # 命令内部只锁 git 写段
        finally:
            tmp.unlink(missing_ok=True)
        return {"ok": True, "path": workspace.rel(out), "llm": llm.available()}

    @app.post("/api/doc/shell")
    def doc_shell(body: dict = Body(...), user: str = Depends(current_user)):
        """建空壳知识文档(不调 AI),供"原始依据优先"流程:先建壳 → 传 raw+说明 → 提取。"""
        try:
            out = commands.create_shell(workspace, body.get("type", "经验"), body.get("slug", ""),
                                        user, folder=body.get("folder", ""))
        except FileExistsError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "path": workspace.rel(out)}

    @app.post("/api/folder/new")
    def folder_new(body: dict = Body(...), user: str = Depends(current_user)):
        """登记一个归档文件夹(允许空、可嵌套 父/子);记录创建者。"""
        with GIT_LOCK:
            try:
                commands.create_folder(workspace, body.get("type", ""), body.get("path", body.get("name", "")), user)
            except FileExistsError as e:
                raise HTTPException(409, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        return {"ok": True}

    @app.post("/api/folder/delete")
    def folder_delete(body: dict = Body(...), user: str = Depends(current_user)):
        """删除文件夹(含子文件夹);里面文档移回根。仅创建者 / 管理员。"""
        with GIT_LOCK:
            try:
                commands.delete_folder(workspace, body.get("type", ""), body.get("path", ""),
                                       user, is_admin=auth.get_role(root, user) == "admin")
            except PermissionError as e:
                raise HTTPException(403, str(e))
            except FileNotFoundError as e:
                raise HTTPException(404, str(e))
        return {"ok": True}

    @app.post("/api/folder/rename")
    def folder_rename(body: dict = Body(...), user: str = Depends(current_user)):
        """重命名文件夹(含子文件夹与归入其中的文档)。仅创建者 / 管理员。"""
        with GIT_LOCK:
            try:
                res = commands.rename_folder(workspace, body.get("type", ""), body.get("path", ""),
                                             body.get("name", ""), user, is_admin=auth.get_role(root, user) == "admin")
            except PermissionError as e:
                raise HTTPException(403, str(e))
            except FileNotFoundError as e:
                raise HTTPException(404, str(e))
            except FileExistsError as e:
                raise HTTPException(409, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        return {"ok": True, **res}

    @app.post("/api/doc/rename")
    def doc_rename(body: dict = Body(...), user: str = Depends(current_user)):
        """重命名文档显示标题(frontmatter title,不动磁盘/版本)。仅 owner / 管理员。"""
        with GIT_LOCK:
            p = abspath(body["path"])
            try:
                res = commands.rename_doc(workspace, p, body.get("title", ""),
                                          user, is_admin=auth.get_role(root, user) == "admin")
            except PermissionError as e:
                raise HTTPException(403, str(e))
            except FileNotFoundError as e:
                raise HTTPException(404, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        return {"ok": True, **res}

    @app.post("/api/doc/move")
    def doc_move(body: dict = Body(...), user: str = Depends(current_user)):
        """把文档归入/移出某归档文件夹(改 frontmatter,不动磁盘路径)。owner/管理员可操作。"""
        with GIT_LOCK:
            p = abspath(body["path"])
            owner = str(load(p).frontmatter.get("owner", "")) if p.suffix == ".md" else ""
            if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
                raise HTTPException(403, "只有 owner 本人或管理员能归档这篇文档")
            commands.set_doc_folder(workspace, p, body.get("folder", ""), user)
        return {"ok": True}

    # --- 建议关联:系统自动发现"该连的关系",人一键采纳才写回文档 ---
    @app.get("/api/link/suggest")
    def link_suggest(path: str, user: str = Depends(current_user)):
        """给这篇文档推荐候选关联(决策锚点 / 相关文档),确定性、无 LLM、只推荐不落库。"""
        try:
            return commands.suggest_links(workspace, abspath(path))
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))

    @app.post("/api/link/anchor")
    def link_anchor_ep(body: dict = Body(...), user: str = Depends(current_user)):
        """采纳"挂到决策锚点":写 entities: 一行并提交。owner / 管理员。"""
        try:
            res = commands.link_anchor(workspace, abspath(body["path"]), body.get("anchor", ""),
                                       user, is_admin=auth.get_role(root, user) == "admin")
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, **res}

    @app.post("/api/link/doc")
    def link_doc_ep(body: dict = Body(...), user: str = Depends(current_user)):
        """采纳"关联相关文档":写 related: 一行并提交。owner / 管理员。"""
        try:
            res = commands.link_doc(workspace, abspath(body["path"]), body.get("target", ""),
                                    user, is_admin=auth.get_role(root, user) == "admin")
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, **res}

    # --- 原始依据(raw)+ 说明:知识文档的证据来源(溯源)---
    @app.post("/api/raw/upload")
    async def raw_upload(path: str = Form(...), note: str = Form(""),
                         file: UploadFile = File(...), user: str = Depends(current_user)):
        """上传一份 raw 原始依据到该文档(字节进 blob store,登记进 sources.json)。owner/管理员。"""
        p = abspath(path)
        require_owner(p, user, "上传原始依据")
        data = await file.read()
        try:
            entry = commands.add_raw(workspace, p, file.filename or "file", data, user, note=note)
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "entry": entry}

    @app.get("/api/raw/file")
    def raw_file(path: str, name: str, user: str = Depends(current_user)):
        """取回一份 raw 原件(浏览器内联预览:PDF/图/视频)。"""
        p = abspath(path)
        try:
            data = workspace.blobs.get(workspace.blob_ns(p), name)
        except (FileNotFoundError, NotImplementedError) as e:
            raise HTTPException(404, f"原始文件不可取:{e}")
        from urllib.parse import quote
        cd = f"inline; filename*=UTF-8''{quote(name)}"
        return Response(content=data, media_type=_media_type(name), headers={"Content-Disposition": cd})

    @app.post("/api/raw/delete")
    def raw_delete(body: dict = Body(...), user: str = Depends(current_user)):
        p = abspath(body["path"])
        require_owner(p, user, "删除原始依据")
        try:
            commands.remove_raw(workspace, p, body["name"], user)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        return {"ok": True}

    @app.post("/api/raw/extract")
    def raw_extract(body: dict = Body(...), user: str = Depends(current_user)):
        """从原始依据(raw)+ 说明提炼带溯源锚点的知识正文,写入文档。owner/管理员。LLM 在命令内锁外跑。"""
        p = abspath(body["path"])
        require_owner(p, user, "从原始依据提取")
        try:
            return {"ok": True, **commands.extract_from_raw(workspace, p, user)}
        except (ValueError, RuntimeError, FileNotFoundError) as e:
            raise HTTPException(400, str(e))

    @app.get("/api/note")
    def get_note(path: str, user: str = Depends(current_user)):
        return {"note": commands.get_note(workspace, abspath(path))}

    @app.post("/api/note")
    def set_note(body: dict = Body(...), user: str = Depends(current_user)):
        p = abspath(body["path"])
        require_owner(p, user, "编辑说明")
        commands.set_note(workspace, p, body.get("text", ""), user)
        return {"ok": True}

    @app.post("/api/insight")
    def insight(body: dict = Body(...), user: str = Depends(current_user)):
        """全篇洞察:AI 摘要 + 可完善建议(只读)。"""
        return commands.insight(workspace, abspath(body["path"]))

    @app.get("/api/version")
    def version(user: str = Depends(current_user)):
        """新鲜度令牌 = git HEAD。变了 = 库里有别人的改动,前端据此刷新。极轻。"""
        return {"v": vcs.current_rev(root) if (vcs.is_repo(root) and vcs.has_commits(root)) else ""}

    @app.get("/api/search")
    def search(q: str = "", user: str = Depends(current_user)):
        """全库检索:每篇文档一行(取最匹配段落做预览),不堆同篇多个章节。纯检索、零 token。"""
        return {"docs": commands.search_docs(workspace, q)}

    @app.post("/api/ask")
    def ask(body: dict = Body(...), user: str = Depends(current_user)):
        """问知识库:跨文档 BM25 取上下文 → LLM 按出处作答(不写 git,无需锁)。"""
        return commands.ask_kb(workspace, body.get("q", ""), user)

    @app.post("/api/contract/new")
    def new_contract(body: dict = Body(...), user: str = Depends(current_user)):
        """新建共享契约(对齐文件),供 spec 用 @contract:<id> 引用、导出时内联。"""
        with GIT_LOCK:
            try:
                out = commands.create_contract(workspace, body.get("slug", ""), user, body.get("summary", ""), folder=body.get("folder", ""))
            except FileExistsError as e:
                raise HTTPException(409, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        return {"ok": True, "path": workspace.rel(out)}

    @app.post("/api/canonical/new")
    def new_canonical(body: dict = Body(...), user: str = Depends(current_user)):
        """新建 canonical 决策锚点页。"""
        with GIT_LOCK:
            try:
                out = commands.create_canonical(workspace, body.get("slug", ""), user, body.get("summary", ""), folder=body.get("folder", ""))
            except FileExistsError as e:
                raise HTTPException(409, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        return {"ok": True, "path": workspace.rel(out)}

    @app.post("/api/deposit")
    def deposit(body: dict = Body(...), user: str = Depends(current_user)):
        p = abspath(body["path"])
        owner = str(load(p).frontmatter.get("owner", "")) if p.exists() else ""   # 读,不需锁
        if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
            raise HTTPException(403, f"只有 owner『{owner or '?'}』或管理员能沉淀进文档")
        return commands.deposit(workspace, p, body["qid"])   # 命令内部只锁 git 写段(含矛盾检查的 LLM 在锁外)

    @app.post("/api/freeze")
    def freeze(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            p = abspath(body["path"])
            if not p.exists():
                raise HTTPException(404, "文档不存在")
            owner = str(load(p).frontmatter.get("owner", "")) if p.suffix == ".md" else ""
            if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
                raise HTTPException(403, f"只有 owner『{owner or '?'}』或管理员能定稿(🟢 = owner 具名担保)")
            return commands.freeze(workspace, p, user)

    @app.post("/api/oq/new")
    def oq_new(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            qid = oq.new(workspace, abspath(body["path"]), body["question"],
                         qtype=body.get("type", "experience"), source_person=body.get("source_person", ""),
                         raised_by_user=user, blocks=not body.get("non_blocking"))
        return {"ok": True, "qid": qid}

    @app.post("/api/oq/delete")
    def oq_delete(body: dict = Body(...), user: str = Depends(current_user)):
        """删除提问:owner / 发起人 / 管理员 可删。同时移除正文里的 OQ 锚点。"""
        with GIT_LOCK:
            p = abspath(body["path"])
            qid = body["qid"]
            qf = workspace.question_path_for(p, qid)
            if not qf.exists():
                raise HTTPException(404, "提问不存在")
            owner = str(load(p).frontmatter.get("owner", "")) if p.exists() else ""
            raiser = str(load(qf).get("raised_by_user", "") or "")
            if not (auth.get_role(root, user) == "admin" or user == owner or user == raiser):
                raise HTTPException(403, "只有 owner、发起人或管理员能删除该提问")
            qf.unlink()
            if p.exists():   # 去掉正文里的 OQ 锚点,避免孤儿
                d = load(p)
                import re as _re
                nb = _re.sub(rf"<!--\s*OQ:{_re.escape(qid)}\b[^>]*-->\s*", "", d.body)
                if nb != d.body:
                    from .frontmatter import Document
                    Document(path=p, frontmatter=d.frontmatter, body=nb).save()
            if vcs.is_repo(root):
                vcs.snapshot(root, [workspace.rel(p.parent)], f"delete question {qid} from {workspace.rel(p)} (by {user})", author=user)
        return {"ok": True}

    @app.post("/api/oq/answer")
    def oq_answer(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            qf = workspace.question_path_for(abspath(body["path"]), body["qid"])
            if not qf.exists():
                raise HTTPException(404, "问题不存在")
            qd = load(qf)
            marker = "## 答案"
            if marker in qd.body:
                idx = qd.body.index(marker)
                qd.body = qd.body[: idx + len(marker)] + "\n" + body["answer"].strip() + "\n"
            else:
                qd.body = qd.body.rstrip() + f"\n\n## 答案\n{body['answer'].strip()}\n"
            qd.frontmatter["status"] = "answered"
            qd.frontmatter["assignee"] = user
            qd.save()
        return {"ok": True}

    @app.post("/api/delete")
    def delete_doc(body: dict = Body(...), user: str = Depends(current_user)):
        with GIT_LOCK:
            p = abspath(body["path"])
            if not p.exists():
                raise HTTPException(404, "文档不存在")
            owner = str(load(p).frontmatter.get("owner", "")) if p.suffix == ".md" else ""
            if not (auth.get_role(root, user) == "admin" or (owner and owner == user)):
                raise HTTPException(403, f"只有 owner『{owner or '?'}』本人或管理员能删除这篇文档")
            # dir-doc(经验/工程转化)删整个目录;单文件(契约/canonical)删文件
            if ws.is_unit_doc(p):
                rel = workspace.rel(p.parent)
                shutil.rmtree(p.parent)
            else:
                rel = workspace.rel(p)
                p.unlink()
            if vcs.is_repo(root):
                vcs.snapshot(root, [rel], f"delete {rel} (by {user})", author=user)
            return {"ok": True, "deleted": rel}

    # --- 管理(权限表限 admin)---
    @app.post("/api/apikey")
    def apikey(body: dict = Body(...), user: str = Depends(current_user)):
        """接入/更换 API key:写配置 patch 层(.kb/config.yaml,0600)并热重建模型适配器。不再写 os.environ。"""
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
        """生效配置及每个键来自哪一层(密钥打码)。"""
        return {"config": config.load("web", root).dump(), "plugins": kernel.plugins}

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

    # turn our domain errors into clean 4xx JSON instead of 500s
    @app.exception_handler(ValueError)
    def _value_err(request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(FileNotFoundError)
    def _nf_err(request: Request, exc: FileNotFoundError):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(PermissionError)
    def _perm_err(request: Request, exc: PermissionError):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(K.Denied)
    def _denied(request: Request, exc: K.Denied):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(Exception)
    def _any_err(request: Request, exc: Exception):
        # 把真实错误暴露给前端(否则只是空白的 HTTP 500),同时打到服务端日志
        import traceback
        traceback.print_exc()
        return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=500)

    # 默认拒:每条路由必须在权限表里定级(或显式列为公开),且受保护路由必须挂了 current_user。漏一条 → 起不来。
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        guarded = any(d.call is current_user for d in r.dependant.dependencies)
        for m in r.methods - {"HEAD", "OPTIONS"}:
            key = (m, r.path)
            if key in permissions.PUBLIC:
                continue
            if key not in permissions.ROUTE_MIN_ROLE:
                raise RuntimeError(f"路由未定级,拒绝启动: {m} {r.path}(在 kb/permissions.py 的权限表里给它一个最低角色)")
            if not guarded:
                raise RuntimeError(f"路由未挂鉴权依赖,拒绝启动: {m} {r.path}")

    return app


def get_app() -> FastAPI:
    """Factory for `uvicorn kb.app:get_app --factory`(热加载用)。

    reload 子进程会重新 import 本模块并调用本工厂,因此它必须从 KB_WORKSPACE
    环境变量(由 run() 在开启 reload 时设好)重新发现工作区,并**自行加载 .env**
    (reload 子进程不走 CLI 的 _load_dotenv,不加载就会丢掉 ANTHROPIC_API_KEY)。
    """
    ws.load_dotenv()
    return create_app(ws.discover())


def run(workspace: ws.Workspace, host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    import os

    import uvicorn

    mode = "热加载开发模式" if reload else "生产模式"
    print(f"知识库平台({mode})启动: http://{host}:{port}")
    print(f"工作区: {workspace.root}")
    print(f"LLM: {'可用 ✓' if llm.available() else '未接入(设 ANTHROPIC_API_KEY,或管理员在界面接入)'}")
    print(f"git 版本引擎: {'就绪 ✓' if vcs.is_repo(workspace.root) else '未初始化(先 git init)'}")
    if not auth.has_users(workspace.root):
        print("⚠ 还没有用户 — 首次打开网页会引导你创建管理员账号(或用 `kb users add`)。")

    if reload:
        # reload 用 import-string + factory;子进程靠 KB_WORKSPACE 找工作区
        os.environ["KB_WORKSPACE"] = str(workspace.root)
        print("↻ 热加载已开启:改 kb/*.py 自动重启(改 index.html 刷新浏览器即可)。")
        print("  注意:reload 模式下界面里粘贴的 API key 不跨重启,请改用 ANTHROPIC_API_KEY 环境变量。")
        uvicorn.run("kb.app:get_app", factory=True, host=host, port=port,
                    reload=True, reload_dirs=[str(Path(__file__).parent)])
    else:
        uvicorn.run(create_app(workspace), host=host, port=port, workers=1)
