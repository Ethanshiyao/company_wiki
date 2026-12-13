"""Anthropic 模型适配器(服务名 `model`)—— 全仓库唯一 import anthropic 的文件。

= 原 kb/llm.py 的 SDK 代码整体搬入(DESIGN-v2 §2.2)。调用方一律走 kb.llm 薄 shim → LLMPipeline,
不直接用本类。无 SDK / 无 key 时抛 LLMUnavailable,命令层据此降级。
"""

from __future__ import annotations

import json
import os
from typing import Any

from .. import kernel as K


class LLMUnavailable(RuntimeError):
    """Raised when the Anthropic SDK or API key is not available."""


_EPHEMERAL = {"type": "ephemeral"}


def _cached_system(system: str) -> list:
    """提示词缓存断点 1:工具定义 + 系统提示词(缓存前缀顺序是 tools → system → messages),整轮 agent 循环都复用。"""
    return [{"type": "text", "text": system, "cache_control": _EPHEMERAL}]


def _cache_tail(messages: list) -> list:
    """断点 2:打在最后一条消息的最后一块上 —— agent 下一步只多出新的工具结果,前面整段都命中缓存。不改调用方的列表。"""
    if not messages:
        return messages
    last = dict(messages[-1])
    c = last.get("content")
    if isinstance(c, str):
        last["content"] = [{"type": "text", "text": c, "cache_control": _EPHEMERAL}]
    elif isinstance(c, list) and c and isinstance(c[-1], dict):
        last["content"] = c[:-1] + [{**c[-1], "cache_control": _EPHEMERAL}]
    return messages[:-1] + [last]


def _llm_error(model: str, e: Exception) -> RuntimeError:
    m = str(e).lower()
    if "prompt is too long" in m or "context window" in m or "context length" in m:   # 归一化在适配器做,上层不解析厂商措辞
        return K.ContextOverflow(f"上下文超出模型窗口(model={model}): {e}")
    if "authentication" in m or "401" in m or "x-api-key" in m:
        hint = "→ API key 无效:确认 ANTHROPIC_API_KEY 正确、未过期/吊销,且没被 shell 里旧的环境变量覆盖(可用 GET /v1/models 验证)。"
    else:
        hint = "→ 若提示模型不存在/无权限,用 KB_MODEL 环境变量改成你账号支持的模型。"
    return RuntimeError(f"调用 Claude 失败(model={model}): {type(e).__name__}: {e} {hint}")


def _web_sources(msg) -> list[dict]:
    """从带 web_search 的回复里抽出联网来源(去重):web_search_tool_result 的结果 + text 块 citations。"""
    seen: set = set()
    out: list[dict] = []
    for b in msg.content:
        t = getattr(b, "type", None)
        if t == "web_search_tool_result":
            for r in (getattr(b, "content", None) or []):
                u = getattr(r, "url", None)
                if u and u not in seen:
                    seen.add(u); out.append({"url": u, "title": getattr(r, "title", None) or u})
        elif t == "text":
            for c in (getattr(b, "citations", None) or []):
                u = getattr(c, "url", None)
                if u and u not in seen:
                    seen.add(u); out.append({"url": u, "title": getattr(c, "title", None) or u})
    return out[:8]


