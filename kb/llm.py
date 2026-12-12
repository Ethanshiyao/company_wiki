"""LLM 入口的薄 shim:签名与原来一致,内部一律走统一管线(kb.pipeline.LLMPipeline)。

真正的 SDK 代码在 kb/providers/model_anthropic.py(全仓库唯一 import anthropic 的文件)。
命令层照旧调 llm.complete / chat / complete_json / complete_blocks;多出的 purpose / session / doc
只是给管线做权限判定与会话日志归档用。无 SDK / 无 key 时抛 LLMUnavailable,命令层据此降级。
"""

from __future__ import annotations

from typing import Any

from . import kernel
from .pipeline import LLMRequest
from .providers.model_anthropic import LLMUnavailable  # noqa: F401  (对外保留)


def available() -> bool:
    return kernel.current().get("model").available()


def check() -> dict:
    return kernel.current().get("model").check()


def _run(verb, system, payload, effort, max_tokens, purpose, session, doc):
    return kernel.current().get("llm").execute(LLMRequest(
        purpose=purpose, verb=verb, system=system, payload=payload,
        effort=effort, max_tokens=max_tokens, session=session, doc=doc))


def complete(system: str, user: str, *, effort: str = "high", max_tokens: int = 32000,
             purpose: str = "unspecified", session: str | None = None, doc: str | None = None) -> str:
    return _run("complete", system, {"prompt": user}, effort, max_tokens, purpose, session, doc)


def complete_blocks(system: str, content: list, *, effort: str = "high", max_tokens: int = 32000,
                    purpose: str = "unspecified", session: str | None = None, doc: str | None = None) -> str:
    return _run("complete_blocks", system, {"content": content}, effort, max_tokens, purpose, session, doc)


def chat(system: str, messages: list[dict], *, effort: str = "medium", max_tokens: int = 8000, web: bool = False,
         purpose: str = "doc_chat", session: str | None = None, doc: str | None = None) -> dict:
    return _run("chat", system, {"messages": messages, "web": web}, effort, max_tokens, purpose, session, doc)


def tool_turn(system: str, messages: list, tools: list[dict], *, effort: str = "medium", max_tokens: int = 16000,
              purpose: str = "unspecified", session: str | None = None, doc: str | None = None) -> dict:
    """agent loop 的一轮:返回 {text, tool_calls:[{id,name,input}], content(原始内容块,回传用), stop_reason}。"""
    return _run("tools", system, {"messages": messages, "tools": tools}, effort, max_tokens, purpose, session, doc)


def complete_json(system: str, user: str, schema: dict[str, Any], *, effort: str = "high", max_tokens: int = 32000,
                  purpose: str = "unspecified", session: str | None = None, doc: str | None = None) -> Any:
    return _run("complete_json", system, {"prompt": user, "schema": schema}, effort, max_tokens, purpose, session, doc)
