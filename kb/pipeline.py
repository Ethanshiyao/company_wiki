"""统一 LLM 管线(服务名 `llm`,DESIGN-v2 §4)。前端对话框、直接调 API、CLI 全走这一个入口:

    读调用上下文(未设置即拒) → 断言未持写锁 → llm.pre(权限 → 脱敏) → 记请求
    → 模型适配器 → 记响应 / 失败补记错误 → llm.post

只把「必要上下文 + 用户输入」发给模型:请求方的 IP、cookie、账号等从不进入 prompt;
拼装好的文本再过一遍脱敏(IP / 邮箱 / 手机号 / 长数字账号 / 密钥)。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, replace

from . import kernel as K
from . import permissions, store


@dataclass
class LLMRequest:
    purpose: str      # 'doc_chat'|'ask'|'draft'|'compile'|'critic'|'deposit'|'extract'|'semantic_diff'|'insight'|...
    verb: str         # 'complete'|'complete_blocks'|'chat'|'complete_json'
    system: str
    payload: dict     # prompt / messages / content / schema / web,按 verb 取用
    effort: str = "high"
    max_tokens: int = 32000
    session: str | None = None
    doc: str | None = None
    # 没有 user/role 字段:身份一律从 CALL_CTX 读,防手工传参漏传/伪造。


# --- 脱敏 --------------------------------------------------------------------

_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
RULES: list[tuple[str, re.Pattern]] = [
    ("secret", re.compile(r"sk-ant-[A-Za-z0-9_\-]+")),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")),
    ("ip", re.compile(rf"(?<![\d.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\d.])")),
    ("ip", re.compile(r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{1,4}:){4,7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])")),
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    # 18 位身份证:地区码 + 合法出生日期 + 顺序码 + 校验位;雪花 ID 恰好长成这样的概率约万分之七
    ("id_card", re.compile(r"(?<![\dA-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![\dA-Za-z])")),
    # 长数字只在紧跟「卡号/账号」等字样时才算账号:订单号、雪花 ID 这类业务主键要原样留给模型
    ("account", re.compile(r"((?:卡号|账号|帐号|银行卡|\b(?:card|account|acct))[^\d\n]{0,6})\d{12,19}(?!\d)", re.I)),
    ("token", re.compile(r"(?<![A-Za-z0-9_\-])(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])")),
]
_KB_LOCAL = re.compile(r"\b([\w.\-]+)@kb\.local\b")   # 署名例外:保留用户名(溯源是产品核心),只剥内部域


def _secret_literals() -> list[str]:
    """已知密钥的实际值:字面精确剔除(正则兜形状,字面匹配兜已知值)。"""
    vals = [os.environ.get(n, "") for n in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "KB_SECRET", "KB_API_TOKEN", "DB_PASSWORD")]
    k = K.current()
    if k.has("model"):
        vals.append(k.get("model")._api_key())
    root = getattr(k.cfg, "workspace", None)
    if root:
        try:
            r = store.for_root(root).one("SELECT v FROM kb_settings WHERE k = 'secret'")
            vals.append(r[0] if r else "")
        except Exception:  # noqa: BLE001 —— 还没建表时不阻塞模型调用
            pass
    return [v for v in vals if len(v) >= 8]


def redact(text: str, hits: dict | None = None, secrets: list[str] | None = None) -> str:
    """返回脱敏后的文本;hits 累计各类命中次数。确定性、可测试、可审计(不用 NER/LLM 判别)。"""
    hits = hits if hits is not None else {}
    for s in (secrets if secrets is not None else _secret_literals()):
        if s in text:
            hits["secret"] = hits.get("secret", 0) + text.count(s)
            text = text.replace(s, "[REDACTED:secret]")
    text = _KB_LOCAL.sub(r"\1", text)
    for kind, pat in RULES:
        text, n = pat.subn((r"\1" if pat.groups else "") + f"[REDACTED:{kind}]", text)
        if n:
            hits[kind] = hits.get(kind, 0) + n
    return text


def _walk(obj, fn):
    """对 payload 里所有文本做 fn;图片等二进制块原样保留。"""
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk(x, fn) for x in obj]
    if isinstance(obj, dict):
        if obj.get("type") == "image":
            return obj
        return {k: (_walk(v, fn) if k in ("prompt", "messages", "content", "text") else v) for k, v in obj.items()}
    return obj


def redaction_hook(ctx: K.Ctx) -> None:
    req: LLMRequest = ctx.data["req"]
    hits: dict = {}
    secrets = _secret_literals()
    fn = lambda s: redact(s, hits, secrets)   # noqa: E731
    red = replace(req, system=fn(req.system), payload=_walk(req.payload, fn))
    ctx.data["redaction_hits"] = hits
    if getattr(K.current().cfg, "redaction_enforce", False):
        ctx.data["req"] = red                 # dry-run 时只记命中、不改发送内容(先审计一周误伤)


def permission_hook(ctx: K.Ctx) -> None:
    d = permissions.check_purpose(ctx.data["call"].role, ctx.data["req"].purpose)
    if not d.allow:
        raise K.Denied(d.reason)


# --- 管线 --------------------------------------------------------------------

def _loggable(obj):
    """日志里的 payload:图片块只留指纹(否则一张图几 MB 进日志)。"""
    if isinstance(obj, list):
        return [_loggable(x) for x in obj]
    if isinstance(obj, dict):
        if obj.get("type") == "image":
            data = str((obj.get("source") or {}).get("data", ""))
            return {"type": "image", "sha1": hashlib.sha1(data.encode()).hexdigest(), "b64_chars": len(data)}
        return {k: _loggable(v) for k, v in obj.items()}
    return obj


class LLMPipeline:
    def __init__(self, kernel: K.Kernel) -> None:
        self.kernel = kernel

    def execute(self, req: LLMRequest):
        try:
            call = K.CALL_CTX.get()
        except LookupError:
            raise RuntimeError("LLM 调用缺少调用上下文(CALL_CTX 未设置):不允许匿名的模型调用") from None
        if store.WRITE_LOCK._is_owned():      # 「LLM 在锁外」的结构保证:慢模型绝不冻住全员保存
            raise RuntimeError("LLM 调用禁止在写锁内(先算 LLM,再进写事务)")
        k = self.kernel
        ctx = k.emit("llm.pre", K.Ctx("llm.pre", {"req": req, "call": call}))
        req = ctx.data["req"]
        log, session = k.get("sessionlog"), req.session or call.session or "ops"
        meta = {"purpose": req.purpose, "verb": req.verb, "doc": req.doc or call.doc}
        log.append(call.user, "session.model_request",
                   {**meta, "system": req.system, "payload": _loggable(req.payload),
                    "redaction_hits": ctx.data.get("redaction_hits", {}),
                    "redaction_enforced": bool(getattr(k.cfg, "redaction_enforce", False))},
                   session=session, origin=call.origin)
        m, p, kw = k.get("model"), req.payload, {"effort": req.effort, "max_tokens": req.max_tokens}
        try:
            if req.verb == "complete":
                result = m.complete(req.system, p["prompt"], **kw)
            elif req.verb == "complete_blocks":
                result = m.complete_blocks(req.system, p["content"], **kw)
            elif req.verb == "chat":
                result = m.chat(req.system, p["messages"], web=bool(p.get("web")), **kw)
            elif req.verb == "tools":
                result = m.tool_turn(req.system, p["messages"], p["tools"], **kw)
            elif req.verb == "complete_json":
                result = m.complete_json(req.system, p["prompt"], p["schema"], **kw)
            else:
                raise ValueError(f"未知 verb: {req.verb}")
        except Exception as e:                # 失败补记:日志永远成对(请求 ↔ 响应/错误)
            log.append(call.user, "session.model_error", {**meta, "error": f"{type(e).__name__}: {e}"},
                       session=session, origin=call.origin)
            raise
        log.append(call.user, "session.model_response", {**meta, "result": result},
                   session=session, origin=call.origin)
        k.emit("llm.post", K.Ctx("llm.post", {"req": req, "call": call, "result": result}))
        return result


def register(kernel: K.Kernel) -> None:
    kernel.provide("llm", LLMPipeline(kernel))
    kernel.on("llm.pre", permission_hook, priority=0)
    kernel.on("llm.pre", redaction_hook, priority=10)
