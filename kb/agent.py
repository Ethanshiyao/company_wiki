"""Agent loop:模型 → 调工具 → 拿结果 → 继续推理,直到给出最终回答(借鉴 Claude Code / dsh 的工具管线)。

  * 每一轮模型调用都走统一 LLM 管线(权限 / 脱敏 / 会话日志),所以循环里没有管线外的模型调用。
  * 工具是注册表里的一等公民,各带最低角色:使用者(viewer)连"改文档"这个工具都看不到;
    即便模型硬调,tool.pre 事件上的权限钩子也会拒绝,并把拒绝作为工具结果还给模型(不中断循环)。
  * 每次工具调用与结果各记一行会话日志(session.tool_call / session.tool_result)。
  * 身份只从调用上下文(CALL_CTX)读,不接受参数传入。
"""

from __future__ import annotations

import base64
import threading
from dataclasses import dataclass, field
from typing import Callable

from . import apitool, attext, docs, llm, notes, permissions, sandbox, search, sessionlog, sqltool, uploads
from . import kernel as K
from . import workspace as ws

MAX_STEPS = 20           # 兜底防死循环;正常跑到模型不再调工具为止。部署可用 KB_MAX_STEPS 调
IMG_EXT = {e.lstrip(".") for e in uploads.IMAGE}
READ_LIMIT = 12000       # 单次读文档回给模型的字符上限


@dataclass
class Env:
    """一次 agent 运行的环境与产出。"""
    workspace: ws.Workspace
    user: str
    sources: list = field(default_factory=list)   # 检索命中,按 [来源 N] 的 N-1 下标
    edits: list = field(default_factory=list)     # 已落盘的修改 [{path, rev}]
    inbox: list = field(default_factory=list)     # 运行中用户追加的话(像 Claude Code 那样并入当前任务,不打断)
    uploads: dict = field(default_factory=dict)   # 这条消息带上来的文件 {文件名: 内容},训练模式下可存成附件
    closed: bool = False                          # 已给出最终回答:再追加的话由调用方当新问题处理


INBOX_LOCK = threading.Lock()
RUNS: dict[tuple[str, str], Env] = {}             # (用户, 运行 id) → 正在跑的首页问答,供 /api/ask/inject 找到它


def inject(user: str, run: str, text: str) -> bool:
    """把一句话追加进该用户正在跑的那次回答;已结束(或不存在)返回 False。"""
    with INBOX_LOCK:
        env = RUNS.get((user, run))
        if env is None or env.closed:
            return False
        env.inbox.append(text)
        return True


def _drain(env: Env, msgs: list) -> bool:
    """把收件箱里的话并到最后一条 user 消息后面;没有就什么都不做。"""
    with INBOX_LOCK:
        got, env.inbox[:] = list(env.inbox), []
    if not got:
        return False
    note = "\n\n".join(f"(用户在你处理期间补充:)\n{t}" for t in got) + "\n\n请把这些补充和原问题一起考虑,继续完成,不要丢掉之前的进展。"
    last = msgs[-1]
    if isinstance(last.get("content"), str):
        msgs[-1] = {**last, "content": last["content"] + "\n\n" + note}
    else:
        msgs[-1] = {**last, "content": list(last["content"]) + [{"type": "text", "text": note}]}
    K.stream({"t": "inject", "n": len(got)})
    return True


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    min_role: str
    fn: Callable[..., str]
    when: Callable[[], bool] | None = None    # 依赖的数据源没配置 → 不提供给模型


TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, props: dict, min_role: str = "viewer", when=None, required=None):
    def deco(fn):
        TOOLS[name] = Tool(name, description, {"type": "object", "properties": props,
                                               "required": required or list(props), "additionalProperties": False}, min_role, fn, when)
        return fn
    return deco


