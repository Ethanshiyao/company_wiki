"""LLM-backed commands: draft, compile, critic, deposit.

Each degrades gracefully when the LLM is unavailable (no API key / SDK): it prints
the prompt it *would* have sent and writes a stub, so the deterministic half of
the platform stays usable. See DESIGN.md §13.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

from . import blobstore, lint, llm, memory, oq, prompts, sessionlog, templates, vcs
from . import workspace as ws
from .frontmatter import Document, load, parse

OQ_LIST_RE = re.compile(r"^\s*[-*]\s*(Q\d+)\s*[:：]\s*(.+?)\s*$", re.MULTILINE)
LOCAL_ANCHOR_RE = re.compile(r"OQ:(Q\d+)")


def _today() -> str:
    # workspaces are git repos; the commit date is the real timeline. For the
    # frontmatter stamp we use the OS date, recorded once at creation.
    return _dt.date.today().isoformat()


# 匹配整行就是一条 TODO 的形式:纯行、列表项(- / *)、引用(>),前面可有缩进
TODO_LINE_RE = re.compile(r"(?m)^[ \t]*(?:[-*>]\s*)?TODO\(human\)\s*[:：]\s*(.+?)[ \t]*$")


def migrate_flat_questions(workspace: ws.Workspace) -> int:
    """一次性迁移(幂等):把旧的扁平 <root>/questions/Qn.md 按各自 anchor 移到
    <文档目录>/questions/(每篇文档各自独立的问题集)。返回移动条数。"""
    flat = workspace.questions_dir
    if not flat.exists():
        return 0
    moved = 0
    for qf in sorted(flat.glob("Q*.md")):
        try:
            anchors = load(qf).get("anchors") or []
        except (ValueError, OSError):
            continue
        target_doc = workspace.root / str(anchors[0]) if anchors else None
        if not target_doc or not target_doc.exists():
            continue   # 锚点文档已不在,留在扁平区不动(本就是漂移项)
        dest_dir = workspace.questions_dir_for(target_doc)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / qf.name
        if dest.exists():
            qf.unlink()       # 已迁移过,清理源
        else:
            qf.rename(dest)
            moved += 1
    try:
        if not any(flat.iterdir()):
            flat.rmdir()      # 扁平目录空了就删掉
    except OSError:
        pass
    return moved


def _max_existing_qnum(workspace: ws.Workspace, doc_path: Path) -> int:
    nums = [int(qf.stem[1:]) for qf in workspace.question_files_for(doc_path) if qf.stem[1:].isdigit()]
    return max(nums, default=0)


def _write_question(workspace: ws.Workspace, doc_path: Path, qid: str, question: str, *,
                    qtype: str, source_person: str = "", quoted_span: str = "") -> None:
    workspace.questions_dir_for(doc_path).mkdir(parents=True, exist_ok=True)
    workspace.question_path_for(doc_path, qid).write_text(oq.QUESTION_TEMPLATE.format(
        qid=qid, qtype=qtype, raised_by="agent", raised_by_user="", blocks="true", source_person=source_person,
        anchor=workspace.rel(doc_path), quoted_span=quoted_span, question=question), encoding="utf-8")


def _materialize_questions(
    workspace: ws.Workspace, doc_path: Path, body: str, *, source_person: str, qtype: str
) -> str:
    """把模型用的局部 Q 号重映射为本文档问题集里的连续号,建问题文件,改写正文锚点。返回改写后的正文。"""
    question_text = {qid: text for qid, text in OQ_LIST_RE.findall(body)}
    local_ids: list[str] = []
    for qid in LOCAL_ANCHOR_RE.findall(body):
        if qid not in local_ids:
            local_ids.append(qid)
    base = _max_existing_qnum(workspace, doc_path)
    remap = {local: f"Q{base + i}" for i, local in enumerate(local_ids, 1)}

    body = LOCAL_ANCHOR_RE.sub(lambda m: f"OQ:{remap.get(m.group(1), m.group(1))}", body)
    for local, glob in remap.items():
        body = re.sub(rf"(^\s*[-*]\s*){re.escape(local)}(\s*[:：])", rf"\g<1>{glob}\g<2>", body, flags=re.MULTILINE)
    for local, glob in remap.items():
        _write_question(workspace, doc_path, glob, question_text.get(local, "（待补充问题描述）"),
                        qtype=qtype, source_person=source_person, quoted_span="（agent 起草时发现的缺口）")
    return body


def _materialize_todos(workspace: ws.Workspace, doc_path: Path, body: str, owner: str = "?") -> str:
    """把正文里的 `TODO(human): X` 行转成本文档的开放问题(阻塞)+ OQ 锚点 —— TODO 也以
    「留言&提问」的形式出现、可作答、答完即解阻塞(请求1:TODO 当成留言&提问)。"""
    n = _max_existing_qnum(workspace, doc_path)
    out = []
    for line in body.split("\n"):
        m = TODO_LINE_RE.match(line)
        if not m:
            out.append(line)
            continue
        n += 1
        qid = f"Q{n}"
        _write_question(workspace, doc_path, qid, m.group(1), qtype="engineering",
                        quoted_span="（编译时留下的待人填槽位）")
        out.append(f"<!-- OQ:{qid} owner={owner} -->")   # 用锚点替换 TODO 行
    return "\n".join(out)


def _strip_open_questions(body: str) -> str:
    """清掉 AI 自动生成的开放问题:OQ 锚点 + 文末"## 开放问题"整段 + 残留 TODO(human) 行。
    缺口不再自动塞进「留言&提问」(那里留给团队交互),而是由「全篇洞察」按需给完善建议。"""
    body = ws.OQ_ANCHOR_RE.sub("", body)
    body = re.sub(r"(?ms)^\s{0,3}#{1,4}\s*开放问题\s*$.*?(?=^\s{0,3}#{1,4}\s|\Z)", "", body)
    body = TODO_LINE_RE.sub("", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _write_doc(path: Path, frontmatter: dict, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Document(path=path, frontmatter=frontmatter, body=body).save()


# --- freeze -----------------------------------------------------------------

def freeze(workspace: ws.Workspace, doc_path: Path, author: str = "owner") -> dict:
    """定稿:过门禁(lint + 开放问题)→ 标记 status=Frozen 并提交。
    只是一个信任标记,不再打版本标签/出版本号;之后再改,状态自动回到 Draft。回滚靠 git 历史。"""
    rel = workspace.rel(doc_path)
    errors = [f for f in lint.lint_path(doc_path, workspace) if f.level == "error"]
    if errors:
        raise ValueError("lint 未通过,无法定稿:\n" + "\n".join(str(e) for e in errors))
    g = oq.gate(workspace, doc_path)
    if not g.passed:
        raise ValueError("定稿门禁未通过:\n" + g.report())
    doc = load(doc_path)
    doc.frontmatter["status"] = "Frozen"
    doc.save()
    rev = ""
    if vcs.is_repo(workspace.root):
        vcs.snapshot(workspace.root, [workspace.rel(doc_path.parent)], f"freeze {rel} (by {author})", author=author)
        rev = vcs.current_rev(workspace.root)
    return {"rev": rev, "doc": rel}


def unfreeze_on_edit(frontmatter: dict) -> None:
    """定稿后的文档一旦再被修改,就不再是"定稿" → 状态回到 Draft(由门禁重新自动判定)。"""
    if str(frontmatter.get("status", "")).lower() == "frozen":
        frontmatter["status"] = "Draft"


# --- chat about a document --------------------------------------------------

CHAT_CONTEXT_BUDGET = 5000  # 字符;超过则只发与问题相关的段落,省 token
CHAT_SEND_TURNS = 16        # 发给模型的对话轮上限:文档上下文已走缓存,轮次本身收紧到最近若干条即可


def _split_sections(body: str) -> tuple[str, list[tuple[str, str]]]:
    """切成 (开头无标题部分, [(标题行, 整段文本), ...]),整段含其 ## 标题。"""
    parts = re.split(r"(?m)(?=^##\s)", body)
    head = parts[0] if parts and not parts[0].lstrip().startswith("##") else ""
    secs = [(p.lstrip().splitlines()[0].strip(), p) for p in parts if p.lstrip().startswith("##")]
    return head, secs


try:  # 中文分词:装了 jieba 就用真词切分(令牌桶=1 个词,IDF 更准);没装则优雅回退二元组
    import logging as _logging
    import warnings as _warnings

    with _warnings.catch_warnings():  # 压掉 jieba 内部 import pkg_resources 的弃用告警
        _warnings.simplefilter("ignore")
        import jieba

    jieba.setLogLevel(_logging.WARNING)  # 别把"Building prefix dict…"打到 stderr
    _HAS_JIEBA = True
except ImportError:  # pragma: no cover - 取决于是否装了 jieba
    _HAS_JIEBA = False

_KEEP_TOKEN = re.compile(r"[a-z0-9一-鿿]")  # 至少含一个字母/数字/汉字才算 token,滤掉标点空白


