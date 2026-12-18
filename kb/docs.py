"""知识文档的全部读写:文件夹 + Markdown 文档 + 附件 + 修改历史 + 回收站 + 星图数据。

文档在 kb_docs(一行一篇,path 形如「文件夹/文件名.md」,对外仍以 path 为标识);
每次修改追加一行 kb_doc_versions(署名、说明、全文),历史/对比/还原都基于它。
删除 = 软删(live 置空、记删除人和时间),可从回收站恢复。附件字节在 .kb/raw/doc-<id>/,随文档 id 走,移动不用搬。
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import os
import posixpath
import re
from pathlib import Path

from . import blobstore, notes
from . import workspace as ws
from .frontmatter import Document

TRASH_DAYS = 30


class Conflict(Exception):
    """保存时文档已被别人改过(乐观锁)。"""

    def __init__(self, current: dict):
        super().__init__("这篇文档在你编辑期间被别人改过了")
        self.current = current


def content_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def title_of(doc: Document, p: Path) -> str:
    """迁移旧 .md 文件时用:frontmatter title > 第一个 # 标题 > 文件名。"""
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


def _now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


def _ts(v) -> str:
    return str(v or "")[:16]


def _folder(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


def _safe_filename(title: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", title).strip(" ._") or "未命名"
    return s[:80]


def _clean(rel: str, doc: bool = False) -> str:
    """路径校验:不许 ..、不许以 . 开头的段(.kb/.git 之类),文档必须 .md。"""
    rel = (rel or "").strip().strip("/")
    parts = rel.split("/") if rel else []
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise PermissionError(f"不允许的路径: {rel}")
    if doc and not rel.endswith(".md"):
        raise PermissionError(f"不是文档: {rel}")
    return rel


def _row(w: ws.Workspace, rel: str, lock: bool = False):
    r = w.db.one("SELECT id, title, body, owner, rev FROM kb_docs WHERE path = ? AND live = 1"
                 + (w.db.for_update() if lock else ""), (_clean(rel, doc=True),))
    if not r:
        raise FileNotFoundError(f"文档不存在: {rel}")
    return r


def _version(w: ws.Workspace, doc_id: int, rev: int, path: str, title: str, body: str, user: str, msg: str) -> int:
    w.db.q("INSERT INTO kb_doc_versions (doc_id, rev, path, title, body, author, message, created_at) "
           "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (doc_id, rev, path, title, body, user, msg[:500], _now()))
    w.db.bump()
    return w.db.one("SELECT id FROM kb_doc_versions WHERE doc_id = ? AND rev = ?", (doc_id, rev))[0]


def _update(w: ws.Workspace, rel: str, user: str, msg: str, *, body=None, title=None, new_path=None,
            base_hash: str = "") -> int:
    """改一篇文档的正文 / 标题 / 路径,记一个版本。返回版本 id。"""
    with w.db.tx():
        doc_id, t0, b0, _, rev = _row(w, rel, lock=True)
        if base_hash and base_hash != content_hash(b0):
            raise Conflict(get(w, rel))
        path = new_path or rel
        w.db.q("UPDATE kb_docs SET path = ?, folder = ?, title = ?, body = ?, rev = ?, updated_at = ?, updated_by = ? "
               "WHERE id = ?", (path, _folder(path), title if title is not None else t0,
                               body if body is not None else b0, rev + 1, _now(), user, doc_id))
        return _version(w, doc_id, rev + 1, path, title if title is not None else t0,
                        body if body is not None else b0, user, f"{msg} {path}")


# --- 列表 / 读取 ---

def tree(w: ws.Workspace) -> dict:
    rows = w.db.q("SELECT path, folder, title, owner, updated_at, updated_by FROM kb_docs WHERE live = 1 ORDER BY path")
    return {"folders": [r[0] for r in w.db.q("SELECT path FROM kb_folders ORDER BY path")],
            "docs": [{"path": p, "folder": f, "title": t, "owner": o, "updated": _ts(u), "updated_by": b}
                     for p, f, t, o, u, b in rows]}


def history(w: ws.Workspace, rel: str, limit: int = 50) -> list[dict]:
    doc_id = _row(w, rel)[0]
    return [{"rev": str(i), "short": f"v{n}", "author": a, "date": _ts(c), "subject": m}
            for i, n, a, c, m in w.db.q("SELECT id, rev, author, created_at, message FROM kb_doc_versions "
                                        "WHERE doc_id = ? ORDER BY rev DESC LIMIT ?", (doc_id, limit))]


def get(w: ws.Workspace, rel: str) -> dict:
    _, title, body, owner, _ = _row(w, rel)
    nb = notes.neighbors(w, rel)
    if nb:
        ps = [n["path"] for n in nb]
        titles = dict(w.db.q("SELECT path, title FROM kb_docs WHERE live = 1 AND path IN (" + ",".join("?" * len(ps)) + ")", ps))
        nb = [n | {"title": titles[n["path"]]} for n in nb if n["path"] in titles]
    return {"path": rel, "folder": _folder(rel), "title": title, "owner": owner, "body": body,
            "content_hash": content_hash(body), "history": history(w, rel), "attachments": attachments(w, rel),
            "notes": notes.for_docs(w, [rel], live_only=False).get(rel, []), "links": nb}


def all_docs(w: ws.Workspace, with_body: bool = True) -> list[tuple]:
    """[(path, title, body)] —— 检索、星图用。"""
    return w.db.q("SELECT path, title, " + ("body" if with_body else "''") + " FROM kb_docs WHERE live = 1 ORDER BY path")


# --- 写入 ---

def _ensure_folders(w: ws.Workspace, folder: str, user: str) -> None:
    parts = folder.split("/") if folder else []
    for i in range(1, len(parts) + 1):
        f = "/".join(parts[:i])
        if not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (f,)):
            w.db.q("INSERT INTO kb_folders (path, created_at, created_by) VALUES (?, ?, ?)", (f, _now(), user))


def _insert(w: ws.Workspace, path: str, title: str, body: str, user: str, msg: str, owner: str = "") -> str:
    now = _now()
    try:
        w.db.q("INSERT INTO kb_docs (path, live, folder, title, body, owner, rev, updated_at, updated_by) "
               "VALUES (?, 1, ?, ?, ?, ?, 1, ?, ?)", (path, _folder(path), title, body, owner or user, now, user))
    except Exception as e:  # noqa: BLE001
        if w.db.is_conflict(e):
            raise ValueError(f"已有同名文档: {path}") from e
        raise
    doc_id = w.db.one("SELECT id FROM kb_docs WHERE path = ? AND live = 1", (path,))[0]
    _version(w, doc_id, 1, path, title, body, user, f"{msg} {path}")
    return path


def create(w: ws.Workspace, folder: str, title: str, user: str, body: str = "") -> str:
    title, folder = (title or "").strip(), _clean(folder)
    if not title:
        raise ValueError("标题必填")
    with w.db.tx():
        if folder and not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (folder,)):
            raise FileNotFoundError(f"文件夹不存在: {folder}")
        name, n = _safe_filename(title), 1
        path = posixpath.join(folder, f"{name}.md")
        while w.db.one("SELECT 1 FROM kb_docs WHERE path = ? AND live = 1", (path,)):
            n += 1
            path = posixpath.join(folder, f"{name}-{n}.md")
        return _insert(w, path, title, body or f"\n# {title}\n\n", user, "新建")


def upsert(w: ws.Workspace, rel: str, title: str, body: str, user: str, msg: str, owner: str = "") -> bool:
    """按 path 写入(没有就建,连同文件夹);内容没变返回 False。自动生成的知识(refresh)用。"""
    rel = _clean(rel, doc=True)
    with w.db.tx():
        r = w.db.one("SELECT title, body FROM kb_docs WHERE path = ? AND live = 1", (rel,))
        if r and tuple(r) == (title, body):
            return False
        if r:
            _update(w, rel, user, msg, body=body, title=title)
        else:
            _ensure_folders(w, _folder(rel), user)
            _insert(w, rel, title, body, user, msg, owner)
        return True


def replace_body(w: ws.Workspace, rel: str, body: str) -> None:
    """只改当前内容、不记版本(自动刷新时只有 AI 解读变了用;历史里留的是上一个有实质变化的版本)。"""
    w.db.q("UPDATE kb_docs SET body = ? WHERE path = ? AND live = 1", (body, _clean(rel, doc=True)))
    w.db.bump()


def save(w: ws.Workspace, rel: str, body: str, base_hash: str, user: str) -> dict:
    """保存正文。base_hash 不是当前版本 → Conflict。"""
    rev = _update(w, rel, user, "编辑", body=body, base_hash=base_hash)
    return {"rev": str(rev), "content_hash": content_hash(body)}


def replace_once(w: ws.Workspace, rel: str, old: str, new: str, user: str, via: str = "对话修改") -> str:
    """精确替换正文里恰好出现一次的 old(agent 的 edit_doc 工具用)。返回版本 id。"""
    with w.db.tx():
        body = _row(w, rel, lock=True)[2]
        n = body.count(old) if old else 0
        if n != 1:
            raise ValueError(f"old 在正文里出现了 {n} 次(必须恰好 1 次),请带上更多上下文使其唯一")
        return str(_update(w, rel, user, via, body=body.replace(old, new)))


def rename(w: ws.Workspace, rel: str, title: str, user: str) -> None:
    """改显示标题(路径不变,历史连续)。"""
    title = (title or "").strip()
    if not title:
        raise ValueError("标题必填")
    _update(w, rel, user, f"重命名为「{title}」", title=title)


def move(w: ws.Workspace, rel: str, folder: str, user: str) -> str:
    folder = _clean(folder)
    with w.db.tx():
        if folder and not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (folder,)):
            raise FileNotFoundError(f"文件夹不存在: {folder}")
        new = posixpath.join(folder, rel.rsplit("/", 1)[-1])
        if new == rel:
            return rel
        if w.db.one("SELECT 1 FROM kb_docs WHERE path = ? AND live = 1", (new,)):
            raise ValueError(f"目标文件夹里已有同名文档: {new.rsplit('/', 1)[-1]}")
        _update(w, rel, user, f"移动 {rel} →", new_path=new)
    return new