class AnthropicAdapter:
    """key/model 可由配置 patch 层给定;为空则调用时读环境变量(部署零变化)。"""

    def __init__(self, api_key: str = "", model: str = "") -> None:
        self._key, self._model_name = api_key, model

    def _api_key(self) -> str:
        return self._key or os.environ.get("ANTHROPIC_API_KEY", "")

    def model(self) -> str:
        return os.environ.get("KB_MODEL") or self._model_name or "claude-sonnet-5-5"

    def available(self) -> bool:
        if not self._api_key():
            return False
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    def check(self) -> dict:
        """自检:服务端实际用的是哪把 key(打码)、是否有效、账号有哪些可用模型。
        用来排查 401(被旧环境变量覆盖 / key 写错)和模型不可用。"""
        key = self._api_key()
        out: dict = {"set": bool(key), "model": self.model()}
        if not key:
            return out
        out["preview"] = (key[:10] + "…" + key[-4:]) if len(key) > 16 else (key[:4] + "…")
        try:
            import anthropic
            client = anthropic.Anthropic(api_key=self._api_key())
            models = [m.id for m in client.models.list()]  # 迭代即自动翻页
            out["ok"] = True
            out["models"] = models[:12]
            out["model_ok"] = self.model() in models
        except Exception as e:  # noqa: BLE001
            out["ok"] = False
            out["error"] = f"{type(e).__name__}: {e}"
        return out

    def _client(self):
        if not self._api_key():
            raise LLMUnavailable(
                "ANTHROPIC_API_KEY is not set — LLM commands are disabled. "
                "阅读、编辑、检索不受影响。"
            )
        try:
            import anthropic
        except ImportError as e:
            raise LLMUnavailable(
                "the 'anthropic' package is not installed. Install with: "
                "pip install 'anthropic>=0.40'  (or: pip install -e '.[llm]')"
            ) from e
        return anthropic.Anthropic(api_key=self._api_key())

    def complete(self,
        system: str,
        user: str,
        *,
        effort: str = "high",
        max_tokens: int = 32000,
    ) -> str:
        """Return the model's text response. Adaptive thinking, streamed."""
        client = self._client()
        model = self.model()
        try:
            with client.messages.stream(
                model=model,
                max_tokens=max_tokens,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                system=system,
                messages=[{"role": "user", "content": user}],
            ) as stream:
                msg = stream.get_final_message()
        except Exception as e:  # noqa: BLE001 — surface a readable error to the UI
            raise _llm_error(model, e) from e
        return "".join(b.text for b in msg.content if b.type == "text").strip()

    def complete_blocks(self, system: str, content: list, *, effort: str = "high", max_tokens: int = 32000) -> str:
        """多模态 complete:content 是内容块列表(text / image 块),给"带图片的原始依据提取"用。
        Claude 原生支持图片输入;image 块格式见 Anthropic messages API。"""
        client = self._client()
        model = self.model()
        try:
            with client.messages.stream(
                model=model,
                max_tokens=max_tokens,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                system=system,
                messages=[{"role": "user", "content": content}],
            ) as stream:
                msg = stream.get_final_message()
        except Exception as e:  # noqa: BLE001
            raise _llm_error(model, e) from e
        return "".join(b.text for b in msg.content if b.type == "text").strip()

    def chat(self, system: str, messages: list[dict], *, effort: str = "medium", max_tokens: int = 8000, web: bool = False) -> dict:
        """多轮对话:messages 是 [{role,content}] 列表。web=True 时开启 Claude 联网搜索(模型自行决定是否搜)。
        返回 {text, web_sources}(web_sources 为本轮引用到的联网来源,无则空)。"""
        client = self._client()
        model = self.model()
        kwargs = dict(
            model=model, max_tokens=max_tokens, thinking={"type": "adaptive"},
            output_config={"effort": effort},
            # 文档上下文放进可缓存的 system 块:多轮对话里前缀命中缓存(~0.1x),省 token。
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
        )
        if web:
            kwargs["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}]
        try:
            with client.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
        except Exception as e:  # noqa: BLE001
            raise _llm_error(model, e) from e
        text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text").strip()
        return {"text": text, "web_sources": _web_sources(msg) if web else []}

    def tool_turn(self, system: str, messages: list, tools: list[dict], *, effort: str = "medium",
                  max_tokens: int = 16000) -> dict:
        """agent loop 的一轮(带工具)。content 是原始内容块:调用方须原样放回下一轮的 assistant 消息
        (自适应思考 + 工具调用时,思考块必须原封不动回传)。"""
        client = self._client()
        model = self.model()
        try:
            with client.messages.stream(
                model=model, max_tokens=max_tokens, thinking={"type": "adaptive"},
                output_config={"effort": effort}, system=_cached_system(system), messages=_cache_tail(messages), tools=tools,
            ) as stream:
                for ev in stream:             # 文字增量实时推给浏览器(思考块不推)
                    if ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                        K.stream({"t": "delta", "text": ev.delta.text})
                msg = stream.get_final_message()
        except Exception as e:  # noqa: BLE001
            raise _llm_error(model, e) from e
        return {
            "text": "".join(b.text for b in msg.content if getattr(b, "type", None) == "text").strip(),
            "tool_calls": [{"id": b.id, "name": b.name, "input": dict(b.input or {})}
                           for b in msg.content if getattr(b, "type", None) == "tool_use"],
            "content": list(msg.content), "stop_reason": msg.stop_reason,
            # 这次请求的真实占用(输入含缓存 + 输出)= 下一步上下文的大小,压缩压力据此判断
            "usage_tokens": sum(getattr(msg.usage, f, 0) or 0 for f in
                                ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")),
        }

    def complete_json(self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        effort: str = "high",
        max_tokens: int = 32000,
    ) -> Any:
        """Return structured JSON validated against `schema` (output_config.format)."""
        client = self._client()
        model = self.model()
        try:
            with client.messages.stream(
                model=model,
                max_tokens=max_tokens,
                thinking={"type": "adaptive"},
                output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
                system=system,
                messages=[{"role": "user", "content": user}],
            ) as stream:
                msg = stream.get_final_message()
        except Exception as e:  # noqa: BLE001
            raise _llm_error(model, e) from e
        text = next((b.text for b in msg.content if b.type == "text"), "")
        return json.loads(text)


def register(kernel) -> None:
    cfg = kernel.cfg
    kernel.provide("model", AnthropicAdapter(getattr(cfg, "api_key", ""), getattr(cfg, "model", "")))
