"""数据源 → 知识文档的自动刷新(无人值守,以 system 身份提交)。

  * 系统/数据库/<表>.md       来自 information_schema(列、类型、键、注释)
  * 系统/接口/<系统>/<标签>.md  来自各 OpenAPI 规格(全部方法都列,标出哪些 AI 能直接调)
确定性生成、不调模型;内容不变就不提交,所以定时跑不会刷出空提交。表/接口没了,对应文档删掉(进回收站)。
某个数据源这次拉取失败 → 只跳过它,不删它已有的文档。
"""

from __future__ import annotations

import re

import threading
import time

from . import apitool, docs, sqltool
from . import kernel as K
from . import workspace as ws

DB_FOLDER = "系统/数据库"
API_FOLDER = "系统/接口"
AUTHOR = "system"
NOTE = ("> 本文由系统根据{src}自动生成并定时刷新,上面这部分手改会被覆盖。\n"
        "> 纠正和业务含义请写在文末「## 人工补充」一节(没有就新建),刷新时原样保留。\n")


def _cell(v) -> str:
    return ("" if v is None else str(v)).replace("|", "\\|").replace("\n", " ")


def _page(title: str, src: str, body: str) -> tuple[str, str]:
    return title, f"# {title}\n\n{NOTE.format(src=src, title=title)}\n{body.rstrip()}\n"


_SYSTEM_SCHEMAS = ("information_schema", "performance_schema", "mysql", "sys")


def schema_docs(conn) -> dict[str, tuple[str, str]]:
    """连接指定了库 → 只写这个库(系统/数据库/<表>.md);没指定 → 账号看得到的所有业务库(系统/数据库/<库>/<表>.md)。
    知识库自己的 kb_ 表不写。"""
    cur = conn.cursor()
    cur.execute("SELECT DATABASE()")
    current = cur.fetchone()[0]
    if current:
        where, args = "TABLE_SCHEMA = %s", (current,)
    else:
        where, args = "TABLE_SCHEMA NOT IN (" + ",".join(["%s"] * len(_SYSTEM_SCHEMAS)) + ")", _SYSTEM_SCHEMAS
    cur.execute(f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES WHERE {where} "
                "ORDER BY TABLE_SCHEMA, TABLE_NAME", args)
    # 只跳过知识库自己的表;业务库里别的 kb_ 开头的表(如 import_office.kb_backlog)照常出文档
    tables = [t for t in cur.fetchall() if not sqltool._KB_TABLES.fullmatch(t[1])]
    cur.execute("SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_DEFAULT, "
                f"COLUMN_COMMENT FROM information_schema.COLUMNS WHERE {where} ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION", args)
    cols: dict[tuple, list] = {}
    for r in cur.fetchall():
        cols.setdefault((r[0], r[1]), []).append(r[2:])
    out = {}
    for schema, name, comment in tables:
        folder = DB_FOLDER if current else f"{DB_FOLDER}/{docs._safe_filename(schema)}"
        full = name if current else f"`{schema}`.`{name}`"
        rows = "\n".join(f"| `{_cell(c)}` | {_cell(t)} | {'是' if n == 'YES' else ''} | {_cell(k)} | {_cell(d)} | {_cell(cm)} |"
                         for c, t, n, k, d, cm in cols.get((schema, name), []))
        body = (f"{_cell(comment)}\n\n" if comment else "") + \
            f"| 列 | 类型 | 可空 | 键 | 默认 | 说明 |\n|---|---|---|---|---|---|\n{rows}\n\n" \
            f"查询示例:`SELECT * FROM {full} LIMIT 10`\n"
        out[f"{folder}/{docs._safe_filename(name)}.md"] = _page(f"表 {name}" if current else f"表 {schema}.{name}", "数据库表结构", body)
    return out


def api_docs(eps: list[dict]) -> tuple[dict[str, tuple[str, str]], set[str]]:
    groups: dict[tuple, list] = {}
    for e in eps:
        if "error" not in e:
            groups.setdefault((e["api"], e["tag"]), []).append(e)
    out, folders = {}, set()
    for (api, tag), items in sorted(groups.items()):
        folder = f"{API_FOLDER}/{docs._safe_filename(api)}"
        folders.add(folder)
        parts = []
        for e in sorted(items, key=lambda x: (x["path"], x["method"])):
            ps = "\n".join(f"| `{_cell(p.get('name'))}` | {_cell(p.get('in'))} | {'是' if p.get('required') else ''} | "
                           f"{_cell(p.get('description'))} |" for p in e["params"] if p.get("name"))
            parts.append(f"## {e['method']} `{e['path']}`\n\n{_cell(e['summary'])}\n\n"
                         + ("AI 可直接调用(只读)。\n\n" if e["method"] == "GET" else "")
                         + (f"| 参数 | 位置 | 必填 | 说明 |\n|---|---|---|---|\n{ps}\n" if ps else ""))
        out[f"{folder}/{docs._safe_filename(tag)}.md"] = _page(f"接口 {api} · {tag}", "接口规格(OpenAPI)", "\n".join(parts))
    return out, folders


def run(w: ws.Workspace) -> dict:
    wanted, managed, errors = {}, [], []
    if sqltool.configured():
        try:
            conn = sqltool.connect()
            try:
                wanted.update(schema_docs(conn))
            finally:
                conn.close()
            managed.append(DB_FOLDER)
        except Exception as e:  # noqa: BLE001
            errors.append(f"数据库: {type(e).__name__}: {e}")
    if apitool.configured():
        eps = apitool.endpoints()
        errors += [e["error"] for e in eps if "error" in e]
        pages, folders = api_docs(eps)
        wanted.update(pages)
        managed += sorted(folders)
    changed, removed = [], []
    for rel, (title, body) in wanted.items():
        old = w.db.one("SELECT body FROM kb_docs WHERE path = ? AND live = 1", (rel,))
        m = old and re.search(r"(?m)^## 人工补充[ \t]*$", old[0])   # 人写的「人工补充」原样接回去(只认独占一行的标题)
        if m:
            body = body.rstrip() + "\n\n" + old[0][m.start():].rstrip() + "\n"
        if docs.upsert(w, rel, title, body, AUTHOR, "自动刷新数据源文档"):
            changed.append(rel)
    for rel, _, _ in docs.all_docs(w, with_body=False):
        if rel not in wanted and any(rel.startswith(f + "/") for f in managed):
            docs.delete(w, rel, AUTHOR)
            removed.append(rel)
    return {"changed": changed, "removed": removed, "errors": errors, "rev": w.db.version() if changed or removed else ""}


def configured() -> bool:
    return sqltool.configured() or apitool.configured()


def start_scheduler(w: ws.Workspace) -> threading.Thread | None:
    """服务启动时调用:后台线程按 refresh_hours 定时刷新(先立即跑一次)。没配数据源或间隔为 0 就不启动。"""
    hours = float(getattr(K.current().cfg, "refresh_hours", 0) or 0)
    if hours <= 0 or not configured():
        return None

    def loop():
        while True:
            try:
                r = run(w)
                if r["changed"] or r["removed"] or r["errors"]:
                    print(f"[refresh] 更新 {len(r['changed'])} 删除 {len(r['removed'])} 错误 {r['errors']}")
            except Exception as e:  # noqa: BLE001 — 定时任务不能因一次失败就停
                print(f"[refresh] 失败: {type(e).__name__}: {e}")
            time.sleep(hours * 3600)

    t = threading.Thread(target=loop, name="kb-refresh", daemon=True)
    t.start()
    return t

