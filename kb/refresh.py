"""数据源 → 知识文档的自动刷新(无人值守,以 system 身份提交)。

  * 系统/数据库/<表>.md       来自 information_schema(列、类型、键、注释)
  * 系统/接口/<系统>/<标签>.md  来自各 OpenAPI 规格(全部方法都列,标出哪些 AI 能直接调)
结构部分确定性生成;「AI 解读」由模型结合结构、相关接口/表、人工补充和业务文档写成,
只有输入变了(输入指纹记在文中)才在下次刷新时重写,所以人一纠正,相关的表和接口下次刷新就按纠正重新理解。
内容不变就不提交,所以定时跑不会刷出空提交。表/接口没了,对应文档删掉(进回收站)。
某个数据源这次拉取失败 → 只跳过它,不删它已有的文档。
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath

from . import apitool, docs, llm, search, sqltool
from . import kernel as K
from . import workspace as ws

DB_FOLDER = "系统/数据库"
API_FOLDER = "系统/接口"
AUTHOR = "system"
NOTE = ("> 本文由系统根据{src}自动生成并定时刷新。「AI 解读」是模型结合结构、相关接口/表和人工补充写的,其余照抄数据源,手改这两部分会被覆盖。\n"
        "> 发现理解错了:在文末「## 人工补充」写正确的意思(没有就新建)。它优先于 AI 解读、刷新时保留,"
        "并让这张表和相关的表、接口在下次刷新时按它重新解读。\n")
MANUAL_RE = re.compile(r"(?m)^## 人工补充[ \t]*$")
INTERP_RE = re.compile(r"(?ms)^## AI 解读[ \t]*\n(.*?)(?=^## |\Z)")
MARK_RE = re.compile(r"<!-- kb:interp (\w+) -->")
# ponytail: 名字匹配(子串)判断「相关」,通用词会误连;误连只是多给模型一点上下文,真要精确再上外键/调用链分析
_STOP = {"list", "page", "info", "detail", "query", "save", "update", "delete", "export", "import", "batch", "admin",
         "insert", "select", "create", "remove", "search", "count", "data", "base", "common", "config", "status", "type"}

INTERP_SYSTEM = """你在为企业知识库解读一张数据库表或一组系统接口,让后来的人和 AI 看懂它在业务里是什么。
依据:结构(照抄自数据源)、相关的接口或表、人工补充、相关业务文档。
- 人工补充是人确认过的,必须遵守;和字段名、注释的字面意思冲突时,以人工补充为准。
- 写:用途(一两句);关键字段/参数的业务含义,状态码等枚举值逐个列出;和哪些表、接口相关;查询或调用时的注意事项。
- 没有依据的推断在后面标(推测);不知道就不写。不要复述整张字段表。
- Markdown 正文,不超过 300 字,不要标题行。"""


def _cell(v) -> str:
    return ("" if v is None else str(v)).replace("|", "\\|").replace("\n", " ")


def _page(title: str, src: str, body: str) -> tuple[str, str, str]:
    return title, src, body.rstrip() + "\n"


def _compose(title: str, src: str, body: str, interp: str, mark: str, manual: str) -> str:
    out = f"# {title}\n\n{NOTE.format(src=src)}\n"
    if interp:
        out += f"## AI 解读\n\n{interp.strip()}\n\n<!-- kb:interp {mark} -->\n\n"
    out += body
    return out + (f"\n{manual.rstrip()}\n" if manual else "")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _table_stem(name: str) -> str:
    n = re.sub(r"^(t|tb|tbl)_", "", name.lower())
    return _norm(n[:-1] if n.endswith("s") and len(n) > 4 else n)


def _endpoints(body: str) -> list[tuple[str, str, str]]:
    return re.findall(r"(?m)^## (\w+) `([^`]+)`\n\n(.*)$", body)


def _ids(rel: str, body: str) -> set[str]:
    """拿来判断「哪段人工补充和我有关」的名字:表名;接口文档的标签和路径段。"""
    stem = PurePosixPath(rel).stem.lower()
    ids = {stem}
    if rel.startswith(API_FOLDER + "/"):
        for _, path, _ in _endpoints(body):
            ids |= {seg.lower() for seg in path.split("/") if seg and "{" not in seg}
    return {i for i in ids if len(i) >= 4 and i not in _STOP}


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
        out[f"{folder}/{docs._safe_filename(name)}.md"] = _page(f"表 {name}" if current else f"表 {schema}.{name}", "数据库表结构",
                                                                 "## 结构\n\n" + body)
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
                         + (f"| 参数 | 位置 | 必填 | 说明 |\n|---|---|---|---|\n{ps}\n" if ps else ""))
        out[f"{folder}/{docs._safe_filename(tag)}.md"] = _page(f"接口 {api} · {tag}", "接口规格(OpenAPI)", "\n".join(parts))
    return out, folders


class _BizIndex:
    """业务文档(「系统/」以外)的段落,刷新开始时读一次、分好词;每篇表/接口文档只在内存里打分。
    原来每篇都调 search.search:两次全文检索各拉 200 篇正文再分词,1000 多篇就是几十万次分词,刷新慢在这里。"""
    def __init__(self, w):
        self.rows = [(rel, title, h, text) for rel, title, body in docs.all_docs(w) if not rel.startswith("系统/")
                     for h, text in search.sections(body) or [("(开头)", "")]]
        self.toks = [search.tokens(f"{t} {h} {x}") for _, t, h, x in self.rows]

    def top(self, query: str, k: int = 2) -> list[str]:
        if not self.rows or not query.strip():
            return []
        scored = sorted(zip(self.rows, search.bm25(self.toks, search.tokens(query))), key=lambda z: -z[1])
        return [f"{t} · {h}: {search._snippet(x)}" for (_, t, h, x), s in scored[:k] if s > 0]


def _interp_inputs(w, rel: str, body: str, notes: dict, tables: dict, endpoints: list, biz: "_BizIndex | None" = None) -> dict:
    ids = _ids(rel, body)
    related = {r: n for r, n in notes.items() if r != rel and any(i in n.lower() for i in ids)}
    if rel.startswith(DB_FOLDER + "/"):
        stem = _table_stem(PurePosixPath(rel).stem)
        linked = [f"{m} {p} {s}".strip() for m, p, s in endpoints if len(stem) >= 4 and stem in _norm(p)][:15]
    else:
        paths = _norm(" ".join(p for _, p, _ in _endpoints(body)))
        linked = [f"{t}: {c}" for t, (stem, c) in sorted(tables.items()) if len(stem) >= 4 and stem in paths][:5]
    biz = biz or _BizIndex(w)
    return {"own": notes.get(rel, ""), "related": related, "linked": linked,
            "biz": biz.top(" ".join(sorted(ids)[:6])) if ids else []}


def _interpret(title: str, body: str, inp: dict) -> str:
    parts = [f"## 对象\n{title}\n\n## 结构\n{body[:8000]}"]
    if inp["own"]:
        parts.append(f"## 本条的人工补充(必须遵守)\n{inp['own']}")
    if inp["related"]:
        parts.append("## 相关条目的人工补充(必须遵守)\n" + "\n\n".join(f"[{r}]\n{n}" for r, n in sorted(inp["related"].items())))
    if inp["linked"]:
        parts.append("## 可能相关的接口或表\n" + "\n".join(inp["linked"]))
    if inp["biz"]:
        parts.append("## 相关业务文档片段\n" + "\n".join(inp["biz"]))
    return llm.complete(INTERP_SYSTEM, "\n\n".join(parts), effort="low", max_tokens=1500, purpose="interpret").strip()


# 进度(给「LLM」徽章看)。ponytail: 只在本进程内可见;CLI 另起进程跑的 kb refresh 看不到进度,只看得到完成时间
STATUS = {"running": False, "phase": "", "done": 0, "total": 0, "started": 0, "errors": []}   # errors:上一轮哪些数据源失败
_LOCK = threading.Lock()
_TICK = threading.Lock()


class Busy(RuntimeError):
    pass


def _set(w, k: str, v) -> None:
    with w.db.tx():
        w.db.q("DELETE FROM kb_settings WHERE k = ?", (k,))
        w.db.q("INSERT INTO kb_settings (k, v) VALUES (?, ?)", (k, str(v)))


def _get_raw(w, k: str) -> str | None:
    r = w.db.one("SELECT v FROM kb_settings WHERE k = ?", (k,))
    return r[0] if r else None


def _get(w, k: str):
    r = w.db.one("SELECT v FROM kb_settings WHERE k = ?", (k,))
    return int(float(r[0])) if r else None


def _sources_sig() -> str:
    """数据源配置的指纹(只存哈希,不存连接串):改了 .env 里的接口地址/数据库,重启后立刻刷新,不等满间隔。"""
    c = K.current().cfg
    raw = [getattr(c, "openapi_urls", "") or "", getattr(c, "mysql_dsn", "") or "",
           *(os.environ.get(k, "") for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_NAME"))]
    return hashlib.sha256("\x00".join(raw).encode()).hexdigest()[:16]


def status(w: ws.Workspace) -> dict:
    hours = float(getattr(K.current().cfg, "refresh_hours", 0) or 0)
    last = _get(w, "refresh_last_at")
    return {**STATUS, "last_refresh": last, "last_interp": _get(w, "interp_last_at"),
            "next_refresh": int(last + hours * 3600) if last and hours > 0 else None}


def run(w: ws.Workspace) -> dict:
    """同一进程里同时只跑一个;已经在跑就抛 Busy。"""
    if not _LOCK.acquire(blocking=False):
        raise Busy("正在刷新中,稍后再试")
    STATUS.update(running=True, phase="同步结构", done=0, total=0, started=int(time.time()))
    try:
        r = _run(w)
        STATUS["errors"] = r["errors"]
        return r
    except Exception as e:
        STATUS["errors"] = [f"{type(e).__name__}: {e}"]
        raise
    finally:
        STATUS.update(running=False, phase="")
        _LOCK.release()


def _run(w: ws.Workspace) -> dict:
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
        pages, _ = api_docs(eps)
        wanted.update(pages)
        failed = {f"{API_FOLDER}/{docs._safe_filename(e['api'])}" for e in eps if "error" in e}
        managed.append(API_FOLDER)          # 整个接口目录都由刷新管理(改名后旧文件夹会被清掉);拉取失败的项目保留原文档
    else:
        failed = set()
    # 旧文档里的人工补充(人写的,原样接回)和上次的 AI 解读(输入没变就沿用)
    rows = w.db.q("SELECT path, title, body FROM kb_docs WHERE live = 1 AND path LIKE ?", ("系统/%",))
    olds, old_titles = {r: b for r, _, b in rows}, {r: t for r, t, _ in rows}
    manual, notes, prev = {}, {}, {}
    for rel, b in olds.items():
        m = MANUAL_RE.search(b)
        if m:
            manual[rel] = b[m.start():]
            notes[rel] = b[m.end():].strip()
        im = INTERP_RE.search(b)
        if im and MARK_RE.search(im.group(1)):
            prev[rel] = (MARK_RE.sub("", im.group(1)).strip(), MARK_RE.search(im.group(1)).group(1))
    # 接口文件夹改了名:人工补充跟着同名文档(同一个 tag)搬到新位置
    for rel in [r for r in manual if r.startswith(API_FOLDER + "/") and r not in wanted]:
        same = [r for r in wanted if r.startswith(API_FOLDER + "/") and PurePosixPath(r).name == PurePosixPath(rel).name and r not in manual]
        if len(same) == 1:
            manual[same[0]], notes[same[0]] = manual[rel], notes[rel]
    tables = {PurePosixPath(r).stem: (_table_stem(PurePosixPath(r).stem), t) for r, (t, _, _) in wanted.items()
              if r.startswith(DB_FOLDER + "/")}
    eps = [e for r, (_, _, b) in wanted.items() if r.startswith(API_FOLDER + "/") for e in _endpoints(b)]
    plan, biz = {}, _BizIndex(w)
    for rel, (title, src, body) in wanted.items():
        inp = _interp_inputs(w, rel, body, notes, tables, eps, biz)
        mark = hashlib.sha256(json.dumps([body, inp], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
        plan[rel] = (inp, mark)

    # 只重读输入变了的(人工补充、结构、相关文档变了;第一次就是全部)。有人工补充的排前面
    todo = sorted((r for r, (_, mark) in plan.items() if prev.get(r, ("", ""))[1] != mark),
                  key=lambda r: (not plan[r][0]["own"], not plan[r][0]["related"], r))
    fresh: dict[str, str] = {}
    if todo and llm.available():
        STATUS.update(phase="解读中", total=len(todo))
        tok = K.CALL_CTX.set(K.CallCtx(user=AUTHOR, role="admin", origin="system"))
        try:
            def one(rel):
                try:
                    return rel, _interpret(wanted[rel][0], wanted[rel][2], plan[rel][0])
                except Exception as e:  # noqa: BLE001 — 一张表解读失败不影响别的,下轮再试
                    errors.append(f"解读 {rel}: {type(e).__name__}: {e}")
                    return rel, ""
                finally:
                    with _TICK:
                        STATUS["done"] += 1
            with ThreadPoolExecutor(8) as pool:
                futs = [pool.submit(contextvars.copy_context().run, one, r) for r in todo]
                fresh = {r: t for r, t in (f.result() for f in futs) if t}
        finally:
            K.CALL_CTX.reset(tok)
        if fresh:
            _set(w, "interp_last_at", int(time.time()))

    STATUS.update(phase="写入")
    changed, removed = [], []
    for rel, (title, src, body) in wanted.items():
        if rel in fresh:
            interp, mark = fresh[rel], plan[rel][1]
        else:                                   # 没轮到 / 模型不可用:沿用旧解读和旧指纹,下轮再做
            interp, mark = prev.get(rel, ("", ""))
        full = _compose(title, src, body, interp, mark, manual.get(rel, ""))
        old = olds.get(rel)
        if old == full and old_titles.get(rel) == title:
            continue                            # 没变:不碰库(1000 多篇每篇省一次加锁事务)
        if old is not None and old != full and INTERP_RE.sub("", old) == INTERP_RE.sub("", full):
            docs.replace_body(w, rel, full)     # 只有 AI 解读变了:更新内容,不新增版本
            changed.append(rel)
        elif docs.upsert(w, rel, title, full, AUTHOR, "自动刷新数据源文档"):
            changed.append(rel)
    for rel, _, _ in docs.all_docs(w, with_body=False):
        if rel not in wanted and any(rel.startswith(f + "/") for f in managed) and not any(rel.startswith(f + "/") for f in failed):
            docs.delete(w, rel, AUTHOR)
            removed.append(rel)
    if API_FOLDER in managed:          # 改名后留下的空接口文件夹一并删掉
        live = {docs._folder(r) for r, _, _ in docs.all_docs(w, with_body=False)}
        for (f,) in w.db.q("SELECT path FROM kb_folders WHERE path LIKE ?", (API_FOLDER + "/%",)):
            if not any(d == f or d.startswith(f + "/") for d in live):
                w.db.q("DELETE FROM kb_folders WHERE path = ?", (f,))
                removed.append(f + "/"); w.db.bump()
    _set(w, "refresh_last_at", int(time.time()))
    _set(w, "refresh_sig", _sources_sig())
    return {"changed": changed, "removed": removed, "errors": errors, "interpreted": len(fresh),
            "pending": max(0, len(todo) - len(fresh)), "rev": w.db.version() if changed or removed else ""}


def configured() -> bool:
    return sqltool.configured() or apitool.configured()


def start_scheduler(w: ws.Workspace) -> threading.Thread | None:
    """服务启动时调用:后台线程按 refresh_hours 定时刷新(先立即跑一次)。没配数据源或间隔为 0 就不启动。"""
    hours = float(getattr(K.current().cfg, "refresh_hours", 0) or 0)
    if hours <= 0 or not configured():
        return None

    def loop():
        last = _get(w, "refresh_last_at")          # 记在库里:重启/更新服务不会提前多跑一轮
        if last and _get_raw(w, "refresh_sig") == _sources_sig():     # 数据源配置改过就立刻跑
            time.sleep(max(0, last + hours * 3600 - time.time()))
        while True:
            try:
                r = run(w)
                if r["changed"] or r["removed"] or r["errors"]:
                    print(f"[refresh] 更新 {len(r['changed'])} 删除 {len(r['removed'])} 解读 {r['interpreted']} "
                          f"待解读 {r['pending']} 错误 {r['errors'][:5]}")
            except Busy:
                pass
            except Exception as e:  # noqa: BLE001 — 定时任务不能因一次失败就停
                print(f"[refresh] 失败: {type(e).__name__}: {e}")
            time.sleep(hours * 3600)

    t = threading.Thread(target=loop, name="kb-refresh", daemon=True)
    t.start()
    return t

