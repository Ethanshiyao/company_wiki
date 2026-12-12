"""Minimal, dependency-free auth for the team deployment.

Real identity matters here: the whole governance model (owner, lazy approval,
署名溯源) only works if "who did this" is trustworthy rather than a self-typed
name. So we add username/password login + signed-cookie sessions.

No external crypto deps — stdlib pbkdf2 for password hashing, hmac for session
signing. Users live in <workspace>/.kb/users.yaml (gitignored); the signing
secret in <workspace>/.kb/secret.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

import yaml

PBKDF2_ITERS = 200_000
SESSION_TTL = 7 * 24 * 3600  # 7 days


def _kb_dir(root: Path) -> Path:
    d = root / ".kb"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _users_file(root: Path) -> Path:
    return _kb_dir(root) / "users.yaml"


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
    f = _users_file(root)
    if not f.exists():
        return {}
    data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    return data.get("users", {})


def save_users(root: Path, users: dict) -> None:
    _users_file(root).write_text(
        yaml.safe_dump({"users": users}, allow_unicode=True, sort_keys=True), encoding="utf-8"
    )


def add_user(root: Path, username: str, password: str, role: str = "viewer") -> None:
    users = load_users(root)
    users[username] = {"hash": hash_password(password), "role": role}
    save_users(root, users)


def verify_login(root: Path, username: str, password: str) -> str | None:
    """Return the role on success, else None."""
    u = load_users(root).get(username)
    if u and verify_password(password, u.get("hash", "")):
        return norm_role(u.get("role"))
    return None


def norm_role(role: str | None) -> str:
    """三级角色 viewer / trainer / admin。存量 'member' = trainer(迁移不收紧);缺失/未知 = viewer。"""
    if role == "member":
        return "trainer"
    return role if role in ("viewer", "trainer", "admin") else "viewer"


def get_role(root: Path, username: str) -> str:
    """每次从盘上读 → 改角色即时生效。不存在的用户按最低权限。"""
    return norm_role(load_users(root).get(username, {}).get("role"))


def set_role(root: Path, username: str, role: str) -> None:
    users = load_users(root)
    if username not in users:
        raise FileNotFoundError(f"没有用户『{username}』")
    if role not in ("viewer", "trainer", "admin"):
        raise ValueError(f"未知角色: {role}")
    if users[username].get("role") == "admin" and role != "admin" and \
            sum(1 for u in users.values() if u.get("role") == "admin") <= 1:
        raise ValueError("不能降级最后一个管理员")
    users[username]["role"] = role
    save_users(root, users)


def delete_user(root: Path, username: str) -> None:
    users = load_users(root)
    if username not in users:
        raise FileNotFoundError(f"没有用户『{username}』")
    if users[username].get("role") == "admin" and sum(1 for u in users.values() if u.get("role") == "admin") <= 1:
        raise ValueError("不能删除最后一个管理员")
    del users[username]
    save_users(root, users)


def has_users(root: Path) -> bool:
    return bool(load_users(root))


def user_exists(root: Path, username: str) -> bool:
    return username in load_users(root)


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
    f = _kb_dir(root) / "secret"
    if not f.exists():
        f.write_text(secrets.token_hex(32), encoding="utf-8")
        try:
            f.chmod(0o600)
        except OSError:
            pass
    return f.read_text(encoding="utf-8").strip().encode("utf-8")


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
