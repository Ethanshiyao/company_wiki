"""Agent loop:模型 → 调工具 → 拿结果 → 继续推理,直到给出最终回答(借鉴 Claude Code / dsh 的工具管线)。

  * 每一轮模型调用都走统一 LLM 管线(权限 / 脱敏 / 会话日志),所以循环里没有管线外的模型调用。
  * 工具是注册表里的一等公民,各带最低角色:使用者(viewer)连"改文档"这个工具都看不到;
    即便模型硬调,tool.pre 事件上的权限钩子也会拒绝,并把拒绝作为工具结果还给模型(不中断循环)。
  * 每次工具调用与结果各记一行会话日志(session.tool_call / session.tool_result)。
  * 身份只从调用上下文(CALL_CTX)读,不接受参数传入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import kernel as K
from . import llm, memory, permissions, sessionlog, vcs
from . import workspace as ws
from .frontmatter import Document, load

MAX_STEPS = 8            # ponytail: 固定步数上限,出现真需要长链路的任务再做预算/续跑
READ_LIMIT = 12000       # 单次读文档回给模型的字符上限


@dataclass
class Env:
    """一次 agent 运行的环境与产出。"""
    workspace: ws.Workspace
    user: str
    sources: list = field(default_factory=list)   # 检索命中,按 [来源 N] 的 N-1 下标
    edits: list = field(default_factory=list)     # 已落盘的修改 [{path, rev}]


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    min_role: str
    fn: Callable[..., str]


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, props: dict, min_role: str = "viewer"):
    def deco(fn):
        TOOLS[name] = Tool(name, description, {"type": "object", "properties": props,
                                               "required": list(props), "additionalProperties": False}, min_role, fn)
        return fn
    return deco


def _doc_path(env: Env, path: str) -> Path:
    """工具只能碰工作区里的知识文档:挡目录穿越,也挡 .kb/(账号、密钥、会话)和 .git/。"""
    root = env.workspace.root
    p = (root / path).resolve()
    if root not in p.parents or p.suffix != ".md" or {".kb", ".git"} & set(p.relative_to(root).parts):
        raise PermissionError(f"不允许访问: {path}")
    if not p.exists():
        raise FileNotFoundError(f"文档不存在: {path}")
    return p


def add_sources(env: Env, hits: list[dict]) -> str:
    """把检索命中并入本次运行的出处表(去重),返回给模型看的带编号文本。"""
    lines = []
    for h in hits:
        key = (h["path"], h.get("heading", ""))
        idx = next((i for i, s in enumerate(env.sources) if (s["path"], s.get("heading", "")) == key), None)
        if idx is None:
            env.sources.append(h); idx = len(env.sources) - 1
        lines.append(f"[来源 {idx + 1}] {h['title']} · {h.get('heading', '')} ({h['path']})\n{h.get('snippet', '')}")
    return "\n\n".join(lines) or "(没有检索到相关内容)"


@tool("search_kb", "在知识库全库检索与查询最相关的段落。返回带编号的片段,回答时用 [来源 N] 引用。",
      {"query": {"type": "string", "description": "检索关键词或问题"}})
def _search_kb(env: Env, query: str) -> str:
    from . import commands
    return add_sources(env, commands.search_corpus(env.workspace, query, k=5)
                       or commands.search_docs(env.workspace, query, k=5))


@tool("read_doc", "读取一篇知识文档的完整正文(片段不够时用)。path 用检索结果里括号内的路径。",
      {"path": {"type": "string"}})
def _read_doc(env: Env, path: str) -> str:
    text = load(_doc_path(env, path)).body
    return text[:READ_LIMIT] + ("\n…(已截断)" if len(text) > READ_LIMIT else "")


@tool("edit_doc", "修改一篇知识文档:把正文里原样存在且只出现一次的 old 替换成 new(新增=在 new 里保留 old 并接上新内容;"
                  "删除=new 为空串)。立即写入并提交。", {"path": {"type": "string"}, "old": {"type": "string"},
                                            "new": {"type": "string"}}, min_role="trainer")
def _edit_doc(env: Env, path: str, old: str, new: str) -> str:
    from . import commands
    p = _doc_path(env, path)
    with vcs.GIT_LOCK:                       # 工具执行不含模型调用,只锁读-改-写-提交
        doc = load(p)
        n = doc.body.count(old) if old else 0
        if n != 1:
            raise ValueError(f"old 在正文里出现了 {n} 次(必须恰好 1 次),请带上更多上下文使其唯一")
        commands.unfreeze_on_edit(doc.frontmatter)          # 定稿后被改 → 回到 Draft
        Document(path=p, frontmatter=doc.frontmatter, body=doc.body.replace(old, new)).save()
        w = env.workspace
        rel = w.rel(p)
        commands._commit(w, [w.rel(p.parent if ws.is_unit_doc(p) else p), *memory.refresh(w)],
                         f"chat-edit {rel} (by {env.user})", env.user)
        rev = vcs.current_rev(w.root)[:8] if vcs.is_repo(w.root) else ""
    env.edits.append({"path": rel, "rev": rev})
    return f"已修改并提交 {rel}" + (f"(commit {rev})" if rev else "")


def tool_permission_hook(ctx: K.Ctx) -> None:
    t, role = ctx.data["tool"], ctx.data["call"].role
    if not permissions.at_least(role, t.min_role):     # 子 agent 继承父角色,这里同样拦
        raise K.Denied(f"当前角色({role})无权使用工具 {t.name}")


def _step(system, msgs, specs, *, purpose, session, doc, budget, used, log, call) -> tuple[dict, list, int]:
    """一步 = 压力检查 → 模型调用;模型报上下文溢出 → 强制压缩一次后重试(没压出变化就原样抛出)。"""
    comp = K.current().get("compaction")

    def compact(trigger):
        nonlocal msgs
        r = comp.if_needed(msgs, used=used, budget=budget, trigger=trigger, session=session, doc=doc)
        if r:
            msgs = r["messages"]
            log.append(call.user, "session.compaction",
                       {k: r[k] for k in ("summary", "keep", "pruned", "trigger", "before", "after")} | {"scope": "agent", "doc": doc},
                       session=session, origin=call.origin)
        return r

    compact("pressure")
    try:
        r = llm.tool_turn(system, msgs, specs, purpose=purpose, session=session, doc=doc)
    except K.ContextOverflow:
        if not compact("context-overflow"):
            raise
        r = llm.tool_turn(system, msgs, specs, purpose=purpose, session=session, doc=doc)
    return r, msgs, r.get("usage_tokens") or comp_estimate(msgs, system)


def comp_estimate(msgs, system):
    from .compaction import estimate
    return estimate(msgs, system)


def run(workspace: ws.Workspace, system: str, messages: list[dict], *, purpose: str, session: str,
        doc: str | None = None, env: Env | None = None, max_steps: int = MAX_STEPS,
        only: set[str] | None = None) -> dict:
    """turn → step 循环。only:把可用工具再收窄到这个集合(子 agent 用),永远不会超出角色允许的范围。"""
    call = K.CALL_CTX.get()                  # 未设置 → LookupError:不存在匿名的 agent 运行
    k, log = K.current(), sessionlog.JsonlSessionLog(workspace.root)
    env = env or Env(workspace, call.user)
    allowed = {n: t for n, t in TOOLS.items() if permissions.at_least(call.role, t.min_role)
               and (only is None or n in only) and not (n == "delegate" and call.depth >= MAX_DEPTH)}
    specs = [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in allowed.values()]
    budget = int(getattr(k.cfg, "context_budget", 150000))
    msgs, text, used = list(messages), "", 0
    for step in range(1, max_steps + 1):
        r, msgs, used = _step(system, msgs, specs, purpose=purpose, session=session, doc=doc,
                              budget=budget, used=used, log=log, call=call)
        text = r.get("text", "")
        if not r.get("tool_calls"):
            return {"text": text, "sources": env.sources, "edits": env.edits, "steps": step}
        msgs.append({"role": "assistant", "content": r["content"]})   # 原样回传(含思考块),不改不删
        results = []
        for c in r["tool_calls"]:
            log.append(call.user, "session.tool_call", {"name": c["name"], "input": c["input"], "doc": doc},
                       session=session, origin=call.origin)
            try:
                t = allowed.get(c["name"]) or TOOLS.get(c["name"])
                if t is None:
                    raise K.Denied(f"没有这个工具: {c['name']}")
                if c["name"] not in allowed:  # 角色够但被 only/深度收窄 → 也拒
                    k.emit("tool.pre", K.Ctx("tool.pre", {"tool": t, "input": c["input"], "call": call}))
                    raise K.Denied(f"本次运行不提供工具 {c['name']}")
                k.emit("tool.pre", K.Ctx("tool.pre", {"tool": t, "input": c["input"], "call": call}))
                out, err = t.fn(env, **c["input"]), False
                k.emit("tool.post", K.Ctx("tool.post", {"tool": t, "input": c["input"], "call": call, "output": out}))
            except Exception as e:  # noqa: BLE001 — 工具失败/被拒是给模型的反馈,不是整轮崩溃
                out, err = f"{type(e).__name__}: {e}", True
            log.append(call.user, "session.tool_result", {"name": c["name"], "output": out[:4000], "is_error": err},
                       session=session, origin=call.origin)
            results.append({"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err})
        msgs.append({"role": "user", "content": results})
    return {"text": (text + "\n\n" if text else "") + f"(已达到 {max_steps} 步上限,先停在这里。)",
            "sources": env.sources, "edits": env.edits, "steps": max_steps}


# --- 子 agent(对齐 dsh subagent seam / Claude Code Task 工具)---
MAX_DEPTH = 1            # 子 agent 不能再派子 agent
SUB_STEPS = 6
SUB_TOOLS = {"search_kb", "read_doc"}   # ponytail: 子 agent 只做只读调研;需要并行改文档时再开放 edit_doc

SUB_SYSTEM = """\
你是被派出去做一项调研子任务的助手,只能检索和阅读知识库,不能修改。
完成后只交回一份简洁的报告:结论、依据(用 [来源 N] 标注)、没找到的部分。父任务只看得到这份报告。
"""


@tool("delegate", "把一个独立的调研子任务交给子 agent:它在全新的上下文里自己检索、读文档,只把结论报告交回。"
                  "适合需要翻很多文档、又不想让中间过程挤占当前上下文的问题;一次只交一个明确的子任务。",
      {"task": {"type": "string", "description": "子任务说明:要查清什么、交回什么"}})
def _delegate(env: Env, task: str) -> str:
    """全新会话(不继承父对话)、同一份出处表(编号全局一致)、身份与角色原样继承且不可放大、只读工具、步数更少。
    父日志里只有这次 tool_call / tool_result;子过程在自己的会话文件里,带 parent 关联。"""
    parent = K.CALL_CTX.get()
    sub = f"{parent.session or 'ops'}.sub-{len(env.sources)}-{abs(hash(task)) % 10 ** 6}"
    log = sessionlog.JsonlSessionLog(env.workspace.root)
    log.append(parent.user, "session.subagent_start", {"task": task, "parent": parent.session}, session=sub, origin=parent.origin)
    tok = K.CALL_CTX.set(K.CallCtx(user=parent.user, role=parent.role, origin=parent.origin,
                                   session=sub, doc=parent.doc, depth=parent.depth + 1))
    try:
        r = run(env.workspace, SUB_SYSTEM, [{"role": "user", "content": task}], purpose="ask", session=sub,
                env=env, max_steps=SUB_STEPS, only=SUB_TOOLS)
    finally:
        K.CALL_CTX.reset(tok)
    log.append(parent.user, "session.subagent_end", {"steps": r["steps"]}, session=sub, origin=parent.origin)
    return r["text"] or "(子 agent 没有给出结论)"


def register(kernel: K.Kernel) -> None:
    kernel.provide("tools", TOOLS)
    kernel.on("tool.pre", tool_permission_hook, priority=0)
