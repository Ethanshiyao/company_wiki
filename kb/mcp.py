"""MCP 端点的协议部分(Streamable HTTP,无状态)。

让 Claude Code、Claude 桌面版、Cursor 这类 agent 在自己的对话框里查询和修改知识库。
只实现「工具」需要的最小子集:initialize / ping / tools/list / tools/call。每个 POST 回一条 JSON,
不开 SSE 流、不建会话 —— 认证和权限每次请求都按 API 密钥重新判。工具本身在 app.py 里,复用网页接口的同一套函数。
"""

from __future__ import annotations

import re
import traceback
from typing import Callable, NamedTuple

from . import __version__, permissions

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")     # 客户端要的版本在这里就照用,否则给我们最新的
INSTRUCTIONS = ("公司知识库。提问优先用 ask_kb(AI 查完库再回答,带出处);只想找文档用 search_kb,再用 read_doc 读全文。"
                "纠正或补充某张表、某个字段、某个接口的含义用 save_note;「系统/」下的文档是自动生成的,不要用 save_doc 覆盖。")


class Tool(NamedTuple):
    name: str
    description: str
    props: dict
    required: list[str]
    min_role: str                      # viewer 只读;trainer 才能改
    fn: Callable[[dict], str]


def anon(text: str) -> str:
    """工具结果会进入对方 agent 背后的模型:去掉知识条目上的记录人账号(公司邮箱),只留编号和日期。"""
    return re.sub(r"(条目 #\d+) · [^·\n]+ · (\d{4}-\d\d-\d\d)", r"\1 · \2", text)


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg, tools: list[Tool], role: str) -> dict | None:
    """处理一条 JSON-RPC 消息,返回要回给客户端的那条;通知(没有 id)返回 None。"""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "不是合法的 JSON-RPC 2.0 请求")
    if "id" not in msg:
        return None
    mid, method, params = msg["id"], msg["method"], msg.get("params") or {}
    mine = [t for t in tools if permissions.at_least(role, t.min_role)]     # 看不到 = 用不了
    if method == "initialize":
        want = params.get("protocolVersion")
        result = {"protocolVersion": want if want in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "company-wiki", "title": "企业知识库", "version": __version__}, "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": t.name, "description": t.description,
                             "inputSchema": {"type": "object", "properties": t.props, "required": t.required},
                             "annotations": {"readOnlyHint": t.min_role == "viewer"}} for t in mine]}
    elif method == "tools/call":
        t = next((t for t in mine if t.name == params.get("name")), None)
        if not t:
            return _err(mid, -32602, f"没有这个工具,或你的角色不能用: {params.get('name')}")
        args = params.get("arguments") or {}
        missing = [k for k in t.required if args.get(k) in (None, "")]
        try:
            if missing:
                raise ValueError("缺少参数: " + "、".join(missing))
            text, bad = t.fn(args), False
        except Exception as e:  # noqa: BLE001 — 工具执行出错按协议放进结果里(isError),让对面的模型看到原因后自己改正
            known = hasattr(e, "detail") or isinstance(e, (ValueError, LookupError, OSError)) and not getattr(e, "errno", None)
            if not known:               # 意外错误(数据库连不上等)的原文可能带主机名、账号,只记在服务器日志里
                traceback.print_exc()
            text, bad = (str(getattr(e, "detail", None) or e) or type(e).__name__) if known else "服务器内部错误,请稍后再试或联系管理员", True
        result = {"content": [{"type": "text", "text": text}], "isError": bad}
    else:
        return _err(mid, -32601, f"不支持的方法: {method}")
    return {"jsonrpc": "2.0", "id": mid, "result": result}