def delete(w: ws.Workspace, rel: str, user: str) -> None:
    """软删:进回收站,历史和附件都还在。"""
    with w.db.tx():
        doc_id = _row(w, rel, lock=True)[0]
        w.db.q("UPDATE kb_docs SET live = NULL, deleted_at = ?, deleted_by = ? WHERE id = ?", (_now(), user, doc_id))
        w.db.bump()


def trash(w: ws.Workspace) -> list[dict]:
    cutoff = _now() - dt.timedelta(days=TRASH_DAYS)
    out, seen = [], set()
    for path, title, when in w.db.q("SELECT path, title, deleted_at FROM kb_docs WHERE live IS NULL AND deleted_at >= ? "
                                    "ORDER BY deleted_at DESC", (cutoff,)):
        if path not in seen:
            seen.add(path)
            out.append({"path": path, "deleted": _ts(when), "title": title})
    return out


def restore(w: ws.Workspace, rel: str, user: str) -> None:
    rel = _clean(rel, doc=True)
    with w.db.tx():
        if w.db.one("SELECT 1 FROM kb_docs WHERE path = ? AND live = 1", (rel,)):
            raise ValueError(f"{rel} 已存在,不需要恢复")
        r = w.db.one("SELECT id FROM kb_docs WHERE path = ? AND live IS NULL ORDER BY deleted_at DESC LIMIT 1", (rel,))
        if not r:
            raise FileNotFoundError(f"回收站里没有 {rel}")
        _ensure_folders(w, _folder(rel), user)
        w.db.q("UPDATE kb_docs SET live = 1, deleted_at = NULL, deleted_by = NULL, updated_at = ?, updated_by = ? "
               "WHERE id = ?", (_now(), user, r[0]))
        w.db.bump()