def add_sources(env: Env, hits: list[dict]) -> str:
    """把检索命中并入本次运行的出处表(去重),返回给模型看的带编号文本。"""
    lines = []
    for h in hits:
        key = (h["path"], h.get("heading", ""))
        idx = next((i for i, s in enumerate(env.sources) if (s["path"], s.get("heading", "")) == key), None)
        if idx is None:
            env.sources.append(h); idx = len(env.sources) - 1
        lines.append(f"[来源 {idx + 1}] {h['title']} · {h.get('heading', '')} ({h['path']})\n{h.get('snippet', '')}")
    attached = notes.for_docs(env.workspace, [h["path"] for h in hits]) if hits else {}
    extra = [f"({p})\n" + "\n".join(notes.lines(ns, p)) for p, ns in sorted(attached.items())][:8]
    if extra:
        lines.append("<上面这些文档的人工补充(人确认过,优先于 AI 解读和字面意思)>\n" + "\n".join(extra))
    return "\n\n".join(lines) or "(没有检索到相关内容)"


@tool("search_kb", "在知识库全库检索与查询最相关的段落。返回带编号的片段,回答时用 [来源 N] 引用。",
      {"query": {"type": "string", "description": "检索关键词或问题"}})
def _search_kb(env: Env, query: str) -> str:
    return add_sources(env, search.search(env.workspace, query, k=5) or search.search(env.workspace, query, k=5, per_doc=True))


@tool("grep_kb", "按原文逐行查找(像 grep):订单号、错误码、接口路径、配置项、英文专有名词等需要精确匹配的内容用它;"
                 "按意思找用 search_kb。返回命中的文档、行号和那一行。",
      {"pattern": {"type": "string", "description": "要找的原文;regex=true 时是正则"},
       "regex": {"type": "boolean", "description": "按正则匹配,默认 false"},
       "ignore_case": {"type": "boolean", "description": "忽略大小写,默认 true"},
       "folder": {"type": "string", "description": "只在这个文件夹下找,可省略"}})
def _grep_kb(env: Env, pattern: str, regex: bool = False, ignore_case: bool = True, folder: str = "") -> str:
    r = search.grep(env.workspace, pattern, regex, ignore_case, folder)
    if not r["docs"]:
        return f"没有文档包含「{pattern}」。"
    parts = [f"{d['title']} ({d['path']}) 共 {d['total']} 处:\n" + "\n".join(f"  {i}: {ln}" for i, ln in d["lines"])
             for d in r["docs"]]
    return "\n".join(parts) + ("\n…(命中太多只列了一部分,缩小范围或加 folder)" if r["truncated"] else "")


@tool("read_doc", "读取一篇知识文档的完整正文(片段不够时用)。path 用检索结果里括号内的路径。结尾会列出这篇文档的附件。",
      {"path": {"type": "string"}})
def _read_doc(env: Env, path: str) -> str:
    d = docs.get(env.workspace, path)
    text = d["body"][:READ_LIMIT] + ("\n…(已截断)" if len(d["body"]) > READ_LIMIT else "")
    text += notes.section([n for n in d["notes"] if n["status"] in ("active", "review")], path)
    sug = [n for n in d["notes"] if n["status"] == "suggest"]
    if sug:
        text += "\n\n<待确认的 AI 建议(还没有人确认,不能当事实引用;同一件事不用再提交)>\n" + "\n".join(f"- #{n['id']} {n['body'][:200]}" for n in sug)
    if d["links"]:
        text += "\n\n<相关对象(改动这里可能影响它们)>\n" + "\n".join(
            f"- {x['title']} ({x['path']}) · {x['kind']}" + (f" · {x['why']}" if x["origin"] == "human" and x["why"] else "") for x in d["links"][:15])
    if d["attachments"]:
        text += "\n\n<附件(原始依据;用 read_attachment 读内容,图片会连画面一起给你)>\n" + "\n".join(
            f"- {a['name']}" + (f"({a['chars']} 字)" if a["chars"] else "") for a in d["attachments"])
    return f"# {d['title']}({path})\n\n{text}"


@tool("read_attachment", "读取文档附件(原始依据)的内容:PDF / Word / 网页 / 表格 / 压缩包 / 代码和文本给抽出的文字;"
                         "图片和扫描件给转写出的文字,图片还会把原图一起给你看。长附件分段读:用 offset 接着读。",
      {"path": {"type": "string", "description": "附件所属文档的路径"}, "name": {"type": "string", "description": "附件文件名"},
       "offset": {"type": "integer", "description": "从第几个字开始读,默认 0"}}, required=["path", "name"])
