"""把旧的「git + 文件」工作区导入存储库(一次性):文件夹、文档当前内容、账号、对话记录、附件。

旧的 git 历史不导入,每篇文档以导入时的内容为 v1(旧仓库原样保留,需要时仍可查)。已存在的同名文档跳过。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml

from . import docs
from . import workspace as ws
from .frontmatter import load


def _visible(rel: Path) -> bool:
    return not any(p.startswith(".") for p in rel.parts)


def run(w: ws.Workspace, old: Path, author: str = "migrate") -> dict:
    old = Path(old).expanduser().resolve()
    n = {"folders": 0, "docs": 0, "skipped": 0, "users": 0, "events": 0, "attachments": 0}
    for d in sorted(p for p in old.rglob("*") if p.is_dir() and _visible(p.relative_to(old))):
        rel = d.relative_to(old).as_posix()
        if not w.db.one("SELECT 1 FROM kb_folders WHERE path = ?", (rel,)):
            docs.folder_new(w, rel, author)
            n["folders"] += 1
    for p in sorted(old.rglob("*.md")):
        rel = p.relative_to(old).as_posix()
        if not _visible(p.relative_to(old)) or (rel.count("/") == 0 and p.name.upper() == "README.MD"):
            continue
        d = load(p)
        if not docs.upsert(w, rel, docs.title_of(d, p), d.body, author, "从旧工作区导入", owner=str(d.get("owner") or "")):
            n["skipped"] += 1
            continue
        n["docs"] += 1
        src = old / ".kb" / "raw" / rel[:-3]          # 旧附件按文档路径存;新的按文档 id 存
        if src.is_dir():
            dst = w.root / ".kb" / "raw" / docs._ns(w, rel)
            dst.mkdir(parents=True, exist_ok=True)
            for f in src.iterdir():
                if f.is_file() and not (dst / f.name).exists():
                    shutil.copy2(f, dst / f.name)
                    n["attachments"] += 1
    users_file = old / ".kb" / "users.yaml"
    if users_file.exists():
        for name, u in ((yaml.safe_load(users_file.read_text(encoding="utf-8")) or {}).get("users") or {}).items():
            if not w.db.one("SELECT 1 FROM kb_users WHERE username = ?", (name,)):
                role = {"member": "trainer"}.get(u.get("role"), u.get("role") or "viewer")
                w.db.q("INSERT INTO kb_users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                       (name, u.get("hash", ""), role, docs._now()))
                n["users"] += 1
    for f in sorted((old / ".kb" / "sessions").glob("*/*.jsonl")):
        if w.db.one("SELECT 1 FROM kb_session_events WHERE username = ? AND session = ? LIMIT 1", (f.parent.name, f.stem)):
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            w.db.q("INSERT INTO kb_session_events (eid, username, session, ts, type, origin, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (e.get("id", "")[:32], e.get("user") or f.parent.name, e.get("session") or f.stem, e.get("ts", ""),
                    e.get("type", ""), e.get("origin", ""), json.dumps(e.get("data") or {}, ensure_ascii=False)))
            n["events"] += 1
    return n
