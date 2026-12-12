"""全库检索:BM25 打分到每个 ## 段落,零 token、无向量库。中文装了 jieba 用真词切分,否则二元组。"""

from __future__ import annotations

import math
import re
from collections import Counter

from . import workspace as ws
from .docs import title_of
from .frontmatter import load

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


def tokens(text: str) -> list[str]:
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


def _snippet(text: str, n: int = 160) -> str:
    s = " ".join(ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#"))
    return s[:n] + ("…" if len(s) > n else "")


def _corpus(w: ws.Workspace) -> list[tuple[str, str, str, str]]:
    out = []
    for p in w.docs():
        try:
            d = load(p)
        except (ValueError, OSError):
            continue
        title, rel = title_of(d, p), w.rel(p)
        out.extend((rel, title, h, text) for h, text in sections(d.body) or [("(开头)", "")])
    return out


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", (s or "").lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())


def _fuzzy(a: str, b: str) -> float:
    A, Bs = _bigrams(a), _bigrams(b)
    return len(A & Bs) / (min(len(A), len(Bs)) or 1) if A and Bs else 0.0


def search(w: ws.Workspace, query: str, k: int = 8, per_doc: bool = False) -> list[dict]:
    """per_doc=False:段落级命中(给 AI 当上下文);True:每篇只出一行(给检索框),并加标题模糊匹配。"""
    q = (query or "").strip()
    corpus = _corpus(w) if q else []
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