def _ver(w: ws.Workspace, rel: str, rev: str):
    doc_id = _row(w, rel)[0]
    r = w.db.one("SELECT rev, title, body FROM kb_doc_versions WHERE id = ? AND doc_id = ?", (int(rev), doc_id))
    if not r:
        raise FileNotFoundError(f"没有这个版本: {rev}")
    return doc_id, r


def diff(w: ws.Workspace, rel: str, rev: str) -> str:
    """这个版本相对上一个版本改了什么(unified diff)。"""
    doc_id, (n, _, body) = _ver(w, rel, rev)
    prev = w.db.one("SELECT body FROM kb_doc_versions WHERE doc_id = ? AND rev = ?", (doc_id, n - 1))
    return "\n".join(difflib.unified_diff((prev[0] if prev else "").splitlines(), body.splitlines(),
                                          f"v{n - 1}", f"v{n}", lineterm=""))


def restore_to(w: ws.Workspace, rel: str, rev: str, user: str) -> str:
    _, (n, title, body) = _ver(w, rel, rev)
    return str(_update(w, rel, user, f"还原到 v{n}", body=body, title=title))


# --- 文件夹 ---

def folder_new(w: ws.Workspace, rel: str, user: str) -> None:
    rel = _clean(rel)
    if not rel:
        raise ValueError("文件夹名必填")
    with w.db.tx():
        if w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (rel,)):
            raise ValueError(f"已存在: {rel}")
        _ensure_folders(w, rel, user)
        w.db.bump()


