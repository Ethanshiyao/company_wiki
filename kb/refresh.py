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

from . import apitool, attext, docs, llm, search, sqltool
from . import notes as kbnotes
from . import kernel as K
from . import workspace as ws

DB_FOLDER = "系统/数据库"
API_FOLDER = "系统/接口"
AUTHOR = "system"
NOTE = ("> 本文由系统根据{src}自动生成并定时刷新。「AI 解读」是模型结合结构、相关接口/表和人工补充写的,其余照抄数据源,手改会被覆盖。\n"
        "> 发现理解错了:在页面的「人工补充」里记一条(或在训练模式里告诉 AI)。它优先于 AI 解读、不随刷新丢失,"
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


def _struct(rel: str, doc: str) -> dict[str, str]:
    """结构里可比对的部分:表 → {列: 类型};接口 → {"METHOD 路径": "参数,参数"}。doc 可以是整篇旧文档。"""
    m = MANUAL_RE.search(doc)
    doc = INTERP_RE.sub("", doc[:m.start()] if m else doc)
    if rel.startswith(DB_FOLDER + "/"):
        return {c: t.strip() for c, t in re.findall(r"(?m)^\| `([^`]+)` \| ([^|]*) \|", doc)}
    out = {}
    for block in re.split(r"(?m)(?=^## \w+ `)", doc):
        h = re.match(r"## (\w+) `([^`]+)`", block)
        if h:
            out[f"{h.group(1)} {h.group(2)}"] = ",".join(sorted(re.findall(r"(?m)^\| `([^`]+)` \|", block)))
    return out


def _diff(rel: str, old: str, new: str) -> dict | None:
    a, b = _struct(rel, old), _struct(rel, new)
    if not a or a == b:
        return None
    what = "字段" if rel.startswith(DB_FOLDER + "/") else "接口"
    return {"what": what, "added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
            "changed": {k: (a[k], b[k]) for k in sorted(set(a) & set(b)) if a[k] != b[k]}}


def _stale_reason(note: dict, rel: str, d: dict) -> str:
    """这条条目提到的东西是不是被删了/改了。返回原因;没受影响返回空串。"""
    text = note["body"].lower()
    anchors = {t.split("#")[1].lower() for t in note["targets"] if t.split("#")[0] == rel and "#" in t}

    def hit(name: str) -> bool:
        key = name.split(" ", 1)[-1].lower()            # 接口用路径部分去对
        return key in anchors or (len(key) >= 3 and re.search(r"(?<![a-z0-9_])" + re.escape(key) + r"(?![a-z0-9_])", text) is not None)
    for name in d["removed"]:
        if hit(name):
            return f"{d['what']} {name} 已不存在"
    for name, (o, n) in d["changed"].items():
        if hit(name):
            return f"{d['what']} {name} 变了:{o or '(无)'} → {n or '(无)'}"
    return ""


def _struct_links(wanted: dict) -> list[tuple[str, str, str, str]]:
    """结构推断的关联:接口路径里出现表名 → 接口文档—表;xxx_id 列 → 同库的 xxx 表。
    ponytail: 名字匹配会误连(通用词已排除),只当「可能相关」用;接上源码后按调用链换掉。"""
    dbs = {r: _table_stem(PurePosixPath(r).stem) for r in wanted if r.startswith(DB_FOLDER + "/")}
    apis = {r: _norm(" ".join(p for _, p, _ in _endpoints(b))) for r, (_, _, b) in wanted.items() if r.startswith(API_FOLDER + "/")}
    by_stem: dict[tuple, list[str]] = {}
    for r, stem in dbs.items():
        by_stem.setdefault((str(PurePosixPath(r).parent), stem), []).append(r)
    out = []
    for r, stem in dbs.items():
        if len(stem) >= 5 and stem not in _STOP:
            out += [(r, a, "读写(推断)", f"接口路径里出现表名 {PurePosixPath(r).stem}") for a, paths in apis.items() if stem in paths][:5]
        for col in _struct(r, wanted[r][2]):
            if col.lower().endswith("_id") and len(col) > 6:
                for t in by_stem.get((str(PurePosixPath(r).parent), _table_stem(col[:-3])), []):
                    out.append((r, t, "引用(推断)", f"{PurePosixPath(r).stem}.{col}"))
    return out


def change_report(w) -> dict | None:
    raw = _get_raw(w, "change_report")
    return json.loads(raw) if raw else None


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


def _interp_inputs(w, rel: str, body: str, notes: dict, tables: dict, endpoints: list, biz: "_BizIndex | None" = None,
                   peers: dict | None = None) -> dict:
    ids = _ids(rel, body)
    related = {r: n for r, n in notes.items() if r != rel and any(i in n.lower() for i in ids)}
    if rel.startswith(DB_FOLDER + "/"):
        stem = _table_stem(PurePosixPath(rel).stem)
        linked = [f"{m} {p} {s}".strip() for m, p, s in endpoints if len(stem) >= 4 and stem in _norm(p)][:15]
    else:
        paths = _norm(" ".join(p for _, p, _ in _endpoints(body)))
        linked = [f"{t}: {c}" for t, (stem, c) in sorted(tables.items()) if len(stem) >= 4 and stem in paths][:5]
    biz = biz or _BizIndex(w)
    inp = {"own": notes.get(rel, ""), "related": related, "linked": linked,
           "biz": biz.top(" ".join(sorted(ids)[:6])) if ids else []}
    if (peers or {}).get(rel):              # 有才加这个键:没有关联的文档指纹不变,不会全库重读一遍
        inp["peers"] = sorted(peers[rel])
    return inp


def _interpret(title: str, body: str, inp: dict) -> str:
    parts = [f"## 对象\n{title}\n\n## 结构\n{body[:8000]}"]
    if inp["own"]:
        parts.append(f"## 本条的人工补充(必须遵守)\n{inp['own']}")
    if inp["related"]:
        parts.append("## 相关条目的人工补充(必须遵守)\n" + "\n\n".join(f"[{r}]\n{n}" for r, n in sorted(inp["related"].items())))
    if inp.get("peers"):
        parts.append("## 训练者确认的相关对象\n" + "\n".join(p.split(" @")[0] for p in inp["peers"]))
    if inp["linked"]:
        parts.append("## 可能相关的接口或表\n" + "\n".join(inp["linked"]))
    if inp["biz"]:
        parts.append("## 相关业务文档片段\n" + "\n".join(inp["biz"]))
    return llm.complete(INTERP_SYSTEM, "\n\n".join(parts), effort="low", max_tokens=1500, purpose="interpret").strip()


# 进度(给「LLM」徽章看)。ponytail: 只在本进程内可见;CLI 另起进程跑的 kb refresh 看不到进度,只看得到完成时间
STATUS = {"running": False, "phase": "", "done": 0, "total": 0, "started": 0, "errors": []}   # errors:上一轮哪些数据源失败
_LOCK = threading.Lock()
_TICK = threading.Lock()


GROUP_SYSTEM = """你在给一个企业知识库整理数据源。下面每一项是一个接口来源或一个数据库,附它的一部分文档(标题和第一句说明)。
判断每一项属于公司的哪个业务系统(如 CBS、WMS、BMS):同一个系统的接口来源和数据库要归到同一个系统名下。
- 「已有系统」里有合适的就沿用它的名字,一个字都不要改;确实是新系统,才起一个简短的名字(通用的缩写或叫法)。
- 依据名字和文档里的业务内容判断;两样都看不出属于哪个系统的,system 填空串,不要硬凑。"""
GROUP_SCHEMA = {"type": "object", "required": ["items"], "additionalProperties": False, "properties": {"items": {"type": "array", "items": {
    "type": "object", "required": ["source", "system"], "additionalProperties": False,
    "properties": {"source": {"type": "string", "description": "原样抄回这一项的路径"}, "system": {"type": "string"}}}}}}


def group_systems(w) -> dict[str, str]:
    """还没归到系统的接口来源、数据库:让模型按内容归一次类,记进库里(之后不再问;人可以在训练里改,或用 KB_SYSTEMS 覆盖)。"""
    todo = docs.ungrouped(w)
    if not todo or not llm.available():
        return {}
    def sample(d):
        rows = w.db.q("SELECT title, body FROM kb_docs WHERE live = 1 AND (folder = ? OR folder LIKE ?) ORDER BY path LIMIT 12", (d, d + "/%"))
        return f"- {d}\n" + "\n".join(f"  · {t}:{docs.gist(b, 60)}" for t, b in rows)
    have = ";".join(f"{n}({'、'.join(x.split('/')[-1] for x in ds)})" for n, ds in docs.systems(w).items()) or "(还没有)"
    out = llm.complete_json(GROUP_SYSTEM, f"已有系统:{have}\n\n待归类:\n" + "\n".join(sample(d) for d in todo), GROUP_SCHEMA,
                            effort="low", max_tokens=4000, purpose="group_systems")
    got = {i["source"]: (i.get("system") or "").strip() for i in out.get("items", []) if i.get("source") in todo}
    if got:
        docs.assign_systems(w, got)
    return got


IMPACT_MAX = 20     # 每轮最多让模型看这么多篇「可能受影响」的业务文档
IMPACT_SYSTEM = """一张数据库表或一组接口的结构刚刚变了。下面是这次变化,和一篇提到它的业务文档。判断这篇文档里有没有因此变得不对、或很可能已经过期的内容。
- 只看这次变化直接影响到的地方:文档用到了被删除、被改名或类型/参数变了的字段、接口,或者依赖它们的规则。
- 文档只是提到这张表或这组接口、没有用到变了的那部分 → affected 填 false,note 留空。
- 文档用到了变了的字段或接口,但文档里写的话和这次变化并不矛盾(例如字段只是类型、长度变了,而文档没有写类型或长度)→ 也填 false。
  必须能指出文档里具体哪句话现在不成立了,才算受影响;"可能依赖""也许过期"这种推测不算。
- affected 为 true 时,note 用一两句话写清楚:文档哪一节的哪句话说了什么,而现在实际变成了什么。只陈述事实,不要写"建议修改"这类话,不要猜变化的原因。"""
IMPACT_SCHEMA = {"type": "object", "required": ["affected", "note"], "additionalProperties": False,
                 "properties": {"affected": {"type": "boolean"}, "note": {"type": "string"}}}


def suggest_impacts(w, changes: list[tuple[str, str, dict]]) -> tuple[int, int]:
    """表 / 接口结构变了:找出提到它的业务文档,让模型判断哪句话可能过期,记成待确认的「AI 建议」(挂在业务文档和变了的对象上)。
    不改正文。changes = [(对象路径, 标题, _diff 的结果)];返回 (记了几条, 因为超出上限没看的篇数)。
    ponytail: 只在发现变化的那一轮看一次;那轮模型不可用就没有建议,变化本身仍在「变更报告」里。"""
    changes = [(rel, t, d) for rel, t, d in changes if d["removed"] or d["changed"]]      # 只是多了字段/接口,不会让文档过期
    if not changes or not llm.available():
        return 0, 0
    biz = [(rel, title, body) for rel, title, body in docs.all_docs(w) if not rel.startswith(docs.SYS_ROOT + "/")]
    jobs = []
    for rel, title, d in changes:
        touched = list(d["removed"]) + list(d["changed"])
        keys = [PurePosixPath(rel).stem] if d["what"] == "字段" else [k.split(" ", 1)[-1] for k in touched]   # 表名;或变了的接口路径
        pats = [re.compile(r"(?<![a-z0-9_])" + re.escape(k.lower()) + r"(?![a-z0-9_])") for k in keys if len(k) >= 3]
        linked = {x["path"] for x in kbnotes.neighbors(w, rel)}
        lines = ([f"删除的{d['what']}:" + "、".join(d["removed"])] if d["removed"] else []) + [
            f"变了的{d['what']} {k}:{o or '(无)'} → {n or '(无)'}" for k, (o, n) in d["changed"].items()] + (
            [f"新增的{d['what']}(改名时对照用):" + "、".join(d["added"])] if d["added"] else [])
        desc = f"{title}({rel})\n" + "\n".join(lines)[:3000]
        jobs += [(b_rel, b_title, body, rel, desc) for b_rel, b_title, body in biz
                 if b_rel in linked or any(p.search(body.lower()) for p in pats)]
    made = 0
    tok = K.CALL_CTX.set(K.CallCtx(user=AUTHOR, role="admin", origin="system"))
    try:
        for b_rel, b_title, body, rel, desc in jobs[:IMPACT_MAX]:
            r = llm.complete_json(IMPACT_SYSTEM, f"## 这次变化\n{desc}\n\n## 业务文档:{b_title}({b_rel})\n{body[:12000]}", IMPACT_SCHEMA,
                                  effort="low", max_tokens=1500, purpose="impact", doc=b_rel)
            if r.get("affected") and (r.get("note") or "").strip():
                made += kbnotes.suggest(w, [(b_rel, ""), (rel, "")], r["note"], "结构变化 · " + desc.replace("\n", ";")[:440])[1]
    finally:
        K.CALL_CTX.reset(tok)
    return made, max(0, len(jobs) - IMPACT_MAX)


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
    legacy, prev = {}, {}                   # legacy:文档里手写的「## 人工补充」(旧做法),本轮迁成知识条目
    for rel, b in olds.items():
        m = MANUAL_RE.search(b)
        if m and b[m.end():].strip():
            legacy[rel] = b[m.end():].strip()
        im = INTERP_RE.search(b)
        if im and MARK_RE.search(im.group(1)):
            prev[rel] = (MARK_RE.sub("", im.group(1)).strip(), MARK_RE.search(im.group(1)).group(1))
    # 接口文件夹改了名:条目和关联跟着同名文档(同一个 tag)搬到新位置
    moved = {}
    for rel in [r for r in olds if r.startswith(API_FOLDER + "/") and r not in wanted
                and not any(r.startswith(f + "/") for f in failed)]:
        same = [r for r in wanted if r.startswith(API_FOLDER + "/") and PurePosixPath(r).name == PurePosixPath(rel).name and r not in olds]
        if len(same) == 1:
            moved[rel] = same[0]
            if rel in legacy:
                legacy[same[0]] = legacy.pop(rel)
    attached = kbnotes.for_docs(w, list(olds))
    notes = {moved.get(r, r): "\n".join(kbnotes.lines(ns, r)) for r, ns in attached.items()}
    for rel, text in legacy.items():
        notes[rel] = (notes.get(rel, "") + "\n" + text).strip()
    peers: dict[str, list[str]] = {}        # 人确认的相关对象 + 它当前结构的指纹:对方结构变了,这边也重读
    for s_, d_ in w.db.q("SELECT src, dst FROM kb_links WHERE origin = 'human'"):
        for a_, b_ in ((s_, d_), (d_, s_)):
            if b_ in wanted:
                peers.setdefault(a_, []).append(f"{wanted[b_][0]} @{hashlib.sha256(wanted[b_][2].encode()).hexdigest()[:8]}")
    tables = {PurePosixPath(r).stem: (_table_stem(PurePosixPath(r).stem), t) for r, (t, _, _) in wanted.items()
              if r.startswith(DB_FOLDER + "/")}
    eps = [e for r, (_, _, b) in wanted.items() if r.startswith(API_FOLDER + "/") for e in _endpoints(b)]
    plan, biz = {}, _BizIndex(w)
    for rel, (title, src, body) in wanted.items():
        inp = _interp_inputs(w, rel, body, notes, tables, eps, biz, peers)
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
        full = _compose(title, src, body, interp, mark, "")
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
    for old, new in moved.items():
        kbnotes.retarget(w, old, new)
    for rel, text in legacy.items():        # 旧的手写补充 → 知识条目(同文同对象的不重复建)
        if rel in wanted and not any(n["body"].strip() == text for n in kbnotes.for_docs(w, [rel]).get(rel, [])):
            kbnotes.save(w, [rel], text[:4000], "迁移")
    kbnotes.replace_struct(w, _struct_links(wanted))
    STATUS.update(phase="解析附件")
    tok = K.CALL_CTX.set(K.CallCtx(user=AUTHOR, role="admin", origin="system"))
    try:
        attext.backfill(w)
    except Exception as e:  # noqa: BLE001 — 附件补解析失败不影响表结构和接口的刷新
        errors.append(f"解析附件: {type(e).__name__}: {e}")
    try:
        group_systems(w)
    except Exception as e:  # noqa: BLE001 — 归类失败只影响星图分组和业务文件夹,明天再试
        errors.append(f"系统归类: {type(e).__name__}: {e}")
    finally:
        K.CALL_CTX.reset(tok)
    items, diffs = [], []
    for rel in sorted(set(olds) & set(wanted)):
        d = _diff(rel, olds[rel], wanted[rel][2])
        if not d:
            continue
        diffs.append((rel, wanted[rel][0], d))
        flagged = []
        for n in kbnotes.for_docs(w, [rel]).get(rel, []):
            why = _stale_reason(n, rel, d) if n["status"] == "active" else ""
            if why:
                kbnotes.set_status(w, n["id"], "review", why)
                flagged.append(n["id"])
        items.append({"path": rel, "title": wanted[rel][0], "added": d["added"][:10], "removed": d["removed"][:10],
                      "changed": [f"{k}: {o} → {n}"[:200] for k, (o, n) in list(d["changed"].items())[:10]],
                      "affected": [x["path"] for x in kbnotes.neighbors(w, rel, 8)], "notes": flagged})
    gone = [r for r in removed if not r.endswith("/") and r not in moved]
    for rel, ns in (kbnotes.for_docs(w, gone) if gone else {}).items():
        for n in ns:
            if n["status"] == "active":
                kbnotes.set_status(w, n["id"], "review", f"对象已不存在:{rel}")
    impacts = 0
    try:
        impacts, skipped = suggest_impacts(w, diffs)
        if skipped:
            errors.append(f"可能受结构变化影响的业务文档太多,有 {skipped} 篇这轮没有检查(每轮上限 {IMPACT_MAX} 篇),请对照变更报告人工看一下")
    except Exception as e:  # noqa: BLE001 — 建议生成失败不影响刷新本身
        errors.append(f"检查受影响的业务文档: {type(e).__name__}: {e}")
    if items:                               # 没变化就保留上一份,方便事后看
        _set(w, "change_report", json.dumps({"at": int(time.time()), "items": items[:40], "more": max(0, len(items) - 40)},
                                            ensure_ascii=False))
    _set(w, "refresh_last_at", int(time.time()))
    _set(w, "refresh_sig", _sources_sig())
    return {"changed": changed, "structure_changes": len(items), "removed": removed, "errors": errors, "interpreted": len(fresh), "impacts": impacts,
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