def _tokens(text: str) -> list[str]:
    """分词。英文/数字/代码标识符整体保留(redis、qps、500),保住精确技术词。
    中文:装了 jieba 用真词切分(令牌桶→[令牌桶]),否则回退相邻二元组(令牌桶→[令牌,牌桶])。
    返回 token 序列(含重复),BM25 要靠词频。"""
    text = (text or "").lower()
    if _HAS_JIEBA:
        return [t for t in jieba.cut(text, cut_all=False) if _KEEP_TOKEN.search(t)]
    out: list[str] = []  # fallback:ascii 整体 + 中文二元组
    for run in re.findall(r"[a-z0-9_]+|[一-鿿]+", text):
        if run[0].isascii() or len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


# BM25 调参:k1 控制词频饱和速度(越大越看重重复出现),b 控制长度归一化强度。
_BM25_K1 = 1.5
_BM25_B = 0.75


def _bm25_scores(sec_tokens: list[list[str]], q_tokens: list[str]) -> list[float]:
    """对每个段落算 BM25 相关性分。语料 = 本文档的各段落,query = 用户问题分词。
    BM25 三件套:词频饱和(出现再多边际递减)+ IDF(越稀有越值钱)+ 长度归一化(长段不白占便宜)。"""
    n_docs = len(sec_tokens)
    if not n_docs:
        return []
    avgdl = sum(len(t) for t in sec_tokens) / n_docs or 1.0
    df: dict[str, int] = {}  # document frequency:含某 token 的段落数
    for toks in sec_tokens:
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    scores: list[float] = []
    for toks in sec_tokens:
        tf = Counter(toks)
        dl = len(toks)
        s = 0.0
        for t in set(q_tokens):
            f = tf.get(t, 0)
            if not f:
                continue
            # 概率式 IDF(对数内 +1),即便 token 出现在所有段落也恒为正,不会出现负权重
            idf = math.log(1 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * (f * (_BM25_K1 + 1)) / (f + _BM25_K1 * (1 - _BM25_B + _BM25_B * dl / avgdl))
        scores.append(s)
    return scores


def _chat_context(body: str, query: str, budget: int = CHAT_CONTEXT_BUDGET) -> tuple[str, list[str]]:
    """返回 (要发给模型的上下文, 命中的段落标题列表)。
    文档短就整篇发;长了就用 BM25 给各段落打分,只发最相关的片段,省 token。
    命中的段落标题供前端"定位跳转编辑"。轻量、纯本地、无 embedding/向量库(DESIGN.md §12:v1 不做向量检索)。"""
    head, secs = _split_sections(body)
    if not secs:
        return body, []
    sec_tokens = [_tokens(t) for _, t in secs]
    scores = _bm25_scores(sec_tokens, _tokens(query))
    ranked = sorted(range(len(secs)), key=lambda i: -scores[i])
    # 命中段落:BM25 分>0 的,按分降序,最多 4 个(给前端"定位跳转编辑"用)
    matched = [secs[i][0] for i in ranked if scores[i] > 0][:4]
    if len(body) <= budget:
        return body, matched
    # 长文档:按分选段塞到预算上限;只塞有命中的段落
    chosen: list[int] = []
    used = len(head)
    for i in ranked:
        if scores[i] <= 0:
            break
        if used + len(secs[i][1]) > budget and chosen:
            break
        chosen.append(i)
        used += len(secs[i][1])
    if not chosen:  # 问题跟所有段落都不沾边 -> 兜底发开头+首段,别让模型空手
        chosen = [0]
    ctx = "(注:文档较长,以下仅为与当前问题最相关的片段;完整文档用户在「内容」里能看到。)\n\n" \
        + head + "".join(secs[i][1] for i in sorted(chosen))
    return ctx, matched


# --- chat history = 会话日志的投影(per user, per doc;append-only JSONL in .kb/sessions/) ---

CHAT_COMPACT_AT = 40        # 历史超过这么多条 → 把较早的压成一段摘要(压缩本身也是一行日志事件)

COMPACT_SYSTEM = "你在为一段较长的『用户与知识库助手的对话』写记忆摘要。只保留:用户关心的问题、已得到的结论、" \
                 "用户的偏好与未解决的事项。不超过 300 字,用条目。不要编造对话里没有的内容。"


def _session_id(path: str) -> str:
    return "doc-" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def _slog(workspace: ws.Workspace) -> sessionlog.JsonlSessionLog:
    return sessionlog.JsonlSessionLog(workspace.root)


def _import_legacy_chat(workspace: ws.Workspace, user: str, path: str) -> None:
    """旧 .kb/chats/<user>/<sha1>.json(40 条覆盖写)→ 首次读取时导入为一行 session.imported;旧文件原样留着。"""
    log, sid = _slog(workspace), _session_id(path)
    if log.exists(user, sid):
        return
    old = workspace.root / ".kb" / "chats" / sessionlog.safe_name(user) / (hashlib.sha1(path.encode("utf-8")).hexdigest()[:16] + ".json")
    if old.exists():
        try:
            msgs = json.loads(old.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return
        if msgs:
            log.append(user, "session.imported", {"messages": msgs, "doc": path}, session=sid)


def load_chat(workspace: ws.Workspace, user: str, path: str) -> list[dict]:
    _import_legacy_chat(workspace, user, path)
    return _slog(workspace).messages(user, _session_id(path))


def save_chat(workspace: ws.Workspace, user: str, path: str, messages: list[dict]) -> None:
    """把一段现成的对话记入会话日志(导入/测试种子用)。"""
    _slog(workspace).append(user, "session.imported", {"messages": messages, "doc": path}, session=_session_id(path))


def clear_chat(workspace: ws.Workspace, user: str, path: str) -> None:
    log, sid = _slog(workspace), _session_id(path)
    if log.exists(user, sid):
        log.append(user, "session.cleared", {"doc": path}, session=sid)   # 清空也只追加,已写的行不动


def _chat_history(workspace: ws.Workspace, user: str, path: str, text: str) -> tuple[list[dict], str]:
    """把本轮用户输入记入日志,返回 (喂模型的历史, session id)。历史过长先压缩。"""
    _import_legacy_chat(workspace, user, path)
    log, sid = _slog(workspace), _session_id(path)
    hist = log.derive_messages(user, sid)
    if len(hist) >= CHAT_COMPACT_AT:
        old = "\n".join(f"{m['role']}: {m['content']}" for m in hist[:-sessionlog.KEEP_TAIL])
        summary = llm.complete(COMPACT_SYSTEM, old[-20000:], effort="low", max_tokens=800,
                               purpose="compaction", session=sid, doc=path)
        log.append(user, "session.compaction", {"summary": summary, "keep": sessionlog.KEEP_TAIL, "doc": path}, session=sid)
        hist = log.derive_messages(user, sid)
    log.append(user, "session.user_message", {"content": text, "doc": path}, session=sid)
    return hist + [{"role": "user", "content": text}], sid


def _user_memory(workspace: ws.Workspace, user: str) -> str:
    """用户级记忆:该用户各会话压缩摘要的只读投影,拼进 system(同样经管线脱敏)。"""
    ss = _slog(workspace).summaries(user)
    return ("\n\n<该用户此前对话的记忆摘要(仅供参考,以文档内容为准)>\n" + "\n---\n".join(ss) + "\n</记忆摘要>") if ss else ""


def chat(workspace: ws.Workspace, path: str, messages: list[dict], user: str = "local", web: bool = False) -> dict:
    p = (workspace.root / path).resolve()
    if workspace.root not in p.parents or not p.exists():
        raise FileNotFoundError(f"文档不存在: {path}")
    doc = load(p)
    # 客户端只提供"本轮输入"(取最后一条 user);历史以服务端会话日志为准,不信任客户端回传的历史
    last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user" and m.get("content")), "")
    if not last_user:
        raise ValueError("没有提问内容")
    hist, sid = _chat_history(workspace, user, path, last_user)
    context, matched = _chat_context(doc.body, last_user)
    sys = prompts.CHAT_SYSTEM.format(path=path, doc=context) + _user_memory(workspace, user)
    res = llm.chat(sys, hist[-CHAT_SEND_TURNS:], web=web, purpose="doc_chat", session=sid, doc=path)
    reply, web_sources = res["text"], res["web_sources"]
    _slog(workspace).append(user, "session.assistant_message",
                            {"content": reply, "matched": matched, "web": web_sources, "doc": path}, session=sid)
    return {"reply": reply, "matched": matched, "web": web_sources}


# --- 训练者通过对话修改知识(去人工审查:改了即生效,git 历史兜底回滚) ---

CHAT_EDIT_SYSTEM = """\
你是企业知识库的编辑助手。训练者会用自然语言让你修改下面这篇文档。
- 只做用户要求的修改;不要顺手改写别处、不要编造文档里没有依据的事实(缺信息就在 reply 里问)。
- 用 edits 给出精确替换:old 必须是文档正文里**原样存在且只出现一次**的一段文字(带足够上下文以保证唯一),new 是替换后的文字。
  新增内容 = 选一段紧邻的原文作 old,new 里保留它并接上新增部分。删除 = new 为空串。
- 用户只是提问、不需要改文档时,edits 给空数组,在 reply 里回答。
- reply 用一两句话说明你改了什么(或为什么没改)。
"""
CHAT_EDIT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["reply", "edits"],
    "properties": {
        "reply": {"type": "string"},
        "edits": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["old", "new"],
            "properties": {"old": {"type": "string"}, "new": {"type": "string"}}}},
    },
}


