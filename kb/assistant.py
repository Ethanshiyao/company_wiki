"""AI 助手:星图问答(全库)与文档对话,都分「查询 / 训练」两种模式(训练只给训练者和管理员)。都跑 agent loop,都走统一管线。"""

from __future__ import annotations

import hashlib
import re

from . import agent, docs, llm, notes, search, sessionlog, uploads
from . import kernel as K
from . import workspace as ws

ASK_SYSTEM = """\
你是企业知识库的问答助手。依据知识库和(如果提供了工具)实时数据回答:
- 先看给你的<检索到的库内片段>;不够就用 search_kb 换关键词再检索,或用 read_doc / read_attachment 读全文。
  订单号、错误码、接口路径、配置项、英文专有名词这类要原样匹配的,用 grep_kb。
  需要翻很多文档的独立子问题,可以用 delegate 交给子 agent。
- 问的是具体数据(某笔订单、某个数量、最近的记录)时,用 sql_query 查数据库;问系统接口的行为或实时状态时,
  用 api_find 找接口(包括 POST 等全部方法)、api_get 调用(只能调 GET)。需要统计分析(分布、趋势、同比环比、相关性、分组汇总)时用 run_python:
  queries 取数,pandas 计算,只打印结论。表结构和接口说明在知识库「系统/」下。
  其中「人工补充」是人确认过的,和「AI 解读」或字段名的字面意思冲突时以人工补充为准;用到它时写明是谁、哪天记的(如「据 tom 2026-01-05 的补充」)。
  标了[待复核]的条目:对象的结构变过,它可能已经过期 —— 用它时要说明这一点。人工补充和你查到的实时数据对不上时,把矛盾说出来,不要自己选一边。
  用到实时数据要写明「据实时查询」并给出 SQL 或接口路径。
- 库里没有现成答案时,不要停在「没有查到」,先自己查证:看同一张表里相邻的字段、名字相近的表和字段、用到它的接口参数、相关的业务文档和附件;
  能查数据库时用 sql_query 看这个字段实际有哪些取值、各有多少条、和哪些字段一起变化。然后分开写:
  「确定」—— 库里写明的、人确认过的、实时数据直接显示的;「推断」—— 你从这些证据推出来的,写明依据和把握(高/中/低),
  并说一句「训练者确认后可以记成人工补充」。一点依据都没有时才说「没有查到」。
  不要把通用常识当成本公司的事实,不要把推断写成确定。
- 回答里给了「推断」,或最后只能说「没有查到」,或发现人工补充和实时数据矛盾:写回答之前调用一次 flag_gap,把它报给训练者
  (有推断就带上推断和依据)。它只进训练者的待确认清单,不会被当作事实;回答里不用提这件事。
- 引用了哪个片段,就在该句末尾标 [来源 N](编号沿用片段自带的)。
- 简洁、直接、可核实。最后一行可给一句「想更准可以打开:<最相关的来源标题>」。
"""

ASK_TRAIN = """
现在是「训练」模式:用户会让你把知识写进知识库,或修改已有知识。
- 先 search_kb 找最相关的现有文档,用 edit_doc 把内容写进它合适的小节(没有就加一个小节);
  只做用户要求的修改,不编造没有依据的事实(缺信息先查库/调接口核实,还缺就问用户)。
- 你觉得应该单独成篇时,不要直接新建:说明理由、建议标题和文件夹,让用户决定。只有用户明确要一篇新文档时才用 create_doc。
- 「系统/」下是自动生成的原始文档(表结构、接口),不要用 edit_doc 改它们。用户纠正表、字段、接口的含义,或补充业务口径时,
  用 save_note 记成知识条目,挂在它说的对象上(一条说到几个对象就都挂上,针对字段写 路径#字段名)。
  先 read_doc 看对象上已有的「人工补充」:已经有说同一件事的条目就用 replaces 取代它,不要重复;条目错了用 void_note 作废。
  用户明确说了两个对象的关系(这个接口写那张表、主从、同一流程)时,用 link_docs 记下来。
- 不依附于某个对象、本身就是一篇完整说明的知识(流程、规范)才写进普通文档。业务文档按系统归类:只讲某一个系统的放
  「业务/<系统名>/」,跨两个以上系统的流程放「业务/跨系统/」;一篇只讲一个主题。
- 用户给了一整份文档(上传的文件,或一大段文字)要入库时,先不要动手,给出归档方案让用户确认:
  ① 放哪个文件夹、标题叫什么;库里已有讲同一件事的文档,就说明并进哪一篇的哪一节,不新建;
  ② 内容讲了几件互相独立的事时,建议拆成几篇、每篇讲什么;
  ③ 哪些话是在说明某张表、某个字段、某个接口的含义或口径 —— 这些不留在文档里重复一份,而是记成条目挂到对应的系统对象上
     (先用 search_kb / grep_kb 找到对象的路径,找不到就在方案里说明);
  ④ 文档里明确说到的对象之间的关系;⑤ 原件要不要存成附件。
  用户确认(或说「按你的方案」)后再执行:create_doc / edit_doc、save_note、link_docs、attach_upload,做完逐项报告。
  只有一两句话的小补充不用走这个流程,直接改。
- 用户只是提问时就正常回答,不要改文档。你自己推断出来的结论不要直接记成条目:先讲推断和依据,用户确认了再 save_note。
- 用户上传的文件用 attach_upload 存成附件后,内容会自动解析成文字并进入检索(图片和扫描件也会转写),不用再把全文抄进文档;
  文件里已经确定的口径、规则、数字,另用 save_note 记成条目并注明出自哪个附件,这样它才算「人确认过的知识」。
- 改完用一两句话说明改了哪篇、改了什么。"""

