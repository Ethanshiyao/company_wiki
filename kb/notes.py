"""知识层 + 关联层。

知识条目(kb_notes):训练者的修正/补充,一条一件事,挂在一个或多个对象上(文档路径,可带 #字段)。
  不写进原始文档 —— 原始文档随时会被刷新重写;读的时候再把条目拼到对象后面(section)。
  状态:active 有效 / review 待复核(对象结构变了,可能过期)/ void 已作废(被取代或撤回,保留历史)
       / suggest AI 建议(AI 回答时的推断,等训练者确认;确认前不算知识:不拼进人工补充、不进检索、不参与解读)。
知识缺口(kb_gaps):被问到却没有确定答案的对象和主题,只记次数。
关联(kb_links):origin = human(训练者说的,或一条条目同时挂了几个对象)/ struct(结构推断)/ ai。
"""

from __future__ import annotations

import datetime as dt

from . import workspace as ws

HEADING = "## 人工补充"
STATUS_CN = {"active": "有效", "review": "待复核", "void": "已作废", "suggest": "AI 建议"}
LIVE = "status IN ('active', 'review')"       # 算数的知识


def _target(t: str) -> tuple[str, str]:
    path, _, field = (t or "").strip().partition("#")
    return path.strip().strip("/"), field.strip()


def _load(w: ws.Workspace, where: str = "", args: tuple = ()) -> list[dict]:
    rows = w.db.q("SELECT id, body, author, created_at, status, reason FROM kb_notes " + where + " ORDER BY id DESC", args)
    if not rows:
        return []
    ids = [r[0] for r in rows]
    tg: dict[int, list[str]] = {}
    for nid, path, field in w.db.q("SELECT note_id, path, field FROM kb_note_targets WHERE note_id IN ("
                                   + ",".join("?" * len(ids)) + ") ORDER BY path", ids):
        tg.setdefault(nid, []).append(path + (f"#{field}" if field else ""))
    return [{"id": i, "body": b, "author": a, "date": str(c)[:16], "status": st, "reason": rs, "targets": tg.get(i, [])}
            for i, b, a, c, st, rs in rows]


def for_docs(w: ws.Workspace, paths, live_only: bool = True) -> dict[str, list[dict]]:
    """{文档路径: [挂在它上面的条目]}。live_only:不含已作废的。"""
    paths = sorted(set(paths))
    out: dict[str, list[dict]] = {}
    for i in range(0, len(paths), 500):
        chunk = paths[i:i + 500]
        ids = {r[0] for r in w.db.q("SELECT DISTINCT note_id FROM kb_note_targets WHERE path IN ("
                                    + ",".join("?" * len(chunk)) + ")", chunk)}
        if not ids:
            continue
        cond = "WHERE id IN (" + ",".join("?" * len(ids)) + ")" + (" AND " + LIVE if live_only else "")
        for n in _load(w, cond, tuple(ids)):
            for t in n["targets"]:
                p = t.split("#")[0]
                if p in chunk and n not in out.setdefault(p, []):
                    out[p].append(n)
    return out


def listing(w: ws.Workspace, status: str = "") -> list[dict]:
    return _load(w, "WHERE status = ?", (status,)) if status else _load(w)


def all_live(w: ws.Workspace) -> list[dict]:
    return _load(w, "WHERE " + LIVE)


def section(notes: list[dict], path: str = "") -> str:
    """拼到对象正文后面给检索和模型看的一节。带编号,训练时可以按编号取代/作废。"""
    ls = lines(notes, path)
    return f"\n\n{HEADING}\n\n人确认过的知识,和 AI 解读或字段名的字面意思冲突时以这里为准。\n\n" + "\n".join(ls) + "\n" if ls else ""


def lines(notes: list[dict], path: str = "") -> list[str]:
    lines = []
    for n in sorted(notes, key=lambda x: x["id"]):
        fields = [t.split("#")[1] for t in n["targets"] if t.split("#")[0] == path and "#" in t]
        flag = f"[待复核:{n['reason'] or '对象结构变过,可能过期'}] " if n["status"] == "review" else ""
        lines.append(f"- (条目 #{n['id']} · {n['author']} · {n['date'][:10]}" + (f" · 字段 {', '.join(fields)}" if fields else "")
                     + f") {flag}{n['body'].strip()}")
    return lines