def chat_edit(workspace: ws.Workspace, path: str, text: str, user: str) -> dict:
    """对话式修改:LLM 给出精确替换 → 校验 → 写盘并提交(署名=当前用户)。LLM 在锁外,只锁写段。"""
    p = (workspace.root / path).resolve()
    if workspace.root not in p.parents or not p.exists():
        raise FileNotFoundError(f"文档不存在: {path}")
    if not (text or "").strip():
        raise ValueError("没有修改指令")
    doc = load(p)
    before = doc.render()
    hist, sid = _chat_history(workspace, user, path, text)
    convo = "\n".join(f"{m['role']}: {m['content']}" for m in hist[-CHAT_SEND_TURNS:-1])
    r = llm.complete_json(
        CHAT_EDIT_SYSTEM,
        f"<文档 path=\"{path}\">\n{doc.body}\n</文档>\n\n<此前对话>\n{convo or '(无)'}\n</此前对话>\n\n训练者的指令:{text}",
        CHAT_EDIT_SCHEMA, effort="medium", max_tokens=16000, purpose="chat_edit", session=sid, doc=path)
    body, applied, skipped = doc.body, 0, []
    for e in r.get("edits") or []:
        old, new = e.get("old", ""), e.get("new", "")
        if old and body.count(old) == 1:
            body = body.replace(old, new); applied += 1
        else:
            skipped.append(old[:40])
    reply, rev = r.get("reply", ""), ""
    if skipped:
        reply += f"\n\n(有 {len(skipped)} 处修改没能定位到唯一原文,已跳过:" + ";".join(f"「{s}…」" for s in skipped) + ")"
    if applied and body != doc.body:
        with vcs.GIT_LOCK:
            if load(p).render() != before:
                raise ValueError("AI 思考期间这篇文档被别人改过了,本次修改未写入;请再说一遍。")
            unfreeze_on_edit(doc.frontmatter)
            Document(path=p, frontmatter=doc.frontmatter, body=body).save()
            unit = workspace.rel(p.parent if ws.is_unit_doc(p) else p)
            _commit(workspace, [unit, *memory.refresh(workspace)], f"chat-edit {path} (by {user})", user)
            rev = vcs.current_rev(workspace.root)[:8] if vcs.is_repo(workspace.root) else ""
    _slog(workspace).append(user, "session.assistant_message",
                            {"content": reply, "edited": applied if rev or applied else 0, "rev": rev, "doc": path}, session=sid)
    return {"reply": reply, "edited": applied, "skipped": len(skipped), "rev": rev}


# --- semantic diff ----------------------------------------------------------

def semantic_diff(workspace: ws.Workspace, doc_path: Path, rev_a: str | None = None, rev_b: str | None = None) -> dict:
    rel = workspace.rel(doc_path)
    raw = ""
    if vcs.is_repo(workspace.root):
        raw = vcs.diff(workspace.root, rel, rev_a, rev_b)
    if not raw.strip():
        return {"raw": "", "semantic": "(无改动)", "available": llm.available()}
    if not llm.available():
        return {"raw": raw, "semantic": "(LLM 不可用,仅显示文本 diff)", "available": False}
    summary = llm.complete(
        prompts.SEMANTIC_DIFF_SYSTEM,
        prompts.SEMANTIC_DIFF_USER.format(path=rel, diff=raw[:12000]),
        effort="medium",
        max_tokens=2000, purpose="semantic_diff", doc=rel,
    )
    return {"raw": raw, "semantic": summary, "available": True}


# --- draft ------------------------------------------------------------------

def draft(workspace: ws.Workspace, source: Path, slug: str, author: str, folder: str = "") -> Path:
    out = workspace.experience_dir / slug / "经验.md"
    src_text = source.read_text(encoding="utf-8")
    sys = prompts.DRAFT_SYSTEM.format(qid_prefix="Q")
    user = prompts.DRAFT_USER.format(author=author, source=src_text)

    fm = {
        "owner": author,
        "author": author,
        "source_type": "亲历",
        "date": _today(),
        "confidence": "中",
        "validation": "未验证",
        "status": "Draft",
        "entities": [],
    }
    if _norm_folder(folder):
        fm["folder"] = _norm_folder(folder)   # 建在某文件夹里

    rel = workspace.rel(out)
    docdir = workspace.rel(out.parent)   # 提交整个文档目录(含 questions/ 子目录)
    if not llm.available():
        body = _stub("draft", sys, user)
    else:
        # 不自动造开放问题(缺口交给「全篇洞察」按需给);LLM 在锁外跑,不占写锁
        body = "\n" + _strip_open_questions(llm.complete(sys, user, purpose="draft")).strip() + "\n"
    with vcs.GIT_LOCK:   # 只锁"写盘 + 重建 index/entities + 提交"这几毫秒
        _write_doc(out, fm, body)
        _commit(workspace, [docdir, *memory.refresh(workspace)], f"draft {rel} (by {author})", author)
    return out


def draft_research(workspace: ws.Workspace, source: Path, slug: str, author: str, folder: str = "") -> Path:
    """把调研/现状/背景材料整理成一篇结构化「调研」纪要(比经验轻:无决策 6 段)。需要 LLM(无则落 stub)。"""
    out = workspace.research_dir / slug / "调研.md"
    src_text = source.read_text(encoding="utf-8")
    sys = prompts.RESEARCH_DRAFT_SYSTEM
    user = prompts.RESEARCH_DRAFT_USER.format(author=author, source=src_text)
    fm = {
        "owner": author, "author": author, "source_type": "调研",
        "date": _today(), "status": "Draft", "entities": [],
    }
    if _norm_folder(folder):
        fm["folder"] = _norm_folder(folder)
    rel, docdir = workspace.rel(out), workspace.rel(out.parent)
    if not llm.available():
        body = _stub("research", sys, user)
    else:
        body = "\n" + _strip_open_questions(llm.complete(sys, user, purpose="draft")).strip() + "\n"   # LLM 锁外
    with vcs.GIT_LOCK:
        _write_doc(out, fm, body)
        _commit(workspace, [docdir, *memory.refresh(workspace)], f"draft {rel} (by {author})", author)
    return out


# --- folders (类型下的归档分组) -----------------------------------------------

VALID_TYPES = ("经验", "工程转化", "调研", "契约", "canonical")


def _folder_path(f):
    return f.get("path") if isinstance(f, dict) else str(f)   # 兼容旧的纯字符串条目


def _docs_of_type(workspace: ws.Workspace, doc_type: str) -> list:
    if doc_type == "经验":
        return workspace.experience_docs()
    if doc_type == "工程转化":
        return workspace.engineering_docs()
    if doc_type == "契约":
        return workspace.contract_files()
    if doc_type == "canonical":
        d = workspace.root / "canonical"
        return sorted(d.glob("*.md")) if d.exists() else []
    return []


def _save_folders(workspace: ws.Workspace, reg: dict) -> None:
    workspace.folders_file.parent.mkdir(parents=True, exist_ok=True)
    workspace.folders_file.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _norm_folder(path: str) -> str:
    return "/".join(p.strip() for p in (path or "").split("/") if p.strip())   # 规整嵌套路径


def folder_owner(workspace: ws.Workspace, doc_type: str, path: str) -> str | None:
    for f in workspace.load_folders().get(doc_type, []):
        if _folder_path(f) == path:
            return f.get("owner") if isinstance(f, dict) else None
    return None


def create_folder(workspace: ws.Workspace, doc_type: str, path: str, author: str = "kb") -> None:
    """登记一个归档文件夹(纯元数据,允许空)。path 含 `/` 表示嵌套(父/子)。记录创建者。"""
    doc_type = (doc_type or "").strip()
    path = _norm_folder(path)
    if doc_type not in VALID_TYPES:
        raise ValueError(f"未知类型: {doc_type}")
    if not path:
        raise ValueError("文件夹名不能为空")
    reg = workspace.load_folders()
    lst = reg.setdefault(doc_type, [])
    if any(_folder_path(f) == path for f in lst):
        raise FileExistsError(f"文件夹已存在: {doc_type}/{path}")
    lst.append({"path": path, "owner": author})
    _save_folders(workspace, reg)
    _commit(workspace, [workspace.rel(workspace.folders_file)], f"new folder {doc_type}/{path} (by {author})", author)


