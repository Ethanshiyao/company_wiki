"""按用户 append-only 的 JSONL 会话日志(服务名 `sessionlog`,DESIGN-v2 §6)。

「模型可见即已记录」:每次模型请求/响应/错误都是一行;对话历史是日志的投影,不另存一份。
布局 <ws>/.kb/sessions/<safe_user>/<session>.jsonl —— .kb/ 已被 gitignore,会话绝不进 git。
已写的行永不改写;清空对话也是一行事件(session.cleared)。写入永远在 GIT_LOCK 之外。
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import uuid
from pathlib import Path
from typing import Iterator

V = 1
KEEP_TAIL = 16        # 压缩后保留的最近消息条数


def safe_name(s: str) -> str:
    return re.sub(r"[^\w.-]", "_", s or "local")


class JsonlSessionLog:
    def __init__(self, root: Path | None) -> None:
        self.root = root

    def _file(self, user: str, session: str) -> Path:
        if self.root is None:
            raise RuntimeError("会话日志未绑定工作区(内核启动时没有 workspace)")
        d = self.root / ".kb" / "sessions" / safe_name(user)
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            try:
                d.chmod(0o700)
            except OSError:
                pass
        return d / f"{safe_name(session)}.jsonl"

    def append(self, user: str, type: str, data: dict, *, session: str, origin: str = "") -> str:
        eid = uuid.uuid4().hex
        line = {"v": V, "id": eid, "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                "session": session, "type": type, "user": user, "origin": origin, "data": data}
        with open(self._file(user, session), "a", encoding="utf-8") as f:   # 单进程单 worker:单行 append 原子
            # default:SDK 内容块(agent loop 原样回传的 assistant content)落成 dict
            f.write(json.dumps(line, ensure_ascii=False,
                               default=lambda o: o.model_dump(exclude_none=True) if hasattr(o, "model_dump") else str(o)) + "\n")
        return eid

    def exists(self, user: str, session: str) -> bool:
        return self._file(user, session).exists()

    def iter(self, user: str, session: str) -> Iterator[dict]:
        f = self._file(user, session)
        if not f.exists():
            return
        with open(f, encoding="utf-8") as fh:
            for raw in fh:
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue          # 半行(崩溃时)跳过,不让一行坏数据毁掉整段历史

    def messages(self, user: str, session: str) -> list[dict]:
        """对话投影(给界面):user/assistant 消息,保留 matched/web 这类 UI 字段。
        session.cleared 之后重新计;session.compaction 用「摘要 + 其后的消息」替代之前全部。"""
        out: list[dict] = []
        for e in self.iter(user, session):
            t, d = e.get("type"), e.get("data") or {}
            if t == "session.cleared":
                out = []
            elif t == "session.imported":
                out.extend(m for m in d.get("messages", []) if m.get("content"))
            elif t == "session.compaction" and d.get("scope") != "agent":   # agent 运行内的压缩只影响那次运行
                out = [{"role": "user", "content": "(此前对话的摘要)\n" + d.get("summary", ""), "summary": True}] \
                    + out[-int(d.get("keep", KEEP_TAIL)):]
            elif t == "session.user_message":
                out.append({"role": "user", "content": d.get("content", "")})
            elif t == "session.assistant_message":
                out.append({"role": "assistant", "content": d.get("content", ""),
                            "matched": d.get("matched") or [], "web": d.get("web") or [],
                            **({"edited": d["edited"]} if d.get("edited") else {})})
        return out

    def derive_messages(self, user: str, session: str) -> list[dict]:
        """喂模型的投影:只留干净的 role/content(matched/web 是 UI 用的,不喂模型)。"""
        return [{"role": m["role"], "content": m["content"]} for m in self.messages(user, session) if m.get("content")]

    def summaries(self, user: str, limit: int = 3) -> list[str]:
        """该用户各会话最近一次压缩摘要 —— 用户级记忆的只读投影(§6.4),不另设存储。"""
        d = self.root / ".kb" / "sessions" / safe_name(user) if self.root else None
        if not d or not d.exists():
            return []
        found: list[tuple[str, str]] = []
        for f in d.glob("*.jsonl"):
            last = None
            for e in self.iter(user, f.stem):
                if e.get("type") == "session.compaction" and e["data"].get("summary"):
                    last = e
                elif e.get("type") == "session.cleared":
                    last = None
            if last:
                found.append((last.get("ts", ""), last["data"].get("summary", "")))
        return [s for _, s in sorted(found, reverse=True)[:limit] if s]


def register(kernel) -> None:
    kernel.provide("sessionlog", JsonlSessionLog(getattr(kernel.cfg, "workspace", None)))