def save(w: ws.Workspace, targets: list[str], body: str, user: str, replaces: int | None = None) -> int:
    """记一条。targets 必须是现有文档(可带 #字段);replaces = 被它取代的旧条目编号(旧的标为已作废,保留)。"""
    body = (body or "").strip()
    tg = sorted({_target(t) for t in targets or [] if _target(t)[0]})
    if not body or not tg:
        raise ValueError("条目要有内容,并至少挂在一篇文档上")
    if len(body) > 4000:
        raise ValueError("一条只记一件事,太长了(上限 4000 字);整篇的知识请写成文档")
    have = {r[0] for r in w.db.q("SELECT path FROM kb_docs WHERE live = 1 AND path IN (" + ",".join("?" * len(tg)) + ")",
                                 [p for p, _ in tg])}
    missing = [p for p, _ in tg if p not in have]
    if missing:
        raise ValueError("找不到文档: " + ", ".join(missing))
    with w.db.tx():
        w.db.q("INSERT INTO kb_notes (body, author, created_at, status, reason) VALUES (?, ?, ?, 'active', '')",
               (body, user, dt.datetime.now().replace(microsecond=0)))
        nid = w.db.one("SELECT MAX(id) FROM kb_notes")[0]
        for p, f in tg:
            w.db.q("INSERT INTO kb_note_targets (note_id, path, field) VALUES (?, ?, ?)", (nid, p, f))
        _settle(w, nid, tg, body)
        if replaces:
            set_status(w, int(replaces), "void", f"被条目 #{nid} 取代", user)
        w.db.bump()
    return nid


def set_status(w: ws.Workspace, nid: int, status: str, reason: str = "", user: str = "") -> None:
    if status not in ("active", "review", "void"):
        raise ValueError("状态只能是 active / review / void")
    if not w.db.one("SELECT 1 FROM kb_notes WHERE id = ?", (nid,)):
        raise ValueError(f"没有条目 #{nid}")
    with w.db.tx():
        w.db.q("UPDATE kb_notes SET status = ?, reason = ? WHERE id = ?", (status, (reason or "")[:500], nid))
        if status == "void":
            w.db.q("DELETE FROM kb_links WHERE note_id = ?", (nid,))
        w.db.bump()


def _settle(w: ws.Workspace, nid: int, tg: list[tuple[str, str]], body: str) -> None:
    """一条条目生效时:它同时说到的对象彼此有关;这些对象上的知识缺口算补上了。"""
    docs_ = sorted({p for p, _ in tg})
    for i, a in enumerate(docs_):
        for b in docs_[i + 1:]:
            _link(w, a, b, "同一条知识", "human", body[:200], nid)
    keys = [p + (f"#{f}" if f else "") for p, f in tg]
    w.db.q("DELETE FROM kb_gaps WHERE target IN (" + ",".join("?" * len(keys)) + ")", keys)


# --- AI 建议与知识缺口:AI 只提,人来定 ---

