"""账号与会话:标准库 pbkdf2 存密码;会话存服务器端,零额外依赖。

账号在 kb_users。登录发一个随机令牌放 cookie,库里只存它的 sha256(kb_auth_sessions):
退出、删号、重设密码、管理员强制下线都能立即作废对应会话。没有签名密钥要保管。
自助注册走公司邮箱验证码(kb_email_codes)。函数仍收工作区 root,由它找到存储库。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
import secrets
import time
from pathlib import Path

from . import store

PBKDF2_ITERS = 200_000
SESSION_TTL = 30 * 24 * 3600  # 30 天
CODE_TTL, CODE_COOLDOWN, CODE_TRIES = 600, 60, 5   # 验证码 10 分钟有效、60 秒内不重发、最多试 5 次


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
        old = db.one("SELECT created_at FROM kb_users WHERE username = ?", (username,))     # 重设密码不改注册时间
        db.q("DELETE FROM kb_users WHERE username = ?", (username,))
        db.q("INSERT INTO kb_users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
             (username, hash_password(password), role, old[0] if old else dt.datetime.now().replace(microsecond=0)))
        db.q("DELETE FROM kb_auth_sessions WHERE username = ?", (username,))   # 重设密码 = 旧登录全部作废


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
        db.q("DELETE FROM kb_auth_sessions WHERE username = ?", (username,))
        db.q("DELETE FROM kb_api_keys WHERE username = ?", (username,))


def has_users(root: Path) -> bool:
    return bool(_db(root).one("SELECT 1 FROM kb_users LIMIT 1"))


def user_exists(root: Path, username: str) -> bool:
    return bool(_db(root).one("SELECT 1 FROM kb_users WHERE username = ?", (username,)))


def ensure_default_admin(root: Path, username: str = "admin", password: str = "0086") -> None:
    """全新工作区:种入默认管理员(admin/0086)。已有任何用户则不动。
    省去"首次登录建管理员"的步骤 —— 部署即可用默认账号登录。"""
    if not has_users(root):
        add_user(root, username, password, role="admin")


# --- sessions (server-side) -------------------------------------------------

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_token(root: Path, username: str, ttl: int = SESSION_TTL) -> str:
    token, now = secrets.token_urlsafe(32), int(time.time())
    db = _db(root)
    with db.tx():
        db.q("DELETE FROM kb_auth_sessions WHERE expires_at < ?", (now,))      # 顺手清过期的
        db.q("INSERT INTO kb_auth_sessions (token_hash, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
             (_sha(token), username, now, now + ttl))
    return token


def verify_token(root: Path, token: str) -> str | None:
    """令牌有效且没过期 → 用户名;否则 None。"""
    if not token:
        return None
    r = _db(root).one("SELECT username, expires_at FROM kb_auth_sessions WHERE token_hash = ?", (_sha(token),))
    return r[0] if r and r[1] >= time.time() else None


def revoke_token(root: Path, token: str) -> None:
    if token:
        _db(root).q("DELETE FROM kb_auth_sessions WHERE token_hash = ?", (_sha(token),))


def revoke_user(root: Path, username: str) -> int:
    """强制下线:作废这个人的全部登录和 API 密钥。返回作废了几个。"""
    db = _db(root)
    with db.tx():
        n = db.one("SELECT COUNT(*) FROM kb_auth_sessions WHERE username = ?", (username,))[0] \
            + db.one("SELECT COUNT(*) FROM kb_api_keys WHERE username = ?", (username,))[0]
        db.q("DELETE FROM kb_auth_sessions WHERE username = ?", (username,))
        db.q("DELETE FROM kb_api_keys WHERE username = ?", (username,))
    return n


def dashboard(root: Path, days: int = 7) -> list[dict]:
    """管理员看板:每个账号的注册/最近登录/最近活跃、近 N 天提问数与修改数、API 密钥数、在线登录数。"""
    db, now = _db(root), int(time.time())
    since_iso = dt.datetime.fromtimestamp(now - days * 86400, dt.timezone.utc).isoformat(timespec="seconds")
    since_dt = dt.datetime.fromtimestamp(now - days * 86400).replace(microsecond=0)
    online = dict(db.q("SELECT username, COUNT(*) FROM kb_auth_sessions WHERE expires_at >= ? GROUP BY username", (now,)))
    login = dict(db.q("SELECT username, MAX(created_at) FROM kb_auth_sessions GROUP BY username"))
    seen = dict(db.q("SELECT username, MAX(ts) FROM kb_session_events GROUP BY username"))
    asks = dict(db.q("SELECT username, COUNT(*) FROM kb_session_events WHERE type = 'session.user_message' AND ts >= ? GROUP BY username",
                     (since_iso,)))
    edits = dict(db.q("SELECT author, COUNT(*) FROM kb_doc_versions WHERE created_at >= ? GROUP BY author", (since_dt,)))
    keys = dict(db.q("SELECT username, COUNT(*) FROM kb_api_keys GROUP BY username"))
    out = []
    for name, role, created in db.q("SELECT username, role, created_at FROM kb_users ORDER BY username"):
        out.append({"username": name, "role": norm_role(role), "created_at": str(created)[:16], "last_login": login.get(name),
                    "last_seen": max(filter(None, [seen.get(name), login.get(name) and
                                     dt.datetime.fromtimestamp(login[name], dt.timezone.utc).isoformat(timespec="seconds")]), default=None),
                    "asks": asks.get(name, 0), "edits": edits.get(name, 0),
                    "api_keys": keys.get(name, 0), "sessions": online.get(name, 0)})
    return out


# --- API 密钥(给脚本/程序直接调接口用:Authorization: Bearer kbk_…)-----------

API_PREFIX = "kbk_"


def create_api_key(root: Path, username: str, name: str) -> dict:
    """生成密钥,只在这里返回一次明文;库里只存哈希。"""
    key, now = API_PREFIX + secrets.token_urlsafe(32), int(time.time())
    h = _sha(key)
    _db(root).q("INSERT INTO kb_api_keys (token_hash, username, name, created_at) VALUES (?, ?, ?, ?)",
                (h, username, (name or "").strip()[:100] or "未命名", now))
    return {"key": key, "id": h[:12]}


def list_api_keys(root: Path, username: str) -> list[dict]:
    return [{"id": h[:12], "name": n, "created_at": c, "last_used_at": u} for h, n, c, u in _db(root).q(
        "SELECT token_hash, name, created_at, last_used_at FROM kb_api_keys WHERE username = ? ORDER BY created_at", (username,))]


def delete_api_key(root: Path, username: str, key_id: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{12}", key_id or ""):
        return False
    db = _db(root)
    hit = db.one("SELECT 1 FROM kb_api_keys WHERE username = ? AND token_hash LIKE ?", (username, key_id + "%"))
    db.q("DELETE FROM kb_api_keys WHERE username = ? AND token_hash LIKE ?", (username, key_id + "%"))
    return bool(hit)


def verify_api_key(root: Path, key: str) -> str | None:
    if not (key or "").startswith(API_PREFIX):
        return None
    db, h, now = _db(root), _sha(key), int(time.time())
    r = db.one("SELECT username, last_used_at FROM kb_api_keys WHERE token_hash = ?", (h,))
    if not r:
        return None
    if not r[1] or now - r[1] > 60:          # 最多一分钟记一次「最后使用」,别每个请求都写库
        db.q("UPDATE kb_api_keys SET last_used_at = ? WHERE token_hash = ?", (now, h))
    return r[0]


# --- 公司邮箱注册 -------------------------------------------------------------

def normalize_email(email: str, domain: str) -> str:
    """小写、去空格;不是 @domain 的邮箱抛 ValueError。"""
    e = (email or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._%+-]+@" + re.escape(domain.lower()), e):
        raise ValueError(f"请使用公司邮箱(@{domain})")
    return e


def issue_code(root: Path, email: str) -> str:
    """生成 6 位验证码(库里只存哈希)。60 秒内重复申请抛 ValueError。"""
    db, now = _db(root), int(time.time())
    code = f"{secrets.randbelow(10**6):06d}"
    with db.tx():
        r = db.one("SELECT sent_at FROM kb_email_codes WHERE email = ?" + db.for_update(), (email,))
        if r and now - r[0] < CODE_COOLDOWN:
            raise ValueError(f"验证码已发送,请 {CODE_COOLDOWN - (now - r[0])} 秒后再试")
        db.q("DELETE FROM kb_email_codes WHERE email = ?", (email,))
        db.q("INSERT INTO kb_email_codes (email, code_hash, sent_at, expires_at, attempts) VALUES (?, ?, ?, ?, 0)",
             (email, _sha(email + ":" + code), now, now + CODE_TTL))
    return code


def drop_code(root: Path, email: str) -> None:
    _db(root).q("DELETE FROM kb_email_codes WHERE email = ?", (email,))


def check_code(root: Path, email: str, code: str) -> None:
    """对了就作废这条验证码;不对 / 过期 / 试太多次抛 ValueError。"""
    db, now, err = _db(root), int(time.time()), None
    with db.tx():
        r = db.one("SELECT code_hash, expires_at, attempts FROM kb_email_codes WHERE email = ?" + db.for_update(), (email,))
        if not r or r[1] < now:
            err = "验证码已过期,请重新获取"
        elif r[2] >= CODE_TRIES:
            err = "错误次数过多,请重新获取验证码"
        elif not hmac.compare_digest(r[0], _sha(email + ":" + (code or "").strip())):
            db.q("UPDATE kb_email_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
            err = f"验证码不正确(还可以试 {CODE_TRIES - r[2] - 1} 次)"
        else:
            db.q("DELETE FROM kb_email_codes WHERE email = ?", (email,))
    if err:   # 出了事务再抛:在事务里抛会把上面的「错误次数 +1」一起回滚,限次就形同虚设
        raise ValueError(err)
