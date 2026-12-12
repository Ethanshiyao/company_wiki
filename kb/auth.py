"""账号与会话:标准库 pbkdf2 存密码、hmac 签 cookie,零额外依赖。

账号在存储库 kb_users;cookie 签名密钥在 kb_settings('secret')(多台服务器共用),KB_SECRET 环境变量优先。
函数仍收工作区 root,由它找到存储库。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

from . import store

PBKDF2_ITERS = 200_000
SESSION_TTL = 7 * 24 * 3600  # 7 days


def _db(root: Path):
    return store.for_root(root)


# --- password hashing -------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS)
    return f"pbkdf2_sha256${PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt_hex, hash_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, AttributeError):
        return False


# --- user store -------------------------------------------------------------

def load_users(root: Path) -> dict:
    return {u: {"hash": h, "role": r} for u, h, r in _db(root).q("SELECT username, password_hash, role FROM kb_users")}


def add_user(root: Path, username: str, password: str, role: str = "viewer") -> None:
    """新建账号;同名已存在则重设密码和角色。"""
    db = _db(root)
    with db.tx():
        db.q("DELETE FROM kb_users WHERE username = ?", (username,))
        db.q("INSERT INTO kb_users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
             (username, hash_password(password), role, dt.datetime.now().replace(microsecond=0)))


def verify_login(root: Path, username: str, password: str) -> str | None:
    """Return the role on success, else None."""
    r = _db(root).one("SELECT password_hash, role FROM kb_users WHERE username = ?", (username,))
    return norm_role(r[1]) if r and verify_password(password, r[0]) else None


def norm_role(role: str | None) -> str:
    """三级角色 viewer / trainer / admin。存量 'member' = trainer(迁移不收紧);缺失/未知 = viewer。"""
    if role == "member":
        return "trainer"
    return role if role in ("viewer", "trainer", "admin") else "viewer"


def get_role(root: Path, username: str) -> str:
    """每次从库里读 → 改角色即时生效。不存在的用户按最低权限。"""
    r = _db(root).one("SELECT role FROM kb_users WHERE username = ?", (username,))
    return norm_role(r[0] if r else None)


def _admins(db) -> int:
    return db.one("SELECT COUNT(*) FROM kb_users WHERE role = 'admin'")[0]


def set_role(root: Path, username: str, role: str) -> None:
    if role not in ("viewer", "trainer", "admin"):
        raise ValueError(f"未知角色: {role}")
    db = _db(root)
    with db.tx():
        r = db.one("SELECT role FROM kb_users WHERE username = ?" + db.for_update(), (username,))
        if not r:
            raise FileNotFoundError(f"没有用户『{username}』")
        if r[0] == "admin" and role != "admin" and _admins(db) <= 1:
            raise ValueError("不能降级最后一个管理员")
        db.q("UPDATE kb_users SET role = ? WHERE username = ?", (role, username))


def delete_user(root: Path, username: str) -> None:
    db = _db(root)
    with db.tx():
        r = db.one("SELECT role FROM kb_users WHERE username = ?" + db.for_update(), (username,))
        if not r:
            raise FileNotFoundError(f"没有用户『{username}』")
        if r[0] == "admin" and _admins(db) <= 1:
            raise ValueError("不能删除最后一个管理员")
        db.q("DELETE FROM kb_users WHERE username = ?", (username,))


def has_users(root: Path) -> bool:
    return bool(_db(root).one("SELECT 1 FROM kb_users LIMIT 1"))


def user_exists(root: Path, username: str) -> bool:
    return bool(_db(root).one("SELECT 1 FROM kb_users WHERE username = ?", (username,)))


def ensure_default_admin(root: Path, username: str = "admin", password: str = "0086") -> None:
    """全新工作区:种入默认管理员(admin/0086)。已有任何用户则不动。
    省去"首次登录建管理员"的步骤 —— 部署即可用默认账号登录。"""
    if not has_users(root):
        add_user(root, username, password, role="admin")


# --- sessions (signed cookie) -----------------------------------------------

def _secret(root: Path) -> bytes:
    env = os.environ.get("KB_SECRET")
    if env:
        return env.encode("utf-8")
    db = _db(root)
    r = db.one("SELECT v FROM kb_settings WHERE k = 'secret'")
    if not r:
        with db.tx():
            if not db.one("SELECT 1 FROM kb_settings WHERE k = 'secret'"):
                db.q("INSERT INTO kb_settings (k, v) VALUES ('secret', ?)", (secrets.token_hex(32),))
        r = db.one("SELECT v FROM kb_settings WHERE k = 'secret'")
    return r[0].encode("utf-8")


def make_token(root: Path, username: str, ttl: int = SESSION_TTL) -> str:
    expiry = int(time.time()) + ttl
    payload = f"{username}.{expiry}"
    sig = hmac.new(_secret(root), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_token(root: Path, token: str) -> str | None:
    """Return the username if the token is valid and unexpired, else None."""
    try:
        username, expiry, sig = token.rsplit(".", 2)
    except (ValueError, AttributeError):
        return None
    payload = f"{username}.{expiry}"
    expected = hmac.new(_secret(root), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    if int(expiry) < time.time():
        return None
    return username
