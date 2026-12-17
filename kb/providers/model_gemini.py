"""Gemini 备用模型 + 主备切换(服务名仍是 `model`,包住 Anthropic 适配器)。

主模型(Claude)调用失败(网络、5xx、限流、key 失效、模型不可用)时,同一请求改用 Gemini 继续,
并且本次请求剩下的调用都留在 Gemini 上:两家的工具调用历史格式不同(Claude 要回传思考块,
Gemini 3+ 要回传 thoughtSignature),中途来回切会被任一方拒绝。上下文超限不切,交给压缩处理。
走 REST(标准库 urllib),不加依赖。
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import urllib.error
import urllib.request

from .. import kernel as K
from .model_anthropic import LLMUnavailable

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
TIMEOUT_S = 300
_ON_FALLBACK: contextvars.ContextVar[bool] = contextvars.ContextVar("kb_on_fallback", default=False)  # 每个请求一份
log = logging.getLogger("kb.model")


def _g(b, k):
    return b.get(k) if isinstance(b, dict) else getattr(b, k, None)


def _to_contents(messages: list) -> list[dict]:
    """Anthropic 格式的 messages(内容块可能是 dict 或 SDK 对象)→ Gemini contents。"""
    names, out = {}, []
    for m in messages:
        role = "model" if m["role"] == "assistant" else "user"
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        parts = []
        for b in blocks:
            t = _g(b, "type")
            if t == "text" and _g(b, "text"):
                parts.append({"text": _g(b, "text")})
            elif t == "tool_use":
                names[_g(b, "id")] = _g(b, "name")
                p = {"functionCall": {"name": _g(b, "name"), "args": dict(_g(b, "input") or {})}}
                if _g(b, "_gsig"):
                    p["thoughtSignature"] = _g(b, "_gsig")
                parts.append(p)
            elif t == "tool_result":
                c = _g(b, "content")
                text = c if isinstance(c, str) else "".join(_g(x, "text") or "" for x in (c or []))
                parts.append({"functionResponse": {"name": names.get(_g(b, "tool_use_id"), "tool"),
                                                   "response": {"error" if _g(b, "is_error") else "content": text}}})
            elif t in ("image", "document") and _g(_g(b, "source"), "type") == "base64":     # 图片 / PDF
                s = _g(b, "source")
                parts.append({"inlineData": {"mimeType": _g(s, "media_type"), "data": _g(s, "data")}})
            # thinking / redacted_thinking:Claude 专用,丢掉
        if parts:
            if out and out[-1]["role"] == role:
                out[-1]["parts"] += parts
            else:
                out.append({"role": role, "parts": parts})
    return out


class GeminiAdapter:
    def __init__(self, model: str) -> None:
        self._model = model

    def _api_key(self) -> str:
        return os.environ.get("GEMINI_API_KEY", "")

    def model(self) -> str:
        return os.environ.get("KB_FALLBACK_MODEL") or self._model

    def available(self) -> bool:
        return bool(self._api_key() and self.model())

    def _gen(self, system: str, contents: list, *, max_tokens: int, tools: list | None = None,
             schema: dict | None = None) -> dict:
        if not self.available():
            raise LLMUnavailable("GEMINI_API_KEY 或备用模型未设置")
        body: dict = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t["name"], "description": t.get("description", ""), "parametersJsonSchema": t["input_schema"]}
                for t in tools]}]
        if schema:
            body["generationConfig"] |= {"responseMimeType": "application/json", "responseJsonSchema": schema}
        req = urllib.request.Request(API.format(model=self.model()), data=json.dumps(body).encode(),
                                     headers={"content-type": "application/json", "x-goog-api-key": self._api_key()})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
                j = json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:500]
            if "token" in msg.lower() and ("exceed" in msg.lower() or "too long" in msg.lower()):
                raise K.ContextOverflow(f"上下文超出模型窗口(model={self.model()}): {msg}") from e
            raise RuntimeError(f"调用 Gemini 失败(model={self.model()}): HTTP {e.code} {msg}") from e
        except OSError as e:
            raise RuntimeError(f"调用 Gemini 失败(model={self.model()}): {type(e).__name__}: {e}") from e
        cand = (j.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or []
        return {"parts": parts, "finish": cand.get("finishReason"),
                "tokens": (j.get("usageMetadata") or {}).get("totalTokenCount", 0),
                "text": "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()}

    def complete(self, system, user, *, effort="high", max_tokens=32000):
        return self._gen(system, [{"role": "user", "parts": [{"text": user}]}], max_tokens=max_tokens)["text"]

    def complete_blocks(self, system, content, *, effort="high", max_tokens=32000):
        return self._gen(system, _to_contents([{"role": "user", "content": content}]), max_tokens=max_tokens)["text"]

    def chat(self, system, messages, *, effort="medium", max_tokens=8000, web=False):
        return {"text": self._gen(system, _to_contents(messages), max_tokens=max_tokens)["text"], "web_sources": []}

    def complete_json(self, system, user, schema, *, effort="high", max_tokens=32000):
        return json.loads(self._gen(system, [{"role": "user", "parts": [{"text": user}]}],
                                    max_tokens=max_tokens, schema=schema)["text"])

    def tool_turn(self, system, messages, tools, *, effort="medium", max_tokens=16000):
        r = self._gen(system, _to_contents(messages), max_tokens=max_tokens, tools=tools)
        if r["text"]:
            K.stream({"t": "delta", "text": r["text"]})   # ponytail: 备用模型不流式,整段一次推;要逐字时改用 streamGenerateContent
        content, calls = [], []
        for i, p in enumerate(r["parts"]):
            if p.get("functionCall"):
                fc = p["functionCall"]
                c = {"id": fc.get("id") or f"g{i}", "name": fc["name"], "input": fc.get("args") or {}}
                calls.append(c)
                content.append({"type": "tool_use", **c, **({"_gsig": p["thoughtSignature"]} if p.get("thoughtSignature") else {})})
            elif p.get("text") and not p.get("thought"):
                content.append({"type": "text", "text": p["text"]})
        return {"text": r["text"], "tool_calls": calls, "content": content, "model": self.model(),
                "stop_reason": "tool_use" if calls else ("max_tokens" if r["finish"] == "MAX_TOKENS" else "end_turn"),
                "usage_tokens": r["tokens"]}


class FallbackModel:
    """主模型优先;失败(上下文超限除外)就切备用,且本次请求后续调用都用备用。"""

    def __init__(self, primary, backup: GeminiAdapter) -> None:
        self.primary, self.backup = primary, backup

    def _api_key(self) -> str:
        return self.primary._api_key()

    def model(self) -> str:
        return self.backup.model() if _ON_FALLBACK.get() else self.primary.model()

    def available(self) -> bool:
        return self.primary.available() or self.backup.available()

    def check(self) -> dict:
        out = self.primary.check()
        out["fallback"] = {"model": self.backup.model(), "set": self.backup.available()}
        return out

    def _call(self, verb: str, *a, **kw):
        if _ON_FALLBACK.get() or not self.primary.available():
            return getattr(self.backup, verb)(*a, **kw)
        try:
            return getattr(self.primary, verb)(*a, **kw)
        except K.ContextOverflow:
            raise
        except (RuntimeError, LLMUnavailable) as e:
            if not self.backup.available():
                raise
            log.warning("主模型 %s 失败,本次请求改用备用 %s:%s", self.primary.model(), self.backup.model(), e)
            _ON_FALLBACK.set(True)
            return getattr(self.backup, verb)(*a, **kw)

    def complete(self, *a, **kw):
        return self._call("complete", *a, **kw)

    def complete_blocks(self, *a, **kw):
        return self._call("complete_blocks", *a, **kw)

    def chat(self, *a, **kw):
        return self._call("chat", *a, **kw)

    def tool_turn(self, *a, **kw):
        return self._call("tool_turn", *a, **kw)

    def complete_json(self, *a, **kw):
        return self._call("complete_json", *a, **kw)


def register(kernel) -> None:
    fb = getattr(kernel.cfg, "fallback_model", "")
    if fb:
        kernel.provide("model", FallbackModel(kernel.get("model"), GeminiAdapter(fb)), replace=True)
