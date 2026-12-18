"""三级角色与权限表(服务名 `permissions`,DESIGN-v2 §5)。

viewer 只读 + 问答;trainer 可改知识(含对话修改);admin 另管账号与配置。
检查点在管线(web 的 current_user 依赖 / LLM 管线的 llm.pre),不在业务 handler。
路由未在表里定级 → 应用启动失败(默认拒)。
"""

from __future__ import annotations

from typing import NamedTuple

ROLES = ("viewer", "trainer", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}

# 无需登录的路由
PUBLIC = {("GET", "/"), ("GET", "/vendor/{name}"), ("GET", "/api/state"),
          ("POST", "/api/login"), ("POST", "/api/logout"), ("POST", "/api/register"), ("POST", "/api/register/code")}

_READ = ["/api/me", "/api/avatar", "/api/notes", "/api/keys", "/api/apidoc", "/api/tree", "/api/doc", "/api/diff", "/api/graph", "/api/search", "/api/version",
         "/api/attachment"]
_ASK = ["/api/ask", "/api/ask/inject", "/api/chat", "/api/chat/clear", "/api/upload", "/mcp"]          # POST,但只读知识(chat 的修改模式另由用途闸拦)
_WRITE = ["/api/note", "/api/note/status", "/api/note/confirm", "/api/gap/delete", "/api/link/delete", "/api/save", "/api/doc/new", "/api/doc/rename", "/api/doc/move", "/api/doc/delete",
          "/api/restore", "/api/restore_to", "/api/folder/new", "/api/folder/rename", "/api/folder/delete",
          "/api/attachment/upload", "/api/attachment/delete"]
_WRITE_GET = ["/api/deleted", "/api/notes/pending"]
_ADMIN_GET = ["/api/llm/check", "/api/users", "/api/config", "/api/datasources"]
_ADMIN_POST = ["/api/apikey", "/api/users", "/api/users/logout", "/api/users/delete", "/api/refresh"]

ROUTE_MIN_ROLE: dict[tuple[str, str], str] = {
    **{("GET", p): "viewer" for p in _READ},
    **{("POST", p): "viewer" for p in _ASK + ["/api/keys", "/api/keys/delete", "/api/avatar"]},   # 管自己的 API 密钥
    **{("POST", p): "trainer" for p in _WRITE},
    **{("GET", p): "trainer" for p in _WRITE_GET},
    **{("GET", p): "admin" for p in _ADMIN_GET},
    **{("POST", p): "admin" for p in _ADMIN_POST},
}

# LLM 侧第三道闸:viewer 只能触发只读用途的模型调用
VIEWER_PURPOSES = {"doc_chat", "ask", "compaction"}

CAPS = {"viewer": ["read", "ask"], "trainer": ["read", "ask", "write"],
        "admin": ["read", "ask", "write", "admin"]}


class Decision(NamedTuple):
    allow: bool
    reason: str | None = None


def norm(role: str | None) -> str:
    """存量 'member' = trainer(迁移不收紧权限);未知值按最低权限。"""
    if role == "member":
        return "trainer"
    return role if role in RANK else "viewer"


def at_least(role: str, need: str) -> bool:
    return RANK[norm(role)] >= RANK[need]


def check_route(role: str, method: str, path: str) -> Decision:
    need = ROUTE_MIN_ROLE.get((method, path))
    if need is None:
        return Decision(False, f"路由未定级: {method} {path}")
    if not at_least(role, need):
        label = {"trainer": "训练者", "admin": "管理员"}.get(need, need)
        return Decision(False, f"需要{label}权限")
    return Decision(True)


def check_purpose(role: str, purpose: str) -> Decision:
    if norm(role) == "viewer" and purpose not in VIEWER_PURPOSES:
        return Decision(False, f"使用者(viewer)不能触发『{purpose}』类模型调用")
    return Decision(True)


def caps(role: str) -> list[str]:
    return CAPS[norm(role)]


def register(kernel) -> None:
    import sys
    kernel.provide("permissions", sys.modules[__name__])