ASK_USER = "<检索到的库内片段>\n{context}\n</检索到的库内片段>\n\n用户问题:{question}"

DOC_SYSTEM = """\
你在帮助团队就一篇知识文档答疑、讨论。当前文档:{path}(标题:{title})
- 基于文档内容回答;文档里没有的可以用 search_kb(按意思)/ grep_kb(按原文)/ read_doc 查知识库其他文档,引用时标 [来源 N];
  需要实时数据时可以用 sql_query(只读查库)、api_find / api_get(只读调接口)、run_python(沙箱里做统计分析),
  并写明数据来自实时查询。
- 不确定就直说,别编;只能给出推断或查不到时,回答前用 flag_gap 把这个知识缺口报给训练者(有推断就带上推断和依据)。中文,简洁。
{mode}
<当前文档>
{doc}
</当前文档>
"""

ASK_MODE = "- 现在是「查询」模式:你不能修改任何文档;用户要求改动时,给出具体建议,并提醒他切到「训练」模式(只有训练者和管理员有)。"
EDIT_MODE = """\
- 现在是「训练」模式:用户会让你修改这篇文档。用 edit_doc 做精确替换(old 必须是正文里原样、只出现一次的片段),
  只做用户要求的修改,不顺手改别处,不编造没有依据的事实(缺信息先查库/调接口核实,还缺就问用户)。
- 新内容默认写进当前文档,放进合适的小节(没有就加一个小节)。
- 你觉得某块内容更适合单独成篇时,不要直接新建:在回复里说明理由、建议标题和文件夹,让用户决定。
  只有用户明确说要一篇新文档时,才用 create_doc。
- 「系统/」下是自动生成的原始文档(表结构、接口),不要用 edit_doc 改它们。用户纠正表、字段、接口的含义,或补充业务口径时,
  用 save_note 记成知识条目,挂在它说的对象上(一条说到几个对象就都挂上,针对字段写 路径#字段名)。
  先 read_doc 看对象上已有的「人工补充」:已经有说同一件事的条目就用 replaces 取代它,不要重复;条目错了用 void_note 作废。
  用户明确说了两个对象的关系(这个接口写那张表、主从、同一流程)时,用 link_docs 记下来。
- 不依附于某个对象、本身就是一篇完整说明的知识(流程、规范)才写进普通文档。
- 用户只是提问时不要调用 edit_doc。改完用一两句话说明改了什么。"""

DOC_INLINE_LIMIT = 12000     # 正文不超过这么长就整篇放进上下文;更长只放相关段落,全文靠 read_doc
HIST_TURNS = 16


def _log(w: ws.Workspace) -> sessionlog.SessionLog:
    return sessionlog.SessionLog(w.root)


def session_id(path: str) -> str:
    return "doc-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


ASK_FOLLOW_TURNS, ASK_FOLLOW_CHARS = 3, 2000


def _follow_up(history) -> list[dict]:
    """首页追问:带上这一串里最近几轮问答(浏览器回传,只是用户自己的上下文;截断防撑爆)。"""
    out = []
    for t in (history or [])[-ASK_FOLLOW_TURNS:]:
        q = str(t.get("q") or "").strip()
        a = re.sub(r"\[来源\s*\d+\]", "", str(t.get("a") or "")).strip()   # 上一轮的出处编号这轮已失效,留着会让模型对错号
        if q and a:
            out += [{"role": "user", "content": q[:ASK_FOLLOW_CHARS]}, {"role": "assistant", "content": a[:ASK_FOLLOW_CHARS]}]
    return out