def delete_folder(workspace: ws.Workspace, doc_type: str, path: str, user: str, is_admin: bool = False) -> None:
    """删除文件夹及其所有子文件夹;里面的文档移回根(不删文档)。仅创建者 / 管理员。"""
    path = _norm_folder(path)
    reg = workspace.load_folders()
    lst = reg.get(doc_type, [])
    target = next((f for f in lst if _folder_path(f) == path), None)
    if target is None:
        raise FileNotFoundError(f"文件夹不存在: {doc_type}/{path}")
    owner = target.get("owner") if isinstance(target, dict) else None
    if not (is_admin or not owner or owner == user):   # 无主(旧数据)文件夹任何人可清理
        raise PermissionError(f"只有创建者『{owner or '?'}』或管理员能删除该文件夹")
    in_tree = lambda p: p == path or p.startswith(path + "/")
    reg[doc_type] = [f for f in lst if not in_tree(_folder_path(f))]
    _save_folders(workspace, reg)
    changed = [workspace.rel(workspace.folders_file)]
    for p in _docs_of_type(workspace, doc_type):   # 里面的文档移回根,不删文档
        doc = load(p)
        if in_tree(str(doc.frontmatter.get("folder", "") or "")):
            doc.frontmatter.pop("folder", None)
            doc.save()
            changed.append(workspace.rel(p.parent if ws.is_unit_doc(p) else p))
    _commit(workspace, [*changed, *memory.refresh(workspace)], f"delete folder {doc_type}/{path} (by {user})", user)


def rename_folder(workspace: ws.Workspace, doc_type: str, path: str, new_name: str, user: str, is_admin: bool = False) -> dict:
    """重命名文件夹(改末段名),连带所有子文件夹路径 + 归入其中的文档 frontmatter。仅创建者 / 管理员。"""
    path = _norm_folder(path)
    new_name = (new_name or "").strip().replace("/", "-")   # 名字本身不含分隔符
    if not new_name:
        raise ValueError("新文件夹名不能为空")
    reg = workspace.load_folders()
    lst = reg.get(doc_type, [])
    target = next((f for f in lst if _folder_path(f) == path), None)
    if target is None:
        raise FileNotFoundError(f"文件夹不存在: {doc_type}/{path}")
    owner = target.get("owner") if isinstance(target, dict) else None
    if not (is_admin or not owner or owner == user):   # 无主(旧数据)文件夹任何人可整理
        raise PermissionError(f"只有创建者『{owner or '?'}』或管理员能重命名该文件夹")
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    new_path = _norm_folder(parent + "/" + new_name if parent else new_name)
    if new_path == path:
        return {"old": path, "new": new_path}
    if any(_folder_path(f) == new_path for f in lst):
        raise FileExistsError(f"同级已存在同名文件夹: {doc_type}/{new_path}")
    rebase = lambda p: new_path + p[len(path):] if (p == path or p.startswith(path + "/")) else p
    new_lst = []                                          # 自身 + 所有子文件夹一起改路径前缀
    for f in lst:
        fp = _folder_path(f)
        if isinstance(f, dict):
            f2 = dict(f); f2["path"] = rebase(fp); new_lst.append(f2)
        else:
            new_lst.append(rebase(fp))
    reg[doc_type] = new_lst
    _save_folders(workspace, reg)
    changed = [workspace.rel(workspace.folders_file)]
    for p in _docs_of_type(workspace, doc_type):          # 归入其中(含子文件夹)的文档 frontmatter 跟着改
        doc = load(p)
        curf = str(doc.frontmatter.get("folder", "") or "")
        newf = rebase(curf)
        if newf != curf:
            doc.frontmatter["folder"] = newf
            doc.save()
            changed.append(workspace.rel(p.parent if ws.is_unit_doc(p) else p))
    _commit(workspace, [*changed, *memory.refresh(workspace)], f"rename folder {doc_type}/{path} → {new_path} (by {user})", user)
    return {"old": path, "new": new_path}


def rename_doc(workspace: ws.Workspace, doc_path: Path, new_title: str, user: str, is_admin: bool = False) -> dict:
    """给文档设显示标题(frontmatter `title`);磁盘目录/slug/冻结版本标签一律不动。仅 owner / 管理员。
    (改磁盘 slug 会打断所有 kb-freeze 标签、合并基线和 source_experience 引用,得不偿失 → 只改显示名。)"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    new_title = (new_title or "").strip()
    if not new_title:
        raise ValueError("标题不能为空")
    doc = load(doc_path)
    owner = str(doc.frontmatter.get("owner", "") or "")
    if not (is_admin or (owner and owner == user)):
        raise PermissionError(f"只有 owner『{owner or '?'}』或管理员能重命名该文档")
    doc.frontmatter["title"] = new_title
    doc.save()
    changed = workspace.rel(doc_path.parent if ws.is_unit_doc(doc_path) else doc_path)
    _commit(workspace, [changed, *memory.refresh(workspace)], f"rename doc {workspace.rel(doc_path)} → 「{new_title}」 (by {user})", user)
    return {"title": new_title}


def set_doc_folder(workspace: ws.Workspace, doc_path: Path, folder: str, author: str = "kb") -> None:
    """把一篇文档归入某文件夹(改 frontmatter `folder`;空=移出文件夹)。不动磁盘路径。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    doc = load(doc_path)
    folder = (folder or "").strip()
    if folder:
        doc.frontmatter["folder"] = folder
    else:
        doc.frontmatter.pop("folder", None)
    doc.save()
    _commit(workspace, [workspace.rel(doc_path.parent if ws.is_unit_doc(doc_path) else doc_path)],
            f"move {workspace.rel(doc_path)} → 文件夹『{folder or '(根)'}』 (by {author})", author)


# --- raw 依据 + 说明(溯源:知识文档由原始文件 + 人填说明提炼而来)------------------

def load_sources(workspace: ws.Workspace, doc_path: Path) -> list:
    """该文档的 raw 依据清单(sources.json)。每条: {name, sha256, size, type, by, date, note}。"""
    p = workspace.sources_path(doc_path)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (ValueError, OSError):
            return []
    return []


