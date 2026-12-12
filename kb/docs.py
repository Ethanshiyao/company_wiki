"""知识文档的全部读写:文件夹 + Markdown 文档 + 附件 + 修改历史 + 回收站 + 星图数据。

文档 = 一个 .md 文件,frontmatter 只放 title / owner(系统维护);正文就是 Markdown。
每次写入 = 一个署名 git 提交(锁内只做 读-改-写-提交,不调模型)。
"""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

from . import blobstore, extract, vcs
from . import workspace as ws
from .frontmatter import Document, load, parse

TRASH_DAYS = 30


class Conflict(Exception):
    """保存时文档已被别人改过(乐观锁)。"""

    def __init__(self, current: dict):
        super().__init__("这篇文档在你编辑期间被别人改过了")
        self.current = current


def content_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def title_of(doc: Document, p: Path) -> str:
    t = str(doc.get("title") or "").strip()
    if t:
        return t
    m = re.search(r"(?m)^#\s+(.+)$", doc.body)
    return m.group(1).strip() if m else p.stem


def gist(body: str, limit: int = 120) -> str:
    """正文第一段「人话」,给星图悬停摘要和检索预览用。"""
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ">", "---", "```", "|", "<!--")):
            continue
        s = re.sub(r"[*_`#\[\]]", "", s).strip()
        if len(s) >= 4:
            return s[:limit] + ("…" if len(s) > limit else "")
    return ""