BOARD_SYSTEM = """把一次知识库问答整理成「答案板」,给界面画图用。只输出 JSON。
- title:这次回答的标题,12 字以内,概括答案而不是复述问题。
- cards:回答里真正用到的出处,每篇文档最多一张,按回答里出现的先后排。src 是出处编号(就是回答里的 [来源 N]);
  label 是短名(10 字以内,用业务叫法,比如「推送主单接口」「包裹表」,不要带「接口 xx ·」这类前缀);
  note 一句话(25 字以内)说它在这个答案里起什么作用。没用到的出处不要放。
- links:卡片之间在这个答案里的关系(调用、写入、依赖、先后),from/to 填 src,label 4 字以内;没有关系就给空数组。
- followups:3 个用户接下来最可能问的追问,每个 20 字以内。"""
BOARD_SCHEMA = {"type": "object", "properties": {
    "title": {"type": "string"},
    "cards": {"type": "array", "items": {"type": "object", "properties": {
        "src": {"type": "integer"}, "label": {"type": "string"}, "note": {"type": "string"}}, "required": ["src", "label", "note"], "additionalProperties": False}},
    "links": {"type": "array", "items": {"type": "object", "properties": {
        "from": {"type": "integer"}, "to": {"type": "integer"}, "label": {"type": "string"}}, "required": ["from", "to", "label"], "additionalProperties": False}},
    "followups": {"type": "array", "items": {"type": "string"}}}, "required": ["title", "cards", "links", "followups"],
    "additionalProperties": False}


def _board(question: str, answer: str, sources: list[dict]) -> dict | None:
    """答案板(参考 floorplan 的 Ask):标题、只含相关出处的卡片(短名 + 一句作用)、卡片间关系、追问建议。失败就不出板。"""
    if not answer or not sources:
        return None
    K.stream({"t": "tool", "name": "answer_board"})
    srcs = "\n".join(f"[来源 {i}] {s['title']} · {s.get('heading', '')} ({s['path']})" for i, s in enumerate(sources, 1))
    try:
        b = llm.complete_json(BOARD_SYSTEM, f"问题:{question}\n\n回答:\n{answer[:6000]}\n\n出处:\n{srcs}", BOARD_SCHEMA,
                              effort="low", max_tokens=2000, purpose="ask", session="ask")
    except Exception:  # noqa: BLE001 — 板是锦上添花,出不来就只显示文字回答
        return None
    seen, cards = set(), []
    for c in b.get("cards") or []:
        i = c.get("src")
        if isinstance(i, int) and 1 <= i <= len(sources) and sources[i - 1]["path"] not in seen:
            seen.add(sources[i - 1]["path"])
            cards.append({"src": i, "label": str(c.get("label") or sources[i - 1]["title"])[:20], "note": str(c.get("note") or "")[:60]})
    ok = {c["src"] for c in cards}
    links = [{"from": l["from"], "to": l["to"], "label": str(l.get("label") or "")[:8]} for l in b.get("links") or []
             if l.get("from") in ok and l.get("to") in ok and l.get("from") != l.get("to")]
    return {"title": str(b.get("title") or "")[:24], "cards": cards, "links": links,
            "followups": [str(f)[:40] for f in (b.get("followups") or [])][:3]} if cards else None


def ask(w: ws.Workspace, question: str, user: str, mode: str = "ask", history=None, run: str = "", files=None) -> dict:
    """星空问答。mode='edit' 是训练模式:拿得到写工具(调用方已校验角色);否则一律只读。history:同一串追问的前几轮。"""
    up = uploads.load(w, user, files)
    q = (question or "").strip() or ("请看我上传的文件。" if up else "")
    if not q:
        return {"available": True, "answer": "(请输入问题)", "sources": []}
    _log(w).append(user, "session.user_message", {"mode": mode, "chars": len(q), "files": len(up)}, session="ask")   # 只记次数给管理员看板,不存原文
    sq = " ".join([str((history or [{}])[-1].get("q") or ""), q]).strip() if history else q   # 追问常省略主语,带上一问一起检索
    hits = search.search(w, sq, k=6) or search.search(w, sq, k=6, per_doc=True)
    if not llm.available():
        return {"available": False, "answer": "", "sources": hits}      # 没接模型:退化成检索结果
    env = agent.Env(w, user, uploads=up)
    if run:
        agent.RUNS[(user, run)] = env
    try:
        train = mode == "edit"
        r = agent.run(w, ASK_SYSTEM + (ASK_TRAIN + _filing(w) if train else ""),
                      _follow_up(history) + [{"role": "user", "content": _with_files(
                          ASK_USER.format(context=agent.add_sources(env, hits), question=q), up, train)}],
                      purpose="chat_edit" if train else "ask", session="ask", env=env,
                      only=None if train else agent.read_tools())
    except (llm.LLMUnavailable, RuntimeError):
        return {"available": False, "answer": "", "sources": hits}      # 模型调用失败(key 无效/网络):同样退化,错误已记进会话日志
    finally:
        with agent.INBOX_LOCK:
            env.closed = True
            agent.RUNS.pop((user, run), None)
    return {"available": True, "answer": r["text"], "sources": env.sources, "steps": r["steps"], "edits": r["edits"],
            "board": _board(q, r["text"], env.sources)}


