"""按用户 append-only 的会话日志(服务名 `sessionlog`)。

「模型可见即已记录」:每次模型请求/响应/错误都是一行;对话历史是日志的投影,不另存一份。
存在存储库 kb_session_events(按 用户+会话 建索引)。已写的行永不改写;清空对话也是一行事件(session.cleared)。
"""

from __future__ import annotations

import datetime as _dt
import json
import uuid
from pathlib import Path
from typing import Iterator

from . import store

KEEP_TAIL = 16        # 压缩后保留的最近消息条数


def _dump(data) -> str:
    # default:SDK 内容块(agent loop 原样回传的 assistant content)落成 dict
    return json.dumps(data, ensure_ascii=False,
                      default=lambda o: o.model_dump(exclude_none=True) if hasattr(o, "model_dump") else str(o))


class SessionLog:
    def __init__(self, root: Path | None) -> None:
        self.root = root

    @property
    def db(self):
        if self.root is None:
            raise RuntimeError("会话日志未绑定工作区(内核启动时没有 workspace)")
        return store.for_root(self.root)

    def append(self, user: str, type: str, data: dict, *, session: str, origin: str = "") -> str:
        eid = uuid.uuid4().hex
        self.db.q("INSERT INTO kb_session_events (eid, username, session, ts, type, origin, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (eid, user, session, _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), type, origin, _dump(data)))
        return eid

    def exists(self, user: str, session: str) -> bool:
        return bool(self.db.one("SELECT 1 FROM kb_session_events WHERE username = ? AND session = ? LIMIT 1", (user, session)))

    def iter(self, user: str, session: str) -> Iterator[dict]:
        for eid, ts, t, origin, data in self.db.q(
                "SELECT eid, ts, type, origin, data FROM kb_session_events WHERE username = ? AND session = ? ORDER BY id",
                (user, session)):
            yield {"id": eid, "ts": ts, "session": session, "type": t, "user": user, "origin": origin, "data": json.loads(data)}

    def sessions(self, user: str, prefix: str = "") -> list[str]:
        return [r[0] for r in self.db.q("SELECT DISTINCT session FROM kb_session_events WHERE username = ?", (user,))
                if r[0].startswith(prefix)]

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
                out.append({"role": "assistant", "content": d.get("content", ""), "sources": d.get("sources") or [],
                            **({"edited": d["edited"]} if d.get("edited") else {})})
        return out

    def derive_messages(self, user: str, session: str) -> list[dict]:
        """喂模型的投影:只留干净的 role/content(sources 等是 UI 用的,不喂模型)。"""
        return [{"role": m["role"], "content": m["content"]} for m in self.messages(user, session) if m.get("content")]

    def summaries(self, user: str, limit: int = 3) -> list[str]:
        """该用户各会话最近一次压缩摘要 —— 用户级记忆的只读投影,不另设存储。"""
        last: dict[str, tuple[str, str] | None] = {}
        for sess, ts, t, data in self.db.q(
                "SELECT session, ts, type, data FROM kb_session_events WHERE username = ? "
                "AND type IN ('session.compaction', 'session.cleared') ORDER BY id", (user,)):
            d = json.loads(data)
            if t == "session.cleared":
                last[sess] = None
            elif d.get("summary"):
                last[sess] = (ts, d["summary"])
        return [s for _, s in sorted((v for v in last.values() if v), reverse=True)[:limit]]


def register(kernel) -> None:
    kernel.provide("sessionlog", SessionLog(getattr(kernel.cfg, "workspace", None)))