def _read_attachment(env: Env, path: str, name: str, offset: int = 0):
    a = attext.read(env.workspace, path, name)
    offset = max(0, int(offset or 0))
    rest = len(a["text"]) - offset - READ_LIMIT
    text = a["text"][offset:offset + READ_LIMIT] + (f"\n…(后面还有 {rest} 字,用 offset={offset + READ_LIMIT} 接着读)" if rest > 0 else "")
    text = text or f"(没有读出文字{':' + a['err'] if a['err'] else ''})"
    data = docs.attachment_path(env.workspace, path, a["name"]).read_bytes() if not offset and a["name"].rsplit(".", 1)[-1].lower() in IMG_EXT else b""
    mime = uploads._image_mime(data) if data and len(data) <= uploads.IMAGE_BYTES else None
    if not mime:
        return text
    return [{"type": "text", "text": f"<转写的文字>\n{text}\n</转写的文字>\n原图如下,以原图为准:"},
            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode()}}]


@tool("attach_upload", "把用户这次随消息上传的一个文件,原样保存为某篇文档的附件(原始依据)。用户让你保存/归档这个文件时使用;"
                       "挂到和内容最相关的那篇文档上,拿不准挂哪篇就先问。",
      {"name": {"type": "string", "description": "上传的文件名(和消息里列出的一致)"},
       "path": {"type": "string", "description": "要挂到的文档路径"}}, min_role="trainer")
def _attach_upload(env: Env, name: str, path: str) -> str:
    if name not in env.uploads:
        raise ValueError(f"这条消息里没有上传 {name};有的是: " + ("、".join(env.uploads) or "(无)"))
    docs.get(env.workspace, path)                 # 文档不存在就报错,不凭空建目录
    out = docs.attach(env.workspace, path, name, env.uploads[name])
    a = attext.index(env.workspace, path, out["name"], env.uploads[name])  # 解析成文字:进检索,以后别人问也读得到
    env.edits.append({"path": path, "rev": f"附件 {out['name']}"})
    return f"已把 {out['name']} 存为 {path} 的附件;" + (
        f"内容已解析成 {len(a['text'])} 字并进入检索,以后提问能查到。" if a["text"] else f"但没读出文字({a['err'] or '空文件'}),要点请另外写成文字。")


@tool("edit_doc", "修改一篇知识文档:把正文里原样存在且只出现一次的 old 替换成 new(新增=在 new 里保留 old 并接上新内容;"
                  "删除=new 为空串)。立即写入并提交。", {"path": {"type": "string"}, "old": {"type": "string"},
                                            "new": {"type": "string"}}, min_role="trainer")
def _edit_doc(env: Env, path: str, old: str, new: str) -> str:
    rev = docs.replace_once(env.workspace, path, old, new, env.user)[:8]
    env.edits.append({"path": path, "rev": rev})
    return f"已修改并提交 {path}" + (f"(版本 {rev})" if rev else "")


@tool("save_note", "记一条知识条目:对某张表、某个字段、某个接口的纠正或补充(含义、业务口径、注意事项)。一条只记一件事,"
                   "挂在它所说的对象上(可以同时挂几个);立即生效,所有人下次提问就会用到,也会让相关对象在刷新时重新解读。"
                   "对象上已经有说同一件事的旧条目时,用 replaces 取代它,不要重复新建。",
      {"targets": {"type": "array", "items": {"type": "string"},
                   "description": "对象的文档路径,如 系统/数据库/prd_cbs/t_order.md;针对字段写成 路径#字段名"},
       "text": {"type": "string", "description": "这条知识的内容,写清楚是哪个字段/接口、正确的意思是什么"},
       "replaces": {"type": "integer", "description": "被取代的旧条目编号(read_doc 里的「条目 #N」),没有就不填"}}, min_role="trainer")