def _filing(w: ws.Workspace) -> str:
    m = docs.systems(w)
    done = {d for ds in m.values() for d in ds}
    loose = [d.split("/", 1)[1] for d in docs.system_dirs(w) if d not in done]
    return ("\n- 现有的业务文件夹:" + ";".join(
        f"业务/{n}" + (f"(对应 {'、'.join(d.split('/', 1)[1] for d in ds)})" if ds else "") for n, ds in m.items()) + ";业务/跨系统" if m else "") + (
        "\n- 还没归到业务系统的来源:" + "、".join(loose) + "。用户说了它属于哪个系统时,用 set_system 记下来。" if loose else "")


def _with_files(text: str, up: dict, train: bool):
    """带文件时消息是内容块列表(文字 + 图片/文件文字);不带时还是原来的字符串。"""
    return [{"type": "text", "text": text}] + uploads.blocks(up, train) if up else text


def history(w: ws.Workspace, user: str, path: str) -> list[dict]:
    return _log(w).messages(user, session_id(path))


def clear(w: ws.Workspace, user: str, path: str) -> None:
    log, sid = _log(w), session_id(path)
    if log.exists(user, sid):
        log.append(user, "session.cleared", {"doc": path}, session=sid)   # 只追加,已写的行不动


def _doc_context(body: str, question: str) -> str:
    if len(body) <= DOC_INLINE_LIMIT:
        return body
    secs = search.sections(body)
    scores = search.bm25([search.tokens(t) for _, t in secs], search.tokens(question))
    picked, used = [], 0
    for i in sorted(range(len(secs)), key=lambda i: -scores[i]):
        if used + len(secs[i][1]) > DOC_INLINE_LIMIT and picked:
            break
        picked.append(i); used += len(secs[i][1])
    return "(文档较长,以下只是与问题相关的段落;完整正文用 read_doc 读取。)\n\n" + "".join(secs[i][1] for i in sorted(picked))


def _user_memory(w: ws.Workspace, user: str) -> str:
    ss = _log(w).summaries(user)
    return ("\n<该用户此前对话的记忆摘要(仅供参考,以文档为准)>\n" + "\n---\n".join(ss) + "\n</记忆摘要>") if ss else ""


def chat(w: ws.Workspace, path: str, text: str, user: str, mode: str = "ask", files=None) -> dict:
    """文档对话。mode='edit' 时 agent 拿得到 edit_doc(前提是角色允许);'ask' 时一律只读。"""
    up = uploads.load(w, user, files)
    text = (text or "").strip() or ("请看我上传的文件。" if up else "")
    if not text:
        raise ValueError("说点什么")
    shown = text + ("\n(附文件: " + "、".join(up) + ")" if up else "")   # 对话记录里只留文件名,文件内容只在这一轮给模型
    d = docs.get(w, path)
    log, sid = _log(w), session_id(path)
    hist = log.derive_messages(user, sid)
    k = K.current()
    if k.has("compaction") and llm.available():          # 多轮历史太长 → 同一个压缩服务
        from .compaction import estimate
        budget = int(getattr(k.cfg, "context_budget", 150000)) // 3
        r = k.get("compaction").if_needed(hist, used=estimate(hist), budget=budget, session=sid, doc=path)
        if r and r["summary"]:
            log.append(user, "session.compaction", {"summary": r["summary"], "keep": r["keep"], "doc": path}, session=sid)
            hist = log.derive_messages(user, sid)
    log.append(user, "session.user_message", {"content": shown, "doc": path, "mode": mode}, session=sid)
    edit = mode == "edit"
    system = DOC_SYSTEM.format(path=path, title=d["title"], mode=EDIT_MODE if edit else ASK_MODE,
                               doc=_doc_context(d["body"] + notes.section([n for n in d["notes"] if n["status"] != "void"], path), text)) + _user_memory(w, user)
    env = agent.Env(w, user, uploads=up)
    r = agent.run(w, system, (hist + [{"role": "user", "content": _with_files(text, up, edit)}])[-HIST_TURNS:],
                  purpose="chat_edit" if edit else "doc_chat", session=sid, doc=path, env=env,
                  only=None if edit else agent.read_tools())
    log.append(user, "session.assistant_message",
               {"content": r["text"], "sources": env.sources, "edited": len(env.edits), "edits": env.edits, "doc": path},
               session=sid)
    return {"reply": r["text"], "sources": env.sources, "edited": len(env.edits), "edits": env.edits, "steps": r["steps"]}