def _under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def folder_rename(w: ws.Workspace, rel: str, name: str, user: str) -> str:
    rel, name = _clean(rel), _safe_filename(name or "")
    if not rel:
        raise FileNotFoundError("根目录不能改名")
    new = posixpath.join(_folder(rel), name)
    with w.db.tx():
        if not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (rel,)):
            raise FileNotFoundError(f"文件夹不存在: {rel}")
        if w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (new,)):
            raise ValueError(f"已存在: {new}")
        # ponytail: 逐行改前缀;文件夹改名很少见,上万篇再改成一条 SQL
        for (f,) in w.db.q("SELECT path FROM kb_folders"):
            if _under(f, rel):
                w.db.q("UPDATE kb_folders SET path = ? WHERE path = ?", (new + f[len(rel):], f))
        for (p,) in w.db.q("SELECT path FROM kb_docs WHERE live = 1"):
            if _under(p, rel):
                _update(w, p, user, f"文件夹改名 {rel} → {new}:", new_path=new + p[len(rel):])
        w.db.bump()
    return new


def folder_delete(w: ws.Workspace, rel: str, user: str) -> None:
    """删除文件夹:其中文档进回收站(可逐篇恢复)。"""
    rel = _clean(rel)
    with w.db.tx():
        if not rel or not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (rel,)):
            raise FileNotFoundError(f"文件夹不存在: {rel}")
        for (p,) in w.db.q("SELECT path FROM kb_docs WHERE live = 1"):
            if _under(p, rel):
                delete(w, p, user)
        for (f,) in w.db.q("SELECT path FROM kb_folders"):
            if _under(f, rel):
                w.db.q("DELETE FROM kb_folders WHERE path = ?", (f,))
        w.db.bump()


# --- 附件(原始依据):字节在 .kb/raw/doc-<id>/ 下 ---
# ponytail: 附件在本机磁盘;多台服务器共用时换成共享盘或对象存储

ATTACH_PREVIEW = 4000     # 附件页给人核对的「AI 读到的内容」预览字数


def _ns(w: ws.Workspace, rel: str) -> str:
    return f"doc-{_row(w, rel)[0]}"


def attachments(w: ws.Workspace, rel: str) -> list[dict]:
    d = w.root / ".kb" / "raw" / _ns(w, rel)
    if not d.is_dir():
        return []
    read = {r[0]: r[1:] for r in w.db.q("SELECT name, how, err, body FROM kb_attach_text WHERE doc_id = ?", (int(d.name[4:]),))}
    out = []
    for f in sorted(d.iterdir()):
        if f.is_file():
            how, err, text = read.get(f.name, ("", "", ""))      # how 为空 = 还没解析过(老附件,下轮刷新会补)
            out.append({"name": f.name, "size": f.stat().st_size, "type": blobstore.guess_type(f.name),
                        "how": how, "err": err, "chars": len(text), "text": text[:ATTACH_PREVIEW]})
    return out


def attach(w: ws.Workspace, rel: str, filename: str, data: bytes) -> dict:
    if _clean(rel, doc=True).startswith(SYS_ROOT + "/"):       # 原始层由刷新重写;依据(截图、制度)挂到对应的业务文档上
        raise ValueError("「系统/」下是自动生成的文档,不收附件;请把它挂到对应的业务文档上(如 业务/<系统名>/ 下)")
    out = blobstore.LocalBlobStore(w.root).put(_ns(w, rel), filename, data)
    w.db.bump()
    return out


