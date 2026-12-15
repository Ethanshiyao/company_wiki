"""Tests for auth: password hashing, user store, server-side sessions, email codes."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from kb import auth
from kb import workspace as ws


@pytest.fixture(autouse=True)
def _instance(tmp_path):
    ws.init(tmp_path)


def test_password_hash_roundtrip():
    h = auth.hash_password("hunter2")
    assert auth.verify_password("hunter2", h)
    assert not auth.verify_password("wrong", h)
    # salted: two hashes of the same password differ
    assert auth.hash_password("hunter2") != h


def test_user_store_and_login(tmp_path: Path):
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    assert not auth.has_users(tmp_path)
    auth.add_user(tmp_path, "alice", "secret", role="admin")
    assert auth.has_users(tmp_path)
    assert auth.verify_login(tmp_path, "alice", "secret") == "admin"
    assert auth.verify_login(tmp_path, "alice", "nope") is None
    assert auth.verify_login(tmp_path, "ghost", "x") is None
    assert auth.get_role(tmp_path, "alice") == "admin"


def test_session_token(tmp_path: Path):
    tok = auth.make_token(tmp_path, "alice")
    assert auth.verify_token(tmp_path, tok) == "alice"
    assert auth.verify_token(tmp_path, tok[:-1] + ("0" if tok[-1] != "0" else "1")) is None
    assert auth.verify_token(tmp_path, "garbage") is None and auth.verify_token(tmp_path, "") is None
    raw = auth._db(tmp_path).one("SELECT token_hash FROM kb_auth_sessions")[0]
    assert raw != tok and auth.verify_token(tmp_path, raw) is None      # 库里只有哈希,拿到库也登不进去


def test_session_expiry(tmp_path: Path):
    tok = auth.make_token(tmp_path, "bob", ttl=-1)  # already expired
    assert auth.verify_token(tmp_path, tok) is None


def test_sessions_revoked(tmp_path: Path):
    auth.add_user(tmp_path, "admin", "pw", role="admin")
    auth.add_user(tmp_path, "amy", "pw")
    t1, t2 = auth.make_token(tmp_path, "amy"), auth.make_token(tmp_path, "amy")
    auth.revoke_token(tmp_path, t1)                                    # 退出只作废这一处
    assert auth.verify_token(tmp_path, t1) is None and auth.verify_token(tmp_path, t2) == "amy"
    assert next(u for u in auth.dashboard(tmp_path) if u["username"] == "amy")["sessions"] == 1
    assert auth.revoke_user(tmp_path, "amy") == 1 and auth.verify_token(tmp_path, t2) is None   # 强制下线
    t3 = auth.make_token(tmp_path, "amy")
    auth.add_user(tmp_path, "amy", "new-pw")                           # 重设密码 → 旧登录作废
    assert auth.verify_token(tmp_path, t3) is None
    t4 = auth.make_token(tmp_path, "amy")
    auth.delete_user(tmp_path, "amy")                                  # 删号 → 登录作废
    assert auth.verify_token(tmp_path, t4) is None


def test_email_code(tmp_path: Path, monkeypatch):
    assert auth.normalize_email(" Bob.Li@ToLead.com ", "tolead.com") == "bob.li@tolead.com"
    for bad in ["bob@gmail.com", "bob@tolead.com.evil.cn", "bob@sub.tolead.com", "", "@tolead.com"]:
        with pytest.raises(ValueError):
            auth.normalize_email(bad, "tolead.com")
    e = "bob@tolead.com"
    code = auth.issue_code(tmp_path, e)
    assert len(code) == 6 and code.isdigit()
    with pytest.raises(ValueError, match="秒后再试"):
        auth.issue_code(tmp_path, e)                                   # 60 秒内不重发
    with pytest.raises(ValueError, match="不正确"):
        auth.check_code(tmp_path, e, "x")
    auth.check_code(tmp_path, e, code)
    with pytest.raises(ValueError, match="过期"):
        auth.check_code(tmp_path, e, code)                             # 用过即作废
    now = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: now + 61)
    code = auth.issue_code(tmp_path, e)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.CODE_TRIES):
        with pytest.raises(ValueError):
            auth.check_code(tmp_path, e, wrong)
    with pytest.raises(ValueError, match="次数过多"):
        auth.check_code(tmp_path, e, code)                             # 试满 5 次,对的也不收
    monkeypatch.setattr(auth.time, "time", lambda: now + 200)
    code = auth.issue_code(tmp_path, e)
    monkeypatch.setattr(auth.time, "time", lambda: now + 200 + auth.CODE_TTL + 1)
    with pytest.raises(ValueError, match="过期"):
        auth.check_code(tmp_path, e, code)


def test_mailer_falls_back_when_port_and_encryption_mismatch(monkeypatch):
    import smtplib
    from types import SimpleNamespace
    from kb import mailer
    used = []

    class Conn:
        def __init__(self, kind, *a, **k): self.kind = kind
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, **k):
            if self.kind == "plain":             # 这台服务器其实只认 SSL:明文连上就被踢
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        def login(self, *a): pass
        def send_message(self, m): used.append(self.kind)
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: Conn("plain"))
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **k: Conn("ssl"))
    cfg = SimpleNamespace(smtp_host="h", smtp_port=587, smtp_user="u@x.com", smtp_password="p", smtp_from="")
    mailer.send(cfg, "a@x.com", "s", "b")
    assert used == ["ssl"]