def flag(w: ws.Workspace, targets: list[str], topic: str, inference: str = "", basis: str = "") -> str:
    """AI 回答时只能给出推断、或没查到时调。记一次知识缺口(对象 + 主题 + 次数,不存提问原文);
    带推断的另存一条「AI 建议」等训练者确认。对象认错了(没有这篇文档)就当没有对象,不打断回答。"""
    topic = " ".join((topic or "").split())[:40]
    if not topic:
        raise ValueError("topic 必填:几个字说明缺的是什么知识")
    tg = sorted({_target(t) for t in targets or [] if _target(t)[0]})
    have = {r[0] for r in w.db.q("SELECT path FROM kb_docs WHERE live = 1 AND path IN (" + ",".join("?" * len(tg)) + ")",
                                 [p for p, _ in tg])} if tg else set()
    tg = [t for t in tg if t[0] in have]
    now, inference = dt.datetime.now().replace(microsecond=0), (inference or "").strip()[:1000]
    with w.db.tx():
        for key in [p + (f"#{f}" if f else "") for p, f in tg] or [""]:
            r = w.db.one("SELECT id FROM kb_gaps WHERE target = ?" + ("" if key else " AND topic = ?"), (key,) if key else (key, topic))
            if r:
                w.db.q("UPDATE kb_gaps SET hits = hits + 1, last_at = ? WHERE id = ?", (now, r[0]))
            else:
                w.db.q("INSERT INTO kb_gaps (target, topic, hits, last_at) VALUES (?, ?, 1, ?)", (key, topic, now))
        out = "已记入知识缺口清单"
        if inference and tg:
            nid, new = suggest(w, tg, inference, basis)
            out += (f";推断已作为 AI 建议 #{nid} 交给训练者确认(确认前不算知识)" if new
                    else f";这个对象已有待确认的 AI 建议 #{nid},没有重复记")
        w.db.bump()
    return out


def suggest(w: ws.Workspace, tg: list[tuple[str, str]], body: str, basis: str = "") -> tuple[int, bool]:
    """存一条待确认的 AI 建议,返回 (编号, 是不是新建的)。同一组对象上已有一条在等确认就不重复记。"""
    tg = sorted(set(tg))
    for nid, in w.db.q("SELECT n.id FROM kb_notes n JOIN kb_note_targets t ON t.note_id = n.id "
                       "WHERE n.status = 'suggest' AND t.path = ? AND t.field = ?", tg[0]):
        if sorted(w.db.q("SELECT path, field FROM kb_note_targets WHERE note_id = ?", (nid,))) == [tuple(t) for t in tg]:
            return nid, False
    with w.db.tx():
        w.db.q("INSERT INTO kb_notes (body, author, created_at, status, reason) VALUES (?, 'AI', ?, 'suggest', ?)",
               (body.strip()[:1000], dt.datetime.now().replace(microsecond=0), (basis or "").strip()[:500]))
        nid = w.db.one("SELECT MAX(id) FROM kb_notes")[0]
        for p, f in tg:
            w.db.q("INSERT INTO kb_note_targets (note_id, path, field) VALUES (?, ?, ?)", (nid, p, f))
        w.db.bump()
    return nid, True


def confirm(w: ws.Workspace, nid: int, user: str, body: str = "") -> None:
    """训练者确认一条 AI 建议(可以先改文字):变成有效条目,署确认人的名字。"""
    r = w.db.one("SELECT body, reason FROM kb_notes WHERE id = ? AND status = 'suggest'", (nid,))
    if not r:
        raise ValueError(f"没有待确认的 AI 建议 #{nid}")
    body = (body or "").strip() or r[0]
    tg = [(p, f) for p, f in w.db.q("SELECT path, field FROM kb_note_targets WHERE note_id = ?", (nid,))]
    with w.db.tx():
        w.db.q("UPDATE kb_notes SET body = ?, author = ?, created_at = ?, status = 'active', reason = ? WHERE id = ?",
               (body[:4000], user, dt.datetime.now().replace(microsecond=0), ("原为 AI 推断。依据:" + r[1])[:500], nid))
        _settle(w, nid, tg, body)
        w.db.bump()


def gaps(w: ws.Workspace) -> list[dict]:
    return [{"id": i, "target": t, "topic": p, "hits": h, "date": str(a)[:16]}
            for i, t, p, h, a in w.db.q("SELECT id, target, topic, hits, last_at FROM kb_gaps ORDER BY hits DESC, last_at DESC LIMIT 200")]


def gap_drop(w: ws.Workspace, gid: int) -> None:
    w.db.q("DELETE FROM kb_gaps WHERE id = ?", (gid,))
    w.db.bump()


def pending(w: ws.Workspace) -> dict:
    """等训练者处理的数量(给「知识条目」按钮上的角标)。"""
    by = dict(w.db.q("SELECT status, COUNT(*) FROM kb_notes WHERE status IN ('suggest', 'review') GROUP BY status"))
    return {"suggest": by.get("suggest", 0), "review": by.get("review", 0), "gaps": w.db.one("SELECT COUNT(*) FROM kb_gaps")[0]}