def _folder(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _commit(w: ws.Workspace, paths: list[str], msg: str, user: str) -> str:
    if not vcs.is_repo(w.root):
        return ""
    return vcs.snapshot(w.root, paths, f"{msg} (by {user})", author=user)


def _doc_path(w: ws.Workspace, rel: str) -> Path:
    p = w.resolve(rel)
    if p.suffix != ".md":
        raise PermissionError(f"不是文档: {rel}")
    if not p.exists():
        raise FileNotFoundError(f"文档不存在: {rel}")
    return p


def _safe_filename(title: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip(" ._") or "未命名"
    return s[:80]


# --- 列表 / 读取 ---

def tree(w: ws.Workspace) -> dict:
    t = vcs.touched(w.root)
    docs = []
    for p in w.docs():
        rel = w.rel(p)
        try:
            d = load(p)
        except (ValueError, OSError):
            continue
        when, who = t.get(rel, ("", ""))
        docs.append({"path": rel, "folder": _folder(rel), "title": title_of(d, p),
                     "owner": str(d.get("owner") or ""), "updated": when, "updated_by": who})
    return {"folders": w.folders(), "docs": docs}


def get(w: ws.Workspace, rel: str) -> dict:
    p = _doc_path(w, rel)
    raw = p.read_text(encoding="utf-8")
    d = parse(raw, p)
    return {"path": rel, "folder": _folder(rel), "title": title_of(d, p), "owner": str(d.get("owner") or ""),
            "body": d.body, "content_hash": content_hash(raw),
            "history": [c.__dict__ for c in vcs.history(w.root, rel)] if vcs.is_repo(w.root) else [],
            "attachments": attachments(w, rel)}


# --- 写入 ---

def create(w: ws.Workspace, folder: str, title: str, user: str, body: str = "") -> str:
    title = (title or "").strip()
    if not title:
        raise ValueError("标题必填")
    d = w.resolve(folder)
    if not d.is_dir():
        raise FileNotFoundError(f"文件夹不存在: {folder}")
    name, n = _safe_filename(title), 1
    p = d / f"{name}.md"
    while p.exists():
        n += 1
        p = d / f"{name}-{n}.md"
    with vcs.GIT_LOCK:
        Document(p, {"title": title, "owner": user}, body or f"\n# {title}\n\n").save()
        rel = w.rel(p)
        _commit(w, [rel], f"新建 {rel}", user)
    return rel


def save(w: ws.Workspace, rel: str, body: str, base_hash: str, user: str) -> dict:
    """保存正文(frontmatter 原样保留)。base_hash 不是当前版本 → Conflict。"""
    with vcs.GIT_LOCK:
        p = _doc_path(w, rel)
        raw = p.read_text(encoding="utf-8")
        if base_hash and base_hash != content_hash(raw):
            raise Conflict(get(w, rel))
        d = parse(raw, p)
        d.body = body
        d.save()
        rev = _commit(w, [rel], f"编辑 {rel}", user)
        return {"rev": rev, "content_hash": content_hash(p.read_text(encoding="utf-8"))}


def replace_once(w: ws.Workspace, rel: str, old: str, new: str, user: str, via: str = "对话修改") -> str:
    """精确替换正文里恰好出现一次的 old(agent 的 edit_doc 工具用)。返回提交 sha。"""
    with vcs.GIT_LOCK:
        p = _doc_path(w, rel)
        d = load(p)
        n = d.body.count(old) if old else 0
        if n != 1:
            raise ValueError(f"old 在正文里出现了 {n} 次(必须恰好 1 次),请带上更多上下文使其唯一")
        d.body = d.body.replace(old, new)
        d.save()
        return _commit(w, [rel], f"{via} {rel}", user)


def rename(w: ws.Workspace, rel: str, title: str, user: str) -> None:
    """改显示标题(路径不变,历史连续)。"""
    title = (title or "").strip()
    if not title:
        raise ValueError("标题必填")
    with vcs.GIT_LOCK:
        p = _doc_path(w, rel)
        d = load(p)
        d.frontmatter["title"] = title
        d.save()
        _commit(w, [rel], f"重命名 {rel} → {title}", user)


def move(w: ws.Workspace, rel: str, folder: str, user: str) -> str:
    with vcs.GIT_LOCK:
        p, d = _doc_path(w, rel), w.resolve(folder)
        if not d.is_dir():
            raise FileNotFoundError(f"文件夹不存在: {folder}")
        q = d / p.name
        if q.exists():
            raise ValueError(f"目标文件夹里已有同名文档: {p.name}")
        new = w.rel(q)
        vcs.move(w.root, rel, new) if vcs.is_repo(w.root) else p.rename(q)
        _move_attachments(w, rel, new)
        _commit(w, [rel, new], f"移动 {rel} → {new}", user)
    return new


def delete(w: ws.Workspace, rel: str, user: str) -> None:
    """删除 = git rm(历史和附件都还在,可从回收站恢复)。"""
    with vcs.GIT_LOCK:
        p = _doc_path(w, rel)
        if vcs.is_repo(w.root) and vcs.history(w.root, rel, limit=1):
            vcs.remove(w.root, rel)
            _commit(w, [rel], f"删除 {rel}", user)
        else:
            p.unlink()


def trash(w: ws.Workspace) -> list[dict]:
    import datetime as dt
    cutoff = (dt.date.today() - dt.timedelta(days=TRASH_DAYS)).isoformat()
    out, seen = [], set()
    for path, _rev, date in vcs.deleted_paths(w.root, limit=200) if vcs.is_repo(w.root) else []:
        if path in seen or not path.endswith(".md") or date < cutoff or (w.root / path).exists():
            continue
        seen.add(path)
        out.append({"path": path, "deleted": date, "title": Path(path).stem})
    return out


def restore(w: ws.Workspace, rel: str, user: str) -> None:
    with vcs.GIT_LOCK:
        if (w.root / rel).exists():
            raise ValueError(f"{rel} 已存在,不需要恢复")
        vcs.restore(w.root, rel, author=user)


def diff(w: ws.Workspace, rel: str, rev: str) -> str:
    return vcs.diff_commit(w.root, rel, rev)


def restore_to(w: ws.Workspace, rel: str, rev: str, user: str) -> str:
    with vcs.GIT_LOCK:
        _doc_path(w, rel)
        return vcs.restore_to(w.root, rel, rev, author=user)


# --- 文件夹 ---

def folder_new(w: ws.Workspace, rel: str, user: str) -> None:
    rel = (rel or "").strip().strip("/")
    if not rel:
        raise ValueError("文件夹名必填")
    d = w.resolve(rel)
    if d.exists():
        raise ValueError(f"已存在: {rel}")
    with vcs.GIT_LOCK:
        d.mkdir(parents=True)
        (d / ".gitkeep").write_text("", encoding="utf-8")   # git 不跟踪空目录
        _commit(w, [w.rel(d / ".gitkeep")], f"新建文件夹 {rel}", user)


def folder_rename(w: ws.Workspace, rel: str, name: str, user: str) -> str:
    name = _safe_filename(name or "")
    with vcs.GIT_LOCK:
        d = w.resolve(rel)
        if not d.is_dir() or d == w.root:
            raise FileNotFoundError(f"文件夹不存在: {rel}")
        q = d.parent / name
        if q.exists():
            raise ValueError(f"已存在: {w.rel(q)}")
        new = w.rel(q)
        olds = [w.rel(p) for p in d.rglob("*.md")]
        vcs.move(w.root, rel, new) if vcs.is_repo(w.root) else d.rename(q)
        for o in olds:
            _move_attachments(w, o, new + o[len(rel):])
        _commit(w, [rel, new], f"重命名文件夹 {rel} → {new}", user)
    return new


def folder_delete(w: ws.Workspace, rel: str, user: str) -> None:
    """删除文件夹:其中文档进回收站(可逐篇恢复)。"""
    with vcs.GIT_LOCK:
        d = w.resolve(rel)
        if not d.is_dir() or d == w.root:
            raise FileNotFoundError(f"文件夹不存在: {rel}")
        if vcs.is_repo(w.root) and vcs._git(w.root, "ls-files", "--", rel).strip():
            vcs.remove(w.root, rel)
            _commit(w, [rel], f"删除文件夹 {rel}", user)
        shutil.rmtree(d, ignore_errors=True)


# --- 附件(原始依据):字节在 .kb/raw/<文档路径>/ 下,不进 git ---

def _ns(rel: str) -> str:
    return rel[:-3] if rel.endswith(".md") else rel


def attachments(w: ws.Workspace, rel: str) -> list[dict]:
    d = w.root / ".kb" / "raw" / _ns(rel)
    if not d.is_dir():
        return []
    return [{"name": f.name, "size": f.stat().st_size, "type": blobstore.guess_type(f.name)}
            for f in sorted(d.iterdir()) if f.is_file()]


def attach(w: ws.Workspace, rel: str, filename: str, data: bytes) -> dict:
    _doc_path(w, rel)
    return blobstore.LocalBlobStore(w.root).put(_ns(rel), filename, data)


def attachment_path(w: ws.Workspace, rel: str, name: str) -> Path:
    p = blobstore.LocalBlobStore(w.root).path(_ns(rel), name)
    if not p.exists():
        raise FileNotFoundError(name)
    return p


def detach(w: ws.Workspace, rel: str, name: str) -> None:
    blobstore.LocalBlobStore(w.root).delete(_ns(rel), name)


def attachment_text(w: ws.Workspace, rel: str, name: str) -> str:
    p = attachment_path(w, rel, name)
    return extract.extract_text(p.name, p.read_bytes())


def _move_attachments(w: ws.Workspace, old: str, new: str) -> None:
    src, dst = w.root / ".kb" / "raw" / _ns(old), w.root / ".kb" / "raw" / _ns(new)
    if src.is_dir() and not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)


# --- 星图:顶层文件夹 = 大星,其下文档 = 围绕它的小星;文档间链接 = 连线 ---

_MD_LINK = re.compile(r"\]\(([^)#\s]+\.md)\)")
_WIKI_LINK = re.compile(r"\[\[([^\]|#]+)")


def graph(w: ws.Workspace) -> dict:
    nodes, docs = [], {}
    tops = sorted({f.split("/")[0] for f in w.folders()})
    for f in tops:
        nodes.append({"id": f, "kind": "Folder", "title": f, "summary": ""})
    for p in w.docs():
        rel = w.rel(p)
        try:
            d = load(p)
        except (ValueError, OSError):
            continue
        docs[rel] = (p, d)
        nodes.append({"id": rel, "kind": "Doc", "title": title_of(d, p), "summary": gist(d.body),
                      "parent": rel.split("/")[0] if "/" in rel else None})
    count = {f: sum(1 for n in nodes if n.get("parent") == f) for f in tops}
    for n in nodes:
        if n["kind"] == "Folder":
            n["summary"] = f"{count[n['id']]} 篇文档"
            n["size"] = count[n["id"]]
    by_title = {title_of(d, p): rel for rel, (p, d) in docs.items()} | {p.stem: rel for rel, (p, d) in docs.items()}
    edges = set()
    for rel, (p, d) in docs.items():
        for target in _MD_LINK.findall(d.body):
            t = (p.parent / target).resolve()
            if t.exists() and w.root in t.parents:
                edges.add((rel, w.rel(t)))
        for name in _WIKI_LINK.findall(d.body):
            if name.strip() in by_title:
                edges.add((rel, by_title[name.strip()]))
    return {"nodes": nodes, "edges": [{"s": s, "d": t} for s, t in sorted(edges) if s != t]}