def attachment_path(w: ws.Workspace, rel: str, name: str) -> Path:
    p = blobstore.LocalBlobStore(w.root).path(_ns(w, rel), name)
    if not p.exists():
        raise FileNotFoundError(name)
    return p


def detach(w: ws.Workspace, rel: str, name: str) -> None:
    blobstore.LocalBlobStore(w.root).delete(_ns(w, rel), name)
    w.db.q("DELETE FROM kb_attach_text WHERE doc_id = ? AND name = ?", (_row(w, rel)[0], blobstore.safe_name(name)))
    w.db.bump()


# --- 星图:顶层文件夹 = 大星,其下文档 = 围绕它的小星;文档间链接 = 连线 ---

_MD_LINK = re.compile(r"\]\(([^)#\s]+\.md)\)")
_WIKI_LINK = re.compile(r"\[\[([^\]|#]+)")


SYS_ROOT = "系统"     # 自动生成的 系统/接口/<系统>、系统/数据库/<库>
BIZ_ROOT = "业务"     # 人写的业务知识,按系统镜像:业务/<系统名>/;跨系统的放 业务/跨系统/
BIZ_CROSS = "跨系统"


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", s.lower())


SYS_KEY = "systems"   # kb_settings:{「系统/」下的文件夹: 系统名}。模型按内容归的类 + 人在训练时指定的;"" = 看不出来


def _assigned(w: ws.Workspace) -> dict[str, str]:
    r = w.db.one("SELECT v FROM kb_settings WHERE k = ?", (SYS_KEY,))
    return json.loads(r[0]) if r else {}


def system_dirs(w: ws.Workspace) -> list[str]:
    """「系统/」下的每个接口来源、每个数据库(各是一个三级文件夹)。"""
    return sorted({"/".join(f.split("/")[:3]) for f, in w.db.q(
        "SELECT DISTINCT folder FROM kb_docs WHERE live = 1 AND folder LIKE ?", (SYS_ROOT + "/%/%",))})


def assign_systems(w: ws.Workspace, mapping: dict[str, str]) -> None:
    """记下 {系统/下的文件夹: 系统名},并建好对应的 业务/<系统名>。"""
    v = json.dumps(_assigned(w) | {d: " ".join(n.replace("/", " ").split())[:30] for d, n in mapping.items()}, ensure_ascii=False)
    with w.db.tx():
        w.db.q("DELETE FROM kb_settings WHERE k = ?", (SYS_KEY,))
        w.db.q("INSERT INTO kb_settings (k, v) VALUES (?, ?)", (SYS_KEY, v))
        w.db.bump()
    ensure_business(w)


def systems(w: ws.Workspace) -> dict[str, list[str]]:
    """{系统名: [它在「系统/」下的文件夹]}。每个接口来源、数据库归哪个系统,按这个顺序定:
    ① .env 的 KB_SYSTEMS(人工覆盖,如 CBS=tl_cbs,prd_cbs_2.0;WMS=prd_oversea_wms)
    ② 库里记的归类(刷新时模型按内容归的,或训练者说的)
    ③ 名字包含(业务/CBS ↔ tl_cbs、prd_cbs_2.0)。"""
    conf = {}
    for item in os.environ.get("KB_SYSTEMS", "").split(";"):
        name, _, members = item.partition("=")
        if name.strip():
            conf[name.strip()] = {_norm(m) for m in members.split(",") if m.strip()}
    stored = _assigned(w)
    names = {f.split("/")[1] for f, in w.db.q("SELECT path FROM kb_folders WHERE path LIKE ?", (BIZ_ROOT + "/%",))}
    out = {n: [] for n in sorted((names | set(conf) | set(stored.values())) - {BIZ_CROSS, ""})}
    for d in system_dirs(w):
        leaf = _norm(d.split("/")[-1])
        n = (next((n for n, ms in conf.items() if leaf in ms), None) or stored.get(d)
             or next((n for n in out if not conf.get(n) and len(_norm(n)) >= 2 and _norm(n) in leaf), None))
        if n:
            out[n].append(d)
    return out


