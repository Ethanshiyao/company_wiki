"""全库检索:BM25 打分到每个 ## 段落,零 token、无向量库。中文装了 jieba 用真词切分,否则二元组。

MySQL 下先用全文索引(ngram)挑出候选文档,再在候选里按段落打 BM25;SQLite(本地)直接全量。"""

from __future__ import annotations

import math
import re
from collections import Counter

from . import docs, notes
from . import workspace as ws

try:
    import logging as _logging
    import warnings as _warnings

    with _warnings.catch_warnings():
        _warnings.simplefilter("ignore")
        import jieba
    jieba.setLogLevel(_logging.WARNING)
    _HAS_JIEBA = True
except ImportError:  # pragma: no cover
    _HAS_JIEBA = False

_KEEP = re.compile(r"[a-z0-9一-鿿]")
K1, B = 1.5, 0.75


def _en(t: str) -> str:
    """英文复数归一(查询和正文用同一规则,所以 orders 能命中 order)。
    ponytail: 只处理复数;要 cancel/cancellation 这种词干归并再上真正的 stemmer。"""
    if len(t) > 3 and t.isascii() and t.isalpha():
        if t.endswith("ies"):
            return t[:-3] + "y"
        if t.endswith("s") and not t.endswith(("ss", "us", "is")):
            return t[:-1]
    return t


def tokens(text: str) -> list[str]:
    return [_en(t) for t in _tokens(text)]


def _tokens(text: str) -> list[str]:
    text = (text or "").lower()
    if _HAS_JIEBA:
        return [t for t in jieba.cut(text, cut_all=False) if _KEEP.search(t)]
    out: list[str] = []
    for run in re.findall(r"[a-z0-9_]+|[一-鿿]+", text):
        if run[0].isascii() or len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def bm25(corpus: list[list[str]], query: list[str]) -> list[float]:
    n = len(corpus)
    if not n:
        return []
    avgdl = sum(len(t) for t in corpus) / n or 1.0
    df: Counter = Counter(t for toks in corpus for t in set(toks))
    out = []
    for toks in corpus:
        tf, dl, s = Counter(toks), len(toks), 0.0
        for t in set(query):
            f = tf.get(t, 0)
            if f:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * f * (K1 + 1) / (f + K1 * (1 - B + B * dl / avgdl))
        out.append(s)
    return out


def sections(body: str) -> list[tuple[str, str]]:
    """按 ## 切段:[(标题, 段落全文)];开头无标题部分记为「(开头)」。"""
    parts = re.split(r"(?m)(?=^##\s)", body)
    out = []
    for part in parts:
        if not part.strip():
            continue
        first = part.lstrip().splitlines()[0]
        out.append((first.lstrip("# ").strip() if first.startswith("##") else "(开头)", part))
    return out


_BOILER = re.compile(r"^>\s*(本文由系统|发现理解错了|纠正和业务含义)|^<!--.*-->$|^\|[-| ]+\|$|^\|\s*(参数|列)\s*\|\s*(位置|类型)|^AI 可直接调用")   # 自动文档的说明行、指纹注释、表格分隔线