def retarget(w: ws.Workspace, old: str, new: str) -> None:
    """文档改了路径(接口文件夹改名):条目和关联跟着走。"""
    w.db.q("UPDATE kb_note_targets SET path = ? WHERE path = ?", (new, old))
    w.db.q("UPDATE kb_links SET src = ? WHERE src = ? AND origin = 'human'", (new, old))
    w.db.q("UPDATE kb_links SET dst = ? WHERE dst = ? AND origin = 'human'", (new, old))


# --- 关联 ---

def _link(w: ws.Workspace, a: str, b: str, kind: str, origin: str, why: str = "", note_id: int | None = None) -> None:
    a, b = sorted([a, b])                             # 无向:固定小的在前,避免 A-B / B-A 各存一条
    if a == b:
        return
    w.db.q("DELETE FROM kb_links WHERE src = ? AND dst = ? AND kind = ? AND origin = ?", (a, b, kind, origin))
    w.db.q("INSERT INTO kb_links (src, dst, kind, origin, why, note_id) VALUES (?, ?, ?, ?, ?, ?)",
           (a, b, kind[:32], origin, (why or "")[:500], note_id))


def link(w: ws.Workspace, a: str, b: str, kind: str, why: str, user: str) -> None:
    """训练者明确说的关系(优先级最高)。"""
    a, b = _target(a)[0], _target(b)[0]
    have = {r[0] for r in w.db.q("SELECT path FROM kb_docs WHERE live = 1 AND path IN (?, ?)", (a, b))}
    if a == b or {a, b} - have:
        raise ValueError("两端必须是两篇不同的现有文档: " + ", ".join(sorted({a, b} - have) or [a]))
    with w.db.tx():
        _link(w, a, b, (kind or "相关").strip(), "human", f"{user}: {why}".strip())
        w.db.bump()


def unlink(w: ws.Workspace, a: str, b: str) -> None:
    a, b = sorted([_target(a)[0], _target(b)[0]])
    with w.db.tx():
        w.db.q("DELETE FROM kb_links WHERE src = ? AND dst = ? AND origin = 'human' AND note_id IS NULL", (a, b))
        w.db.bump()


def replace_struct(w: ws.Workspace, pairs: list[tuple[str, str, str, str]]) -> None:
    """结构推断出的关联整批重建(刷新时调)。pairs = [(a, b, kind, why)]。"""
    with w.db.tx():
        w.db.q("DELETE FROM kb_links WHERE origin = 'struct'")
        seen = set()
        for a, b, kind, why in pairs:
            a, b = sorted([a, b])
            if a != b and (a, b, kind) not in seen:
                seen.add((a, b, kind))
                w.db.q("INSERT INTO kb_links (src, dst, kind, origin, why, note_id) VALUES (?, ?, ?, 'struct', ?, NULL)",
                       (a, b, kind[:32], why[:500]))


ORIGIN_RANK = {"human": 0, "struct": 1, "ai": 2}


def neighbors(w: ws.Workspace, path: str, limit: int = 30) -> list[dict]:
    """和这篇文档一步相连的对象,人说的排前面。"""
    rows = w.db.q("SELECT src, dst, kind, origin, why FROM kb_links WHERE src = ? OR dst = ?", (path, path))
    out = [{"path": d if s == path else s, "kind": k, "origin": o, "why": y} for s, d, k, o, y in rows]
    out.sort(key=lambda x: (ORIGIN_RANK.get(x["origin"], 9), x["path"]))
    return out[:limit]


def edges(w: ws.Workspace) -> dict[tuple[str, str], bool]:
    """{(a, b): 是否只是结构推断}。有人确认过的关系算「实」的。"""
    out: dict[tuple[str, str], bool] = {}
    for s, d, o in w.db.q("SELECT src, dst, origin FROM kb_links"):
        out[(s, d)] = out.get((s, d), True) and o == "struct"
    return out