def _save_note(env: Env, targets: list, text: str, replaces: int = 0) -> str:
    nid = notes.save(env.workspace, targets, text, env.user, replaces or None)
    env.edits.append({"path": str(targets[0]).split("#")[0], "rev": f"条目#{nid}"})
    return f"已记为条目 #{nid},挂在: " + ", ".join(map(str, targets)) + (f";旧条目 #{replaces} 已作废" if replaces else "")


@tool("void_note", "作废一条知识条目(它错了或不再适用)。保留历史,不再被使用。",
      {"id": {"type": "integer"}, "reason": {"type": "string"}}, min_role="trainer")
def _void_note(env: Env, id: int, reason: str = "") -> str:   # noqa: A002
    notes.set_status(env.workspace, int(id), "void", reason or f"{env.user} 作废", env.user)
    env.edits.append({"path": "", "rev": f"条目#{id}"})
    return f"条目 #{id} 已作废"


@tool("link_docs", "记下两个对象之间的关系(如:这个接口写的是那张表、这两张表是主从关系、这个流程调用那个接口)。"
                   "只在用户明确说了关系时使用;它会出现在星空图和「相关对象」里,结构变化时用来判断影响范围。",
      {"a": {"type": "string", "description": "文档路径"}, "b": {"type": "string", "description": "文档路径"},
       "kind": {"type": "string", "description": "关系,几个字:读写 / 调用 / 主从 / 同一流程 …"},
       "why": {"type": "string", "description": "依据,一句话"}}, min_role="trainer")
def _link_docs(env: Env, a: str, b: str, kind: str, why: str = "") -> str:
    notes.link(env.workspace, a, b, kind, why, env.user)
    env.edits.append({"path": a, "rev": "关联"})
    return f"已记下关系:{a} —{kind}— {b}"


@tool("set_system", "记下「系统/」下的某个接口来源或数据库属于哪个业务系统(如 tl_bms 属于 BMS)。只在用户明确说了归属时使用;"
                    "它决定星空图上的分组和业务文档放在 业务/<系统名>/ 下。",
      {"source": {"type": "string", "description": "接口来源或数据库的名字,如 tl_bms、prd_oversea_wms、API DOC"},
       "system": {"type": "string", "description": "业务系统名,如 BMS;已有的系统沿用原名"}}, min_role="trainer")
def _set_system(env: Env, source: str, system: str) -> str:
    key = docs._norm(source.strip().strip("/").split("/")[-1])
    hit = [d for d in docs.system_dirs(env.workspace) if docs._norm(d.split("/")[-1]) == key]
    if not hit:
        raise ValueError(f"「系统/」下没有叫 {source} 的接口来源或数据库。现有:" + "、".join(d.split("/")[-1] for d in docs.system_dirs(env.workspace)))
    docs.assign_systems(env.workspace, {d: system for d in hit})
    return f"已记下:{'、'.join(hit)} 属于 {system}"


@tool("flag_gap", "回答里只能给出「推断」、或最后只能说「没有查到」时,在回答前调用一次:把这个知识缺口报给训练者。"
                  "有推断就把推断和依据一起交上去,训练者确认后才会成为知识;发现人工补充和实时数据矛盾时也用它报告。"
                  "只记对象、主题和次数,不记用户的原话。",
      {"targets": {"type": "array", "items": {"type": "string"},
                   "description": "问题涉及的对象:文档路径,针对字段写成 路径#字段名;说的是两个对象的关系就都写上;没有对应的文档就给空数组"},
       "topic": {"type": "string", "description": "缺的是什么知识,几个字到十几个字,如「pay_status 各取值含义」。不要照抄用户原话,不写人名、单号"},
       "inference": {"type": "string", "description": "你的推断,一两句话写清楚结论;没有推断就留空"},
       "basis": {"type": "string", "description": "推断的依据和把握(查了什么、看到什么)"}}, required=["targets", "topic"])
def _flag_gap(env: Env, targets: list, topic: str, inference: str = "", basis: str = "") -> str:
    return notes.flag(env.workspace, targets, topic, inference, basis)