def ungrouped(w: ws.Workspace) -> list[str]:
    """还没归到任何系统、也还没让模型看过的接口来源和数据库。"""
    done = {d for ds in systems(w).values() for d in ds} | set(_assigned(w))
    return [d for d in system_dirs(w) if d not in done]


def ensure_business(w: ws.Workspace) -> None:
    """每个系统建好 业务/<系统名>,外加 业务/跨系统(已有的不动)。"""
    m = systems(w)
    if not m:
        return
    have = {f for f, in w.db.q("SELECT path FROM kb_folders")}
    for n in [*m, BIZ_CROSS]:
        if f"{BIZ_ROOT}/{n}" not in have:
            folder_new(w, f"{BIZ_ROOT}/{n}", "系统")


def graph(w: ws.Workspace) -> dict:
    rows = all_docs(w)    # ponytail: 每次全量读正文算链接;文档上万时把链接在保存时落表
    def star(rel: str) -> str | None:
        """文档归属的大星:系统/接口/<系统>、系统/数据库/<库>、业务/<系统> 各成一颗,其余按顶层文件夹。"""
        parts = rel.split("/")[:-1]
        if not parts:
            return None
        deep = 3 if parts[0] == SYS_ROOT else 2 if parts[0] == BIZ_ROOT else 1
        return "/".join(parts[:deep]) if len(parts) >= deep else parts[0]
    owner = {rel: star(rel) for rel, _, _ in rows}
    tops = {star(f + "/_") for f in tree(w)["folders"]}                    # 空文件夹也显示
    tops = {s for s in tops if s.split("/")[0] != SYS_ROOT}
    stars = tops | {s for s in owner.values() if s}
    count = {f: 0 for f in stars}
    for s_ in owner.values():
        if s_:
            count[s_] += 1
    if not count.get(BIZ_ROOT) and any(s.startswith(BIZ_ROOT + "/") for s in stars):
        stars.discard(BIZ_ROOT)                                            # 业务知识都在各系统下时,不留一颗空的「业务」
    group = {}                                                             # 同一个系统的业务星、接口星、数据库星
    for name, dirs in systems(w).items():
        group |= {d: name for d in dirs} | {f"{BIZ_ROOT}/{name}": name}
    stars = sorted(stars, key=lambda f: (group.get(f, "\uffff"), f))       # 同组排在一起 → 星图上相邻
    nodes = []
    for f in stars:
        parts = f.split("/")
        label = (parts[1] if len(parts) == 3 else BIZ_ROOT if len(parts) == 2 else "")
        label = " · ".join(x for x in ([group[f]] if f in group and len(parts) == 3 else []) + [label] if x)
        nodes.append({"id": f, "kind": "Folder", "title": parts[-1], "summary": (label + " · " if label else "") + f"{count[f]} 篇文档",
                      "size": count[f]} | ({"group": group[f]} if f in group else {}))
    for rel, title, body in rows:
        nodes.append({"id": rel, "kind": "Doc", "title": title, "summary": gist(body), "parent": owner[rel]})
    paths = {r[0] for r in rows}
    by_title = {t: p for p, t, _ in rows} | {p.rsplit("/", 1)[-1][:-3]: p for p, _, _ in rows}
    edges = set()
    for rel, _, body in rows:
        for target in _MD_LINK.findall(body):
            t = posixpath.normpath(posixpath.join(_folder(rel), target))
            if t in paths:
                edges.add((rel, t))
        for name in _WIKI_LINK.findall(body):
            if name.strip() in by_title:
                edges.add((rel, by_title[name.strip()]))
    for f, name in group.items():              # 业务星 ↔ 同一系统的接口星、数据库星
        if f.count("/") == 2 and f in count and f"{BIZ_ROOT}/{name}" in count:
            edges.add((f"{BIZ_ROOT}/{name}", f))
    weak = set()                               # 关联层:训练者说的关系、一条知识同时挂的对象;结构推断的标 weak(星图里悬停才显示)
    for (a_, b_), inferred in notes.edges(w).items():
        if a_ in paths and b_ in paths and (b_, a_) not in edges and (a_, b_) not in edges:
            edges.add((a_, b_))
            if inferred:
                weak.add((a_, b_))
    return {"nodes": nodes, "edges": [{"s": s, "d": t} | ({"weak": 1} if (s, t) in weak else {}) for s, t in sorted(edges) if s != t]}