def _save_sources(workspace: ws.Workspace, doc_path: Path, srcs: list) -> str:
    sp = workspace.sources_path(doc_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(srcs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace.rel(sp)


def add_raw(workspace: ws.Workspace, doc_path: Path, filename: str, data: bytes, by: str, note: str = "") -> dict:
    """把一份 raw 原始依据存入该文档的证据档(字节进 blob store,不进 git),并登记进 sources.json
    (git 追踪的溯源底账)。返回该条目。同名内容不同 → blob 自动加短 hash 后缀。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    if not data:
        raise ValueError("空文件")
    meta = workspace.blobs.put(workspace.blob_ns(doc_path), filename, data)   # 大文件 I/O 放锁外
    entry = {**meta, "type": blobstore.guess_type(meta["name"]), "by": by, "date": _today(), "note": (note or "").strip()}
    with vcs.GIT_LOCK:   # sources.json 的读-改-写 + 提交 全在锁内 —— 并发上传同一篇不会互相丢更新
        srcs = [s for s in load_sources(workspace, doc_path) if s.get("name") != entry["name"]]
        srcs.append(entry)
        rel = _save_sources(workspace, doc_path, srcs)
        _commit(workspace, [rel], f"raw + {entry['name']} → {workspace.rel(doc_path)} (by {by})", by)
    return entry


def remove_raw(workspace: ws.Workspace, doc_path: Path, name: str, by: str) -> None:
    """移除一条 raw 依据(删 blob + 从 sources.json 摘除)。读-改-写全在锁内。"""
    with vcs.GIT_LOCK:
        srcs = load_sources(workspace, doc_path)
        kept = [s for s in srcs if s.get("name") != name]
        if len(kept) == len(srcs):
            raise FileNotFoundError(f"raw 不存在: {name}")
        workspace.blobs.delete(workspace.blob_ns(doc_path), name)
        rel = _save_sources(workspace, doc_path, kept)
        _commit(workspace, [rel], f"raw - {name} → {workspace.rel(doc_path)} (by {by})", by)


def get_note(workspace: ws.Workspace, doc_path: Path) -> str:
    """读该文档的说明.md(人填的 raw 上下文/口径);没有则空串。"""
    p = workspace.note_path(doc_path)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def set_note(workspace: ws.Workspace, doc_path: Path, text: str, by: str) -> None:
    """写该文档的说明.md(人填)。它连同 raw 一起是知识文档的溯源依据。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    np = workspace.note_path(doc_path)
    np.parent.mkdir(parents=True, exist_ok=True)
    with vcs.GIT_LOCK:   # 写 + 提交 在锁内(与并发的 add_raw/其它写串行)
        np.write_text(text or "", encoding="utf-8")
        _commit(workspace, [workspace.rel(np)], f"说明 → {workspace.rel(doc_path)} (by {by})", by)


def create_shell(workspace: ws.Workspace, doc_type: str, slug: str, author: str, folder: str = "") -> Path:
    """建空壳知识文档(不调 AI):只写 frontmatter + 占位正文。供"原始依据优先"流程——
    先建壳 → 上传 raw + 填说明 → 「从原始依据提取」。仅 经验 / 调研。"""
    slug = (slug or "").strip().replace("/", "-")
    if not slug:
        raise ValueError("目录名不能为空")
    if doc_type == "调研":
        out, name = workspace.research_dir / slug / "调研.md", "调研"
    elif doc_type == "经验":
        out, name = workspace.experience_dir / slug / "经验.md", "经验"
    else:
        raise ValueError("只支持 经验 / 调研 建空壳")
    if out.exists():
        raise FileExistsError(f"已存在同名文档: {workspace.rel(out)}")
    fm = {"owner": author, "author": author, "source_type": "亲历" if name == "经验" else "调研",
          "date": _today(), "status": "Draft", "entities": []}
    if name == "经验":
        fm["confidence"], fm["validation"] = "中", "未验证"
    if _norm_folder(folder):
        fm["folder"] = _norm_folder(folder)
    body = "> 待从原始依据提取。到「📎 原始依据」上传 raw 文件 + 填说明,再点「从原始依据提取」。\n"
    with vcs.GIT_LOCK:
        _write_doc(out, fm, body)
        _commit(workspace, [workspace.rel(out.parent), *memory.refresh(workspace)],
                f"new {name} shell {workspace.rel(out)} (by {author})", author)
    return out


# --- 从原始依据提取知识(带可验证溯源锚点)------------------------------------

_EXTRACT_CHUNK_CHARS = 1400        # 单块最大字符(过长切分)
_EXTRACT_TOTAL_BUDGET = 24000      # 喂给模型的证据总字符上限(超出截断并提示)
_TEXT_RAW_TYPES = {"pdf", "doc", "text", "html", "table"}   # 可抽文本的 raw
_IMG_MEDIA = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
_IMG_MAX_BYTES = 4_500_000         # 单图上限(<Anthropic 5MB);超限跳过
_MAX_IMAGES = 8                    # 单次提取最多带几张图(控 token)
_ANCHOR_RE = re.compile(r"\[\[src:([^\]]+)\]\]")


def _chunk_raw(workspace: ws.Workspace, doc_path: Path) -> tuple[list[dict], list[str]]:
    """把该文档的 raw 切成带 id 的证据块。文本块 {id:<文件>#c<n>, kind:'text', text};
    图片块 {id:<文件>#img, kind:'image', data, media_type}(走 Claude 视觉)。
    返回 (chunks, skipped_names);视频/音频/不支持的图片格式暂不纳入(列进 skipped)。"""
    from . import extract
    chunks: list[dict] = []
    skipped: list[str] = []
    total, images = 0, 0
    for s in load_sources(workspace, doc_path):
        name = s.get("name", "")
        typ = s.get("type")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if typ == "image" and ext in _IMG_MEDIA:          # 图片 → 视觉块
            if images >= _MAX_IMAGES:
                skipped.append(name)
                continue
            try:
                data = workspace.blobs.get(workspace.blob_ns(doc_path), name)
            except Exception:  # noqa: BLE001
                skipped.append(name)
                continue
            if len(data) > _IMG_MAX_BYTES:
                skipped.append(name)
                continue
            images += 1
            chunks.append({"id": f"{name}#img", "source": name, "kind": "image",
                           "data": data, "media_type": _IMG_MEDIA[ext]})
            continue
        if typ not in _TEXT_RAW_TYPES:                     # 视频/音频/其它 → 暂不纳入
            skipped.append(name)
            continue
        blob = workspace.blobs.get(workspace.blob_ns(doc_path), name)
        if typ == "pdf":                                   # PDF → 按页切,锚点带页号 #p<n>(可精确跳页)
            try:
                pages = extract.pdf_pages(blob)
            except Exception:  # noqa: BLE001
                skipped.append(name)
                continue
            for pno, ptext in enumerate(pages, 1):
                ptext = (ptext or "").strip()
                if not ptext:
                    continue
                piece = ptext[:_EXTRACT_CHUNK_CHARS * 2]   # 单页过长截断,页号锚点不变
                if total + len(piece) > _EXTRACT_TOTAL_BUDGET:
                    return chunks, skipped
                total += len(piece)
                chunks.append({"id": f"{name}#p{pno}", "source": name, "kind": "text", "text": piece})
            continue
        try:                                               # 其它文本(txt/html/doc/表格)→ 按段切 #c<n>
            text = extract.extract_text(name, blob)
        except Exception:  # noqa: BLE001 — 单个 raw 抽取失败不该阻断其余
            skipped.append(name)
            continue
        n = 0
        for para in re.split(r"\n\s*\n", text):
            para = para.strip()
            if not para:
                continue
            for i in range(0, len(para), _EXTRACT_CHUNK_CHARS):
                piece = para[i:i + _EXTRACT_CHUNK_CHARS]
                if total + len(piece) > _EXTRACT_TOTAL_BUDGET:
                    return chunks, skipped
                n += 1
                total += len(piece)
                chunks.append({"id": f"{name}#c{n}", "source": name, "kind": "text", "text": piece})
    return chunks, skipped


def _validate_anchors(body: str, valid_ids: set) -> tuple[str, int]:
    """校验正文里的 [[src:id]] 锚点:id 必须是真实证据块 id,否则当幻觉丢弃(去掉该锚点标记)。
    返回 (清洗后的正文, 丢弃条数)。这是防"提炼文档编造出处"的关键一关(DESIGN 溯源)。"""
    dropped = 0

    def _sub(m):
        nonlocal dropped
        if m.group(1).strip() in valid_ids:
            return m.group(0)
        dropped += 1
        return ""

    return _ANCHOR_RE.sub(_sub, body), dropped


_EXTRACT_SKELETON = {
    "经验": "## 情境快照\n## 关键决策\n## 为什么这么决\n## 结果\n## 可复用教训\n## 适用边界",
    "调研": "## 调研背景与目的\n## 现状描述\n## 关键发现\n## 涉及系统 / 数据 / 角色\n## 待确认问题\n## 参考与来源",
}


def extract_from_raw(workspace: ws.Workspace, doc_path: Path, author: str) -> dict:
    """从该文档的原始依据(raw 证据块)+ 人填说明,提炼出带**可验证溯源锚点**的知识正文,写入文档。
    每条知识点挂 [[src:<真实块id>]];编造的锚点会被校验丢弃。LLM 在锁外,只锁写盘+提交。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    srcs = load_sources(workspace, doc_path)
    if not srcs:
        raise ValueError("还没有原始依据 —— 先在「原始依据」里上传 raw 文件再提取。")
    if not llm.available():
        raise RuntimeError("AI 不可用:请先接入 ANTHROPIC_API_KEY")
    chunks, skipped = _chunk_raw(workspace, doc_path)
    if not chunks:
        raise ValueError("没有可提取的证据(视频/音频需转写,暂不支持;或抽取失败)。")
    doc = load(doc_path)
    dtype = "调研" if doc_path.name == "调研.md" else "经验"
    skeleton = _EXTRACT_SKELETON.get(dtype, _EXTRACT_SKELETON["经验"])
    note = get_note(workspace, doc_path) or "(无)"
    if any(c["kind"] == "image" for c in chunks):   # 有图 → 多模态(文字块 + 图片块),LLM 锁外
        content = [{"type": "text", "text": prompts.EXTRACT_USER.format(
            note=note, chunks="(证据块在本条消息里逐块给出,含文字与图片,每块前标有 [id])", skeleton=skeleton)}]
        for c in chunks:
            if c["kind"] == "text":
                content.append({"type": "text", "text": f"[{c['id']}]\n{c['text']}"})
            else:
                content.append({"type": "text", "text": f"[{c['id']}] 下面这张图片:"})
                content.append({"type": "image", "source": {"type": "base64",
                                "media_type": c["media_type"], "data": base64.b64encode(c["data"]).decode("ascii")}})
        body = llm.complete_blocks(prompts.EXTRACT_SYSTEM, content, purpose="extract")
    else:                                            # 纯文本 → 普通 complete
        corpus = "\n\n".join(f"[{c['id']}]\n{c['text']}" for c in chunks)
        body = llm.complete(prompts.EXTRACT_SYSTEM,
                            prompts.EXTRACT_USER.format(note=note, chunks=corpus, skeleton=skeleton), purpose="extract")
    body, dropped = _validate_anchors(_strip_open_questions(body), {c["id"] for c in chunks})
    rel = workspace.rel(doc_path)
    with vcs.GIT_LOCK:   # 只锁写盘 + 重建记忆 + 提交
        Document(path=doc_path, frontmatter=doc.frontmatter, body="\n" + body.strip() + "\n").save()
        _commit(workspace, [workspace.rel(doc_path.parent if ws.is_unit_doc(doc_path) else doc_path), *memory.refresh(workspace)],
                f"extract from raw → {rel} (by {author})", author)
    return {"chunks": len(chunks), "dropped": dropped, "skipped": skipped}


# --- contract (对齐文件) -----------------------------------------------------

def _set_folder(p: Path, folder: str) -> None:
    folder = _norm_folder(folder)
    if folder:
        d = load(p); d.frontmatter["folder"] = folder; d.save()


def create_contract(workspace: ws.Workspace, slug: str, owner: str, summary: str = "", folder: str = "") -> Path:
    """新建共享契约(对齐文件)shared/contracts/<slug>.md,提交并重建索引。
    契约 = 被多篇 spec 用 `@contract:<slug>` 引用、导出时自动内联的公共实体/API/可复用模块。"""
    slug = (slug or "").strip()
    if not slug:
        raise ValueError("契约名(slug)不能为空")
    p = workspace.contracts_dir / f"{slug}.md"
    if p.exists():
        raise FileExistsError(f"契约已存在: {workspace.rel(p)}")
    p.parent.mkdir(parents=True, exist_ok=True)
    text = templates.contract(slug, owner)
    if summary.strip():
        text = text.replace("<一句话:这个契约是什么>", summary.strip())
    p.write_text(text, encoding="utf-8")
    _set_folder(p, folder)   # 建在某文件夹里
    _commit(workspace, [workspace.rel(p), *memory.refresh(workspace)],
            f"new contract {workspace.rel(p)} (by {owner})", owner)
    return p


def create_canonical(workspace: ws.Workspace, slug: str, owner: str, summary: str = "", folder: str = "") -> Path:
    """新建 canonical 决策锚点页 canonical/<slug>.md,提交并重建索引。"""
    slug = (slug or "").strip()
    if not slug:
        raise ValueError("canonical 名(slug)不能为空")
    p = workspace.root / "canonical" / f"{slug}.md"
    if p.exists():
        raise FileExistsError(f"canonical 已存在: {workspace.rel(p)}")
    p.parent.mkdir(parents=True, exist_ok=True)
    text = templates.canonical(slug, owner)
    if summary.strip():
        text = text.replace("（一句话。别处一律引用本结论,不复制。）", summary.strip())
    p.write_text(text, encoding="utf-8")
    _set_folder(p, folder)
    _commit(workspace, [workspace.rel(p), *memory.refresh(workspace)],
            f"new canonical {workspace.rel(p)} (by {owner})", owner)
    return p


# --- compile ----------------------------------------------------------------

COMPILE_CONTRACT_CAP = 20   # 契约不多时全给模型;超过则按"与本经验的相关性"预筛 top-k(避免 prompt 撑爆)


def _compile_assets(workspace: ws.Workspace, exp_doc) -> str:
    """给 compile 的"可复用契约清单"。契约 ≤ CAP:全给。超过:按与经验相关性 BM25 取 top-CAP,
    并附一行"另有 N 个未列出"——让模型知道还有更多、可按 id 引用,而不是被静默隐藏。"""
    items = [(cf, load(cf)) for cf in workspace.contract_files()]
    if not items:
        return "(暂无共享契约)"
    omitted = 0
    if len(items) > COMPILE_CONTRACT_CAP:
        ctokens = [_tokens(f"{cf.stem} {cd.get('summary','')} {cd.body}") for (cf, cd) in items]
        scores = _bm25_scores(ctokens, _tokens(exp_doc.render()))
        keep = sorted(range(len(items)), key=lambda i: scores[i], reverse=True)[:COMPILE_CONTRACT_CAP]
        keep_set = set(keep)
        omitted = len(items) - len(keep_set)
        items = [items[i] for i in keep]
    lines = "\n".join(f"- `{cf.stem}` — {cd.get('summary', '(无摘要)')}" for (cf, cd) in items)
    if omitted:
        lines += f"\n- (另有 {omitted} 个相关性较低的契约未列出;若确需复用,可按已知 id 用 `@contract:<id>` 引用)"
    return lines


def compile_spec(
    workspace: ws.Workspace, exp_slug: str, out_slug: str | None = None, *, allow_draft: bool = False,
    src_type: str = "经验",
) -> Path:
    # 源可以是「经验」或「调研」——两类都可转化为工程转化文档
    if src_type == "调研":
        exp_path = workspace.research_dir / exp_slug / "调研.md"
    else:
        src_type, exp_path = "经验", workspace.experience_dir / exp_slug / "经验.md"
    if not exp_path.exists():
        raise FileNotFoundError(f"{src_type}文档不存在: {workspace.rel(exp_path)}")
    out_slug = out_slug or exp_slug
    out = workspace.engineering_dir / out_slug / "工程转化.md"

    # Only frozen versions compile (DESIGN.md §3). Read the source from its
    # freeze tag; fall back to the working tree only with --allow-draft.
    exp_doc = load(exp_path)   # 编译读当前内容(不再有冻结版快照)
    constraints = workspace.constraints.read_text(encoding="utf-8") if workspace.constraints.exists() else "(无)"
    assets = _compile_assets(workspace, exp_doc)   # 相关性预筛(契约多时),见 _compile_assets

    sys = prompts.COMPILE_SYSTEM
    user = prompts.COMPILE_USER.format(constraints=constraints, assets=assets, experience=exp_doc.render())

    fm = {
        "owner": exp_doc.get("owner", ""),
        "status": "Draft",
        "source_experience": workspace.rel(exp_path),
        "date": _today(),
    }

    if not llm.available():
        body = _stub("compile", sys, user)
    else:
        # 编译不再自动造开放问题;缺口交给「全篇洞察」。LLM 在锁外跑。
        body = "\n" + _strip_open_questions(llm.complete(sys, user, purpose="compile")).strip() + "\n"
    with vcs.GIT_LOCK:   # 只锁写盘 + reindex(重建并提交 index/entities)
        _write_doc(out, fm, body)
        _reindex(workspace, f"reindex: compile {workspace.rel(out)}")   # 新 spec 进目录
    return out


# --- critic -----------------------------------------------------------------

def critic(workspace: ws.Workspace, spec_slug: str) -> dict:
    spec_path = workspace.engineering_dir / spec_slug / "工程转化.md"
    if not spec_path.exists():
        raise FileNotFoundError(f"工程转化文档不存在: {workspace.rel(spec_path)}")
    spec_doc = load(spec_path)

    if not llm.available():
        return {"available": False, "prompt": prompts.CRITIC_USER.format(spec=spec_doc.body)}

    result = llm.complete_json(
        prompts.CRITIC_SYSTEM, prompts.CRITIC_USER.format(spec=spec_doc.body), prompts.CRITIC_SCHEMA,
        purpose="critic",
    )
    findings = result.get("findings", [])
    # 防幻觉(DESIGN §6.5):每条引用的 loc 必须能在正文里找到,找不到的当作瞎编丢弃。
    findings, dropped = _filter_hallucinated_loc(findings, spec_doc.body)
    blocking = [f for f in findings if f.get("blocking")]
    # 不再自动建开放问题(留言&提问只做团队交互);发现作为「全篇洞察」的可完善建议返回。
    suggestions = [
        f"{'🔴 会卡住实现 · ' if f.get('blocking') else ''}[{f.get('type','')}] {f.get('loc','')} — {f.get('what_id_assume','')}"
        for f in findings
    ]
    n = len(findings)
    summary = (f"完整性检测(以零上下文 coding agent 视角通读这份 spec):共 {n} 条要点"
               + (f",其中 {len(blocking)} 条不补就没法开始写对应代码(建议优先)。" if blocking else "(没有会卡住实现的硬缺口)。")
               + (f"(已丢弃 {dropped} 条引用不存在的疑似幻觉。)" if dropped else "")
               if n else "完整性检测:没发现明显要猜/缺的地方,可以直接照它写。")
    return {"available": True, "summary": summary, "suggestions": suggestions, "findings": findings, "blocking": blocking}


def _filter_hallucinated_loc(findings: list, body: str) -> tuple[list, int]:
    """丢弃 loc 在正文里找不到的 finding(疑似模型瞎编的引用,DESIGN §6.5)。返回(留存, 丢弃数)。"""
    body_l = (body or "").lower()
    kept = []
    for f in findings:
        loc = str(f.get("loc", "")).strip()
        toks = [t for t in re.split(r"[\s,,、::#`|/()（）]+", loc.lower()) if len(t) >= 2]
        if (not loc) or (loc.lower() in body_l) or any(t in body_l for t in toks):
            kept.append(f)   # 没给位置 / 位置或其中实词能在正文找到 → 保留
    return kept, len(findings) - len(kept)


# --- 全库检索 / 问知识库(复用 BM25,零新依赖、零向量库)------------------------

def _doc_title(d, path: Path) -> str:
    t = str(d.get("title") or "").strip()
    if t:
        return t
    return path.parent.name if ws.is_unit_doc(path) else path.stem


def _snippet(text: str, n: int = 160) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip() and not ln.lstrip().startswith("##")]
    s = " ".join(lines).strip()
    return (s[:n] + "…") if len(s) > n else s


def _corpus_sections(workspace: ws.Workspace) -> list:
    """全库语料:每篇文档的每个 ## 段落 → (path, title, heading, text)。"""
    canon = sorted((workspace.root / "canonical").glob("*.md")) if (workspace.root / "canonical").exists() else []
    docs = (workspace.experience_docs() + workspace.engineering_docs() + workspace.research_docs()
            + workspace.contract_files() + canon)
    out = []
    for p in docs:
        try:
            d = load(p)
        except (ValueError, OSError):
            continue
        title = _doc_title(d, p)
        head, secs = _split_sections(d.body)
        if head.strip():
            out.append((p, title, "(开头)", head))
        for h, text in secs:
            out.append((p, title, h.lstrip("# ").strip(), text))
    return out


def search_corpus(workspace: ws.Workspace, query: str, k: int = 8) -> list[dict]:
    """全库词法检索(BM25 over 所有文档的段落)。零 token、无向量库。返回按相关性排序的命中段落。"""
    if not (query or "").strip():
        return []
    corpus = _corpus_sections(workspace)
    if not corpus:
        return []
    # 检索也把文档标题 + 段落标题算进去 —— 否则像「Efiling调研」这种关键词只在标题、正文没提的文档搜不到
    scores = _bm25_scores([_tokens(f"{title} {heading} {text}") for (_, title, heading, text) in corpus], _tokens(query))
    ranked = sorted(zip(corpus, scores), key=lambda x: x[1], reverse=True)
    hits = []
    for (p, title, heading, text), s in ranked[:k]:
        if s <= 0:
            break
        hits.append({"path": workspace.rel(p), "title": title, "heading": heading,
                     "snippet": _snippet(text), "score": round(float(s), 2)})
    return hits


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", (s or "").lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())


def _fuzzy(a: str, b: str) -> float:
    """字符二元重叠系数:缓解"词不达意"(变体/子串/拼写小差),不依赖精确分词。"""
    A, B = _bigrams(a), _bigrams(b)
    return len(A & B) / (min(len(A), len(B)) or 1) if A and B else 0.0


def search_docs(workspace: ws.Workspace, query: str, k: int = 8) -> list[dict]:
    """全库检索的"文档级"结果:每篇文档只出一行(取它最匹配的那一段做预览),不再把同一篇的
    多个章节堆一堆。相关性 = 该文档最佳段落的 BM25 + 标题模糊(抓换说法/变体,缓解词不达意)。"""
    q = (query or "").strip()
    if not q:
        return []
    corpus = _corpus_sections(workspace)
    if not corpus:
        return []
    scores = _bm25_scores([_tokens(f"{title} {heading} {text}") for (_, title, heading, text) in corpus], _tokens(q))
    best: dict = {}   # path -> 该文档得分最高的段落
    for (p, title, heading, text), s in zip(corpus, scores):
        if p not in best or s > best[p]["bm"]:
            best[p] = {"title": title, "heading": heading, "snippet": _snippet(text), "bm": s}
    bmax = max((b["bm"] for b in best.values()), default=0.0) or 1.0
    ranked = []
    for p, b in best.items():
        score = 0.7 * (b["bm"] / bmax) + 0.3 * _fuzzy(q, b["title"])
        if score > 0.04:
            ranked.append((p, b, score))
    ranked.sort(key=lambda x: x[2], reverse=True)
    return [{"path": workspace.rel(p), "title": b["title"], "heading": b["heading"],
             "snippet": b["snippet"], "score": round(float(sc), 3)} for (p, b, sc) in ranked[:k]]


# --- 建议关联(系统自动发现"该连的关系",人一键采纳才落成真实一行)-------------------
def suggest_links(workspace: ws.Workspace, doc_path: Path, k: int = 6) -> dict:
    """给这篇文档推荐"该连的关系"(候选,不落库,确定性、无 LLM):
    - anchors: 正文提及 / 相似文档挂载,但本文尚未挂载的 canonical 决策锚点(采纳=写 entities:)
    - docs:    内容相似、且尚未 related 的其它知识文档(采纳=写 related:)
    只做召回推荐;人点"采纳"才写回文档、连成星座边(见 link_anchor / link_doc)。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    doc = load(doc_path)
    self_rel = workspace.rel(doc_path)
    mounted = set(memory._mounts(doc))

    pages: dict[str, str] = {}   # canonical 决策锚点名 → 页路径(只建议真实存在的锚点)
    for cf in memory._canonical_files(workspace):
        cdoc = load(cf)
        pages[str(cdoc.frontmatter.get("title") or cf.stem)] = workspace.rel(cf)

    anchors: list[dict] = []
    seen: set[str] = set()
    for r in memory.related_anchors(workspace, doc):   # (a) 正文提及但未挂载
        if not r.get("mounted") and r["anchor"] not in seen:
            anchors.append({"anchor": r["anchor"], "page": r["page"],
                            "conclusion": r.get("conclusion", ""), "why": "正文提及,未挂载"})
            seen.add(r["anchor"])

    title = str(doc.frontmatter.get("title") or doc_path.parent.name)
    query = f"{title} {memory._doc_summary(doc)} {doc.body[:600]}".strip()
    _rel_fm = doc.frontmatter.get("related") or []
    if isinstance(_rel_fm, str):   # 标量 related 也当单元素,否则会被逐字符拆开、去重失效
        _rel_fm = [_rel_fm]
    already = {str(x).strip() for x in _rel_fm if str(x).strip()}
    docs: list[dict] = []
    for hit in search_docs(workspace, query, k=k + 6):
        hp = hit["path"]
        if hp == self_rel:
            continue
        try:   # (b) 借相似文档挂载的 canonical 锚点(本文未挂 → 建议挂)
            hdoc = load(workspace.root / hp)
            for a in memory._mounts(hdoc):
                if a in pages and a not in mounted and a not in seen:
                    anchors.append({"anchor": a, "page": pages[a], "conclusion": "",
                                    "why": f"相似文档《{hit['title']}》挂此锚点"})
                    seen.add(a)
        except Exception:
            pass
        # 相关文档:仅知识文档(经验/工程转化/调研),排除自身/已关联/canonical/契约
        if hp not in already and hp.startswith(("经验/", "工程转化/", "调研/")) and len(docs) < k:
            docs.append({"path": hp, "title": hit["title"], "snippet": hit["snippet"],
                         "score": hit["score"], "why": "内容相似"})
    return {"anchors": anchors[:k], "docs": docs}


def link_anchor(workspace: ws.Workspace, doc_path: Path, anchor: str, user: str, is_admin: bool = False) -> dict:
    """采纳「挂到决策锚点」建议:把 anchor 追加进 frontmatter `entities` 并提交。仅 owner / 管理员。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    anchor = (anchor or "").strip()
    if not anchor:
        raise ValueError("锚点不能为空")
    with vcs.GIT_LOCK:   # 锁内重读-改-写-提交,避免并发丢更新
        doc = load(doc_path)
        owner = str(doc.frontmatter.get("owner", "") or "")
        if not (is_admin or (owner and owner == user)):
            raise PermissionError(f"只有 owner『{owner or '?'}』或管理员能改这篇文档的关联")
        ents = memory._mounts(doc)
        if anchor in ents:
            return {"entities": ents, "added": False}
        ents.append(anchor)
        doc.frontmatter["entities"] = ents
        doc.save()
        changed = workspace.rel(doc_path.parent if ws.is_unit_doc(doc_path) else doc_path)
        _commit(workspace, [changed, *memory.refresh(workspace)],
                f"link: {workspace.rel(doc_path)} 挂载锚点『{anchor}』(by {user})", user)
    return {"entities": ents, "added": True}


def link_doc(workspace: ws.Workspace, doc_path: Path, target: str, user: str, is_admin: bool = False) -> dict:
    """采纳「关联相关文档」建议:把 target(另一篇文档的 rel 路径)追加进 frontmatter `related` 并提交。仅 owner / 管理员。"""
    if not doc_path.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(doc_path)}")
    target = (target or "").strip()
    if not target:
        raise ValueError("目标文档不能为空")
    if target == workspace.rel(doc_path):
        raise ValueError("不能关联到自己")
    if not target.startswith(("经验/", "工程转化/", "调研/")):   # 只能关联到知识文档,否则会投影成永久 dangling 边
        raise ValueError("只能关联到经验/工程转化/调研 文档")
    if not (workspace.root / target).exists():
        raise FileNotFoundError(f"目标文档不存在: {target}")
    with vcs.GIT_LOCK:
        doc = load(doc_path)
        owner = str(doc.frontmatter.get("owner", "") or "")
        if not (is_admin or (owner and owner == user)):
            raise PermissionError(f"只有 owner『{owner or '?'}』或管理员能改这篇文档的关联")
        rels = doc.frontmatter.get("related") or []
        if isinstance(rels, str):
            rels = [rels]
        rels = [str(x).strip() for x in rels if str(x).strip()]
        if target in rels:
            return {"related": rels, "added": False}
        rels.append(target)
        doc.frontmatter["related"] = rels
        doc.save()
        changed = workspace.rel(doc_path.parent if ws.is_unit_doc(doc_path) else doc_path)
        _commit(workspace, [changed, *memory.refresh(workspace)],
                f"link: {workspace.rel(doc_path)} —关联→ {target} (by {user})", user)
    return {"related": rels, "added": True}


def ask_kb(workspace: ws.Workspace, query: str, user: str = "local") -> dict:
    """问知识库:BM25 取全库最相关段落作上下文,LLM 按出处作答(不编、库里没有就说没有)。"""
    if not (query or "").strip():
        return {"available": True, "answer": "(请输入问题)", "sources": []}
    hits = search_corpus(workspace, query, k=6)
    if not hits:   # 纯 BM25(整词)没命中 → 回退到实时检索同款(BM25+标题模糊),保证"检索框能看到的,回车 AI 也能答"
        hits = search_docs(workspace, query, k=6)
    if not llm.available():
        return {"available": False, "answer": "", "sources": hits}   # 无 LLM:退化成检索,给出命中片段
    context = "\n\n".join(
        f"[来源 {i + 1}] {h['title']} · {h['heading']}\n{h['snippet']}" for i, h in enumerate(hits)
    ) or "(知识库里没有检索到相关内容)"
    answer = llm.complete(
        prompts.ASK_KB_SYSTEM,
        prompts.ASK_KB_USER.format(context=context, question=query),
        effort="medium", max_tokens=1200, purpose="ask", session="ask",
    )
    return {"available": True, "answer": answer, "sources": hits}


# --- insight (全篇洞察) -------------------------------------------------------

def insight(workspace: ws.Workspace, doc_path: Path) -> dict:
    """全篇洞察:AI 摘要 + 可完善建议(只读,不写文档)。无 LLM 时返回 available=False。"""
    doc = load(doc_path)
    if not llm.available():
        return {"available": False, "summary": "", "suggestions": []}
    r = llm.complete_json(
        prompts.INSIGHT_SYSTEM,
        prompts.INSIGHT_USER.format(doc=doc.render()[:16000]),
        prompts.INSIGHT_SCHEMA, effort="medium", max_tokens=2000, purpose="insight",
    )
    return {"available": True, "summary": r.get("summary", ""), "suggestions": r.get("suggestions", [])}


# --- deposit ----------------------------------------------------------------

def deposit(workspace: ws.Workspace, doc_path: Path, qid: str) -> dict:
    """把某文档问题集里 qid 的答案沉淀进该文档(署名脚注)。问题集是文档自己的。"""
    qpath = workspace.question_path_for(doc_path, qid)
    if not qpath.exists():
        raise FileNotFoundError(f"开放问题不存在: {workspace.rel(qpath)}")
    qdoc = load(qpath)
    target = doc_path
    if not target.exists():
        raise FileNotFoundError(f"文档不存在: {workspace.rel(target)}")

    question = _first_heading(qdoc.body) or "(问题)"
    answer = _section_after(qdoc.body, "答案") or ""
    who = qdoc.get("source_person") or qdoc.get("assignee") or "研究者"

    if not answer.strip() or "研究者把答案写在这里" in answer:
        raise ValueError(f"{qid} 的答案为空 — 请先在 questions/{qid}.md 的'## 答案'里填写并把 status 改为 answered")

    target_rel = workspace.rel(target)
    tdoc = load(target)
    if not llm.available():
        return {"available": False, "target": target_rel}

    new_body = llm.complete(   # 沉淀的 LLM 锁外
        prompts.DEPOSIT_SYSTEM.format(qid=qid),
        prompts.DEPOSIT_USER.format(qid=qid, question=question, who=who, date=_today(), answer=answer, body=tdoc.body),
        purpose="deposit",
    )
    # 沉淀同时清掉该问题的锚点 —— TODO/OQ 这条待填槽位就算真正解决(请求1:答完即清)
    new_body = re.sub(rf"<!--\s*OQ:{re.escape(qid)}\b[^>]*-->\s*", "", new_body)
    # 防漂移(DESIGN §9):新结论 vs 本文档挂载 canonical 锚点当前结论;这一步也调 LLM,同样放锁外、只返回命中
    conflicts = _check_contradictions(workspace, target, question, answer, who)

    with vcs.GIT_LOCK:   # 只锁写盘 + 记冲突台账 + 提交
        Document(path=target, frontmatter=tdoc.frontmatter, body="\n" + new_body.strip() + "\n").save()
        if conflicts:
            _record_conflicts(workspace, target_rel, who, conflicts)   # 矛盾入 conflicts.md(移到锁内写)
        conflict_paths = [workspace.rel(workspace.conflicts_file)] if conflicts else []
        qdoc.frontmatter["status"] = "resolved"   # 标记问题已解决
        qdoc.save()
        # 沉淀是一次有意义的改动,提交文档目录(含 questions/)+ 重建的 index/entities(+ 冲突台账)成一个具名版本
        _commit(workspace, [workspace.rel(target.parent), *memory.refresh(workspace), *conflict_paths],
                f"deposit {qid} → {target_rel} (by {who})", who)
    return {"available": True, "target": target_rel, "conflicts": conflicts}


# --- helpers ----------------------------------------------------------------

def _check_contradictions(workspace: ws.Workspace, target: Path, question: str, answer: str, who: str) -> list[dict]:
    """新沉淀的结论 vs 本文档挂载的 canonical 锚点当前结论。仅当文档挂载了带结论的 canonical 页才跑,
    需 LLM(不可用则静默跳过 —— 与全库降级策略一致);只回传命中(写 conflicts.md 由 deposit 在写锁内做)。"""
    anchors = memory.mounted_conclusions(workspace, load(target))
    if not anchors or not llm.available():
        return []
    hits: list[dict] = []
    for a in anchors:
        try:
            verdict = llm.complete_json(
                prompts.CONFLICT_SYSTEM,
                prompts.CONFLICT_USER.format(anchor=a["anchor"], conclusion=a["conclusion"],
                                             question=question, answer=answer),
                prompts.CONFLICT_SCHEMA, effort="medium", max_tokens=1000, purpose="deposit",
            )
        except Exception:  # noqa: BLE001 — 防漂移检查失败绝不该挡住沉淀
            continue
        if verdict.get("contradicts"):
            hits.append({"anchor": a["anchor"], "page": a["page"],
                         "owner": a["owner"], "why": verdict.get("why", "")})
    return hits   # 只返回命中;写 conflicts.md 由调用方(deposit)在写锁内做


def _record_conflicts(workspace: ws.Workspace, target_rel: str, who: str, hits: list[dict]) -> None:
    path = workspace.conflicts_file
    header = "# 矛盾台账(append-only)\n\n> 格式: `[日期] A结论X 与 B结论Y 冲突 | 仲裁人 | 裁决 | status`\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else header
    rows = [
        f"[{_today()}] 『{target_rel}』新沉淀(@{who}) 与 canonical『{h['anchor']}』当前结论冲突"
        f" | 仲裁人:@{h['owner']} | {h['why']} | status: open"
        for h in hits
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing.rstrip() + "\n" + "\n".join(rows) + "\n", encoding="utf-8")


def _reindex(workspace: ws.Workspace, message: str, author: str = "kb") -> list[str]:
    """Rebuild index.md + entities.md and commit them on their own (for call sites
    that don't already commit a doc dir, e.g. compile). Returns changed rel-paths."""
    changed = memory.refresh(workspace)
    if changed:
        _commit(workspace, changed, message, author)
    return changed


def _commit(workspace: ws.Workspace, paths: list[str], message: str, author: str) -> None:
    """把改动落进 git 版本引擎(仓库未初始化则静默跳过)。
    每次有意义的改动都成为一个具名版本——这样新文档从诞生起就有基线和历史,
    propose 的评审 diff、版本&diff、冻结/复原才都有东西可比(DESIGN.md §2)。"""
    if vcs.is_repo(workspace.root):
        vcs.snapshot(workspace.root, paths, message, author=author)


def _stub(kind: str, system: str, user: str) -> str:
    return (
        f"\n<!-- STUB: LLM 不可用,未生成内容。设置 ANTHROPIC_API_KEY 并安装 anthropic 后重跑 `kb {kind}`。-->\n\n"
        f"<details><summary>本应发送给 Claude 的 prompt(供人工执行)</summary>\n\n"
        f"SYSTEM:\n```\n{system}\n```\n\nUSER:\n```\n{user[:4000]}\n```\n</details>\n"
    )


def _first_heading(body: str) -> str | None:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return None


def _section_after(body: str, name: str) -> str | None:
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#") and name in line:
            return "\n".join(lines[i + 1:]).strip()
    return None