@tool("create_doc", "新建一篇知识文档并提交(文件夹不存在会自动建)。只在用户明确要求单独成篇时使用;"
                    "否则把内容写进现有文档(edit_doc),或先在回复里建议单独成篇、让用户决定。",
      {"folder": {"type": "string", "description": "所在文件夹,如 业务/CBS 或 业务/跨系统;根目录用空串"},
       "title": {"type": "string"}, "body": {"type": "string", "description": "Markdown 正文"}}, min_role="trainer")
def _create_doc(env: Env, folder: str, title: str, body: str) -> str:
    folder = folder.strip().strip("/")
    if folder.split("/")[0] == docs.SYS_ROOT:
        raise ValueError("「系统/」下是自动生成的文档,不在这里新建;业务知识放 业务/<系统名>/,对表、字段、接口的说明用 save_note")
    if folder:
        try:
            docs.folder_new(env.workspace, folder, env.user)
        except ValueError:      # 已存在
            pass
    rel = docs.create(env.workspace, folder, title, env.user, body=body)
    env.edits.append({"path": rel, "rev": ""})
    return f"已新建并提交 {rel}"


@tool("sql_query", "在业务数据库(MySQL,只读账号)上执行一条只读 SQL:SELECT / SHOW / DESCRIBE / EXPLAIN。"
                   "不清楚表结构时先在知识库搜「表 <表名>」或用 SHOW TABLES / DESCRIBE。最多返回 200 行,敏感列打码。"
                   "回答里要说明数据来自实时查询,并给出所用 SQL。",
      {"sql": {"type": "string"}}, when=sqltool.configured)
def _sql_query(env: Env, sql: str) -> str:
    return sqltool.query(sql)


@tool("api_find", "按关键词在各系统的 OpenAPI 规格里找接口(所有方法:GET/POST/PUT/DELETE…),返回方法、路径、说明和参数。"
                  "回答「有哪些功能/接口」时用它;其中只有 GET 能用 api_get 实际调用,其余只能看说明。",
      {"keyword": {"type": "string", "description": "空格分隔的关键词,如「订单 详情」;空串 = 列出全部"}},
      when=apitool.configured)
def _api_find(env: Env, keyword: str) -> str:
    return apitool.find(keyword)


@tool("api_get", "调用系统的只读 GET 接口(只限 OpenAPI 规格里声明过的),返回响应内容。路径参数直接写进 path。",
      {"path": {"type": "string", "description": "如 /orders/123"},
       "params": {"type": "object", "description": "查询参数;没有就传 {}"}}, when=apitool.can_call)
def _api_get(env: Env, path: str, params: dict) -> str:
    return apitool.get(path, params)


@tool("run_python", "统计分析:在隔离沙箱(无网络、无数据库连接、60 秒)里运行 Python 3,可用 pandas / numpy / scipy。"
                    "queries 里写要取数的只读 SQL,每条结果依次存为 /data/q1.csv、/data/q2.csv…(最多 10 万行,敏感列已打码),"
                    "代码里用 pandas.read_csv 读入;只返回 print 的内容,所以只打印结论和汇总表。",
      {"queries": {"type": "array", "items": {"type": "string"}, "description": "取数 SQL;不需要查库就传 []"},
       "code": {"type": "string", "description": "Python 代码"}}, when=sandbox.available)
def _run_python(env: Env, queries: list, code: str) -> str:
    return sandbox.run(code, queries)