def _snippet(text: str, n: int = 160) -> str:
    s = " ".join(ln.strip() for ln in text.splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#") and not _BOILER.search(ln.strip()))
    s = re.sub(r"\s+", " ", re.sub(r"[|`*]", " ", s)).strip()        # 表格竖线、代码反引号、加粗星号不进摘要
    return s[:n] + ("…" if len(s) > n else "")


CANDIDATES = 200


def _rows(w: ws.Workspace, q: str) -> list[tuple]:
    if w.db.dialect != "mysql":
        return docs.all_docs(w)
    # 两路候选:ngram(中文,按字对)+ 按单词切的正文索引(英文;ngram 下英文常见字母对会命中几乎所有英文文档)。
    # 两个索引的列不同,MySQL 才能按 MATCH 的列找到对应索引。
    seen, out = set(), []
    for cols in ("title, body", "body"):
        for r in w.db.q(f"SELECT path, title, body FROM kb_docs WHERE live = 1 AND MATCH({cols}) AGAINST (?) "
                        f"ORDER BY MATCH({cols}) AGAINST (?) DESC LIMIT ?", (q, q, CANDIDATES)):
            if r[0] not in seen:
                seen.add(r[0]); out.append(r)
    return out


def _corpus(w: ws.Workspace, q: str) -> list[tuple[str, str, str, str]]:
    rows = list(_rows(w, q))
    if w.db.dialect == "mysql":          # 知识条目不在 kb_docs 的全文索引里:按条目文字再补一路候选
        live = notes.all_live(w)         # ponytail: 条目全量读进来打分;上万条时给 kb_notes 加全文索引
        sc = bm25([tokens(n["body"]) for n in live], tokens(q))
        want = {t.split("#")[0] for n, s in sorted(zip(live, sc), key=lambda z: -z[1])[:20] if s > 0 for t in n["targets"]}
        want -= {r[0] for r in rows}
        if want:
            rows += w.db.q("SELECT path, title, body FROM kb_docs WHERE live = 1 AND path IN (" + ",".join("?" * len(want)) + ")",
                           sorted(want))
    attached = notes.for_docs(w, [r[0] for r in rows])
    out = []
    for rel, title, body in rows:
        body += notes.section(attached.get(rel, []), rel)      # 条目拼在对象后面,成为它的「人工补充」一节
        out.extend((rel, title, h, text) for h, text in sections(body) or [("(开头)", "")])
    for rel, title, name, text in _attached(w, q):             # 附件解析出的文字:按段进语料,命中的那一段当片段
        out.extend((rel, title, f"附件 {name}", text[i:i + ATT_CHUNK]) for i in range(0, len(text), ATT_CHUNK - 100))
    return out


ATT_CHUNK, ATT_DOCS = 1500, 20


def _attached(w: ws.Workspace, q: str) -> list[tuple]:
    sql = "SELECT d.path, d.title, a.name, a.body FROM kb_attach_text a JOIN kb_docs d ON d.id = a.doc_id AND d.live = 1 WHERE a.body <> ''"
    if w.db.dialect != "mysql":      # ponytail: SQLite 全读进来打分,和文档一样;MySQL 走全文索引只取最相关的几个附件
        return w.db.q(sql)
    return w.db.q(sql + " AND MATCH(a.body) AGAINST (?) ORDER BY MATCH(a.body) AGAINST (?) DESC LIMIT ?", (q, q, ATT_DOCS))


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", (s or "").lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())


def _fuzzy(a: str, b: str) -> float:
    A, Bs = _bigrams(a), _bigrams(b)
    return len(A & Bs) / (min(len(A), len(Bs)) or 1) if A and Bs else 0.0


GREP_DOCS, GREP_LINES, LINE_CAP = 30, 80, 300


def grep(w: ws.Workspace, pattern: str, regex: bool = False, ignore_case: bool = True, folder: str = "") -> dict:
    """按原文(或正则)逐行查找:订单号、错误码、接口路径、配置项这类分词会切坏的字符串用它。
    库里先筛出包含它的文档(INSTR / REGEXP 两种库都支持),再在 Python 里取命中行和行号。"""
    pattern = pattern or ""
    if not pattern.strip() or len(pattern) > 200:
        raise ValueError("pattern 必填,且不超过 200 个字符")
    if regex:
        try:
            rx = re.compile(pattern, re.I if ignore_case else 0)
        except re.error as e:
            raise ValueError(f"正则写错了: {e}") from None
        cond, arg = ("REGEXP_LIKE(body, ?, 'i')" if ignore_case else "REGEXP_LIKE(body, ?, 'c')") \
            if w.db.dialect == "mysql" else "body REGEXP ?", (f"(?i){pattern}" if ignore_case and w.db.dialect != "mysql" else pattern)
        hit = lambda line: rx.search(line[:LINE_CAP * 4])   # noqa: E731  ponytail: Python re 无超时,行截断限制最坏情况
    else:
        cond, arg = ("INSTR(LOWER(body), LOWER(?)) > 0", pattern) if ignore_case else ("INSTR(body, ?) > 0", pattern)
        needle = pattern.lower() if ignore_case else pattern
        hit = lambda line: needle in (line.lower() if ignore_case else line)   # noqa: E731
    rows = w.db.q(f"SELECT path, title, body FROM kb_docs WHERE live = 1 AND {cond} ORDER BY path LIMIT ?",
                  (arg, GREP_DOCS * 4))
    out, lines = [], 0
    for path, title, body in rows:
        if folder and not path.startswith(folder.strip("/") + "/"):
            continue
        found = [(i, ln) for i, ln in enumerate(body.splitlines(), 1) if hit(ln)]
        if found:
            out.append({"path": path, "title": title,
                        "lines": [(i, ln.strip()[:LINE_CAP]) for i, ln in found[:max(1, GREP_LINES - lines)]], "total": len(found)})
            lines += len(out[-1]["lines"])
        if len(out) >= GREP_DOCS or lines >= GREP_LINES:
            break
    by_path = {d["path"]: d for d in out}
    for n in notes.all_live(w):          # 知识条目也按原文找,记在它挂的文档名下
        if not any(hit(ln) for ln in n["body"].splitlines()):
            continue
        for t in n["targets"]:
            p = t.split("#")[0]
            if folder and not p.startswith(folder.strip("/") + "/"):
                continue
            if p not in by_path:
                r = w.db.one("SELECT title FROM kb_docs WHERE live = 1 AND path = ?", (p,))
                if not r or len(out) >= GREP_DOCS:
                    continue
                by_path[p] = {"path": p, "title": r[0], "lines": [], "total": 0}
                out.append(by_path[p])
            by_path[p]["lines"].append((f"人工补充 #{n['id']}", " ".join(n["body"].split())[:LINE_CAP]))
            by_path[p]["total"] += 1
    return {"docs": out, "truncated": len(out) >= GREP_DOCS or lines >= GREP_LINES}


def search(w: ws.Workspace, query: str, k: int = 8, per_doc: bool = False) -> list[dict]:
    """per_doc=False:段落级命中(给 AI 当上下文);True:每篇只出一行(给检索框),并加标题模糊匹配。"""
    q = (query or "").strip()
    corpus = _corpus(w, q) if q else []
    if per_doc and w.db.dialect == "mysql":       # 标题模糊匹配要覆盖全库(只读标题,不读正文)
        have = {c[0] for c in corpus}
        corpus += [(p, t, "(开头)", "") for p, t, _ in docs.all_docs(w, with_body=False) if p not in have and _fuzzy(q, t) > 0.3]
    if not corpus:
        return []
    scores = bm25([tokens(f"{t} {h} {x}") for (_, t, h, x) in corpus], tokens(q))
    if not per_doc:
        ranked = sorted(zip(corpus, scores), key=lambda z: -z[1])[:k]
        return [{"path": r, "title": t, "heading": h, "snippet": _snippet(x), "score": round(s, 2)}
                for (r, t, h, x), s in ranked if s > 0]
    best: dict = {}
    for (r, t, h, x), s in zip(corpus, scores):
        if r not in best or s > best[r][3]:
            best[r] = (t, h, x, s)
    top = max((b[3] for b in best.values()), default=0) or 1.0
    ranked = sorted(((r, b, 0.7 * b[3] / top + 0.3 * _fuzzy(q, b[0])) for r, b in best.items()), key=lambda z: -z[2])
    return [{"path": r, "title": t, "heading": h, "snippet": _snippet(x), "score": round(sc, 3)}
            for r, (t, h, x, _), sc in ranked[:k] if sc > 0.04]