def read_tools() -> set[str]:
    """只读运行(问答模式 / 星空问答 / 子 agent)可用的工具:所有人都能用的那些。要训练者身份的工具都是改知识的,查询模式一律不给。"""
    return {n for n, t in TOOLS.items() if t.min_role == "viewer"}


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
        doc: str | None = None, env: Env | None = None, max_steps: int | None = None,
        only: set[str] | None = None) -> dict:
    """turn → step 循环。only:把可用工具再收窄到这个集合(子 agent 用),永远不会超出角色允许的范围。"""
    call = K.CALL_CTX.get()                  # 未设置 → LookupError:不存在匿名的 agent 运行
    k, log = K.current(), sessionlog.SessionLog(workspace.root)
    env = env or Env(workspace, call.user)
    allowed = {n: t for n, t in TOOLS.items() if permissions.at_least(call.role, t.min_role)
               and (only is None or n in only) and not (n == "delegate" and call.depth >= MAX_DEPTH)
               and (t.when is None or t.when())}
    specs = [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in allowed.values()]
    budget = int(getattr(k.cfg, "context_budget", 150000))
    msgs, text, used = list(messages), "", 0
    max_steps = max_steps or int(getattr(K.current().cfg, "max_steps", MAX_STEPS) or MAX_STEPS)
    for step in range(1, max_steps + 1):
        K.stream({"t": "step", "n": step})   # 浏览器据此清掉上一步的过程文字
        _drain(env, msgs)
        r, msgs, used = _step(system, msgs, specs, purpose=purpose, session=session, doc=doc,
                              budget=budget, used=used, log=log, call=call)
        text = r.get("text", "")
        if not r.get("tool_calls"):
            with INBOX_LOCK:
                more = bool(env.inbox)
                env.closed = not more
            if not more:
                return {"text": text, "sources": env.sources, "edits": env.edits, "steps": step}
            msgs += [{"role": "assistant", "content": r["content"] or [{"type": "text", "text": text or "(处理中)"}]},
                     {"role": "user", "content": "(上面是你刚才的回答草稿。)"}]      # 回答写完时又收到补充:接着写,下一步开头并入
            continue
        msgs.append({"role": "assistant", "content": r["content"]})   # 原样回传(含思考块),不改不删
        results = []
        for c in r["tool_calls"]:
            log.append(call.user, "session.tool_call", {"name": c["name"], "input": c["input"], "doc": doc},
                       session=session, origin=call.origin)
            K.stream({"t": "tool", "name": c["name"]})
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
            seen = out if isinstance(out, str) else "".join(b.get("text", "") for b in out) + "(附原图)"   # 工具也可以回内容块(图片)
            log.append(call.user, "session.tool_result", {"name": c["name"], "output": seen[:4000], "is_error": err},
                       session=session, origin=call.origin)
            results.append({"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err})
        msgs.append({"role": "user", "content": results})
    with INBOX_LOCK:
        env.closed = True
    return {"text": (text + "\n\n" if text else "") + f"(已达到 {max_steps} 步上限,先停在这里。)",
            "sources": env.sources, "edits": env.edits, "steps": max_steps}


# --- 子 agent(对齐 dsh subagent seam / Claude Code Task 工具)---
MAX_DEPTH = 1            # 子 agent 不能再派子 agent
SUB_STEPS = 12
SUB_TOOLS = {"search_kb", "grep_kb", "read_doc", "read_attachment", "sql_query", "api_find", "api_get", "run_python"}
# ponytail: 子 agent 只做只读调研(查库/调接口/读文档);需要并行改文档时再开放写工具

SUB_SYSTEM = """\
你是被派出去做一项调研子任务的助手,能检索和阅读知识库、只读地查数据库、调系统接口、在沙箱里做统计分析,不能修改任何东西。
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
    log = sessionlog.SessionLog(env.workspace.root)
    log.append(parent.user, "session.subagent_start", {"task": task, "parent": parent.session}, session=sub, origin=parent.origin)
    tok = K.CALL_CTX.set(K.CallCtx(user=parent.user, role=parent.role, origin=parent.origin,
                                   session=sub, doc=parent.doc, depth=parent.depth + 1))
    quiet = K.STREAM.set(None)               # 子 agent 的过程文字不推给浏览器,父对话只看报告
    try:
        r = run(env.workspace, SUB_SYSTEM, [{"role": "user", "content": task}], purpose="ask", session=sub,
                env=env, max_steps=SUB_STEPS, only=SUB_TOOLS)
    finally:
        K.STREAM.reset(quiet)
        K.CALL_CTX.reset(tok)
    log.append(parent.user, "session.subagent_end", {"steps": r["steps"]}, session=sub, origin=parent.origin)
    return r["text"] or "(子 agent 没有给出结论)"


def register(kernel: K.Kernel) -> None:
    kernel.provide("tools", TOOLS)
    kernel.on("tool.pre", tool_permission_hook, priority=0)
