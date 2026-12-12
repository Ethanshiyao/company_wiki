"""Tests for auth: password hashing, user store, signed-cookie sessions."""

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
    # tampering breaks the signature (flip last char to a guaranteed-different one)
    assert auth.verify_token(tmp_path, tok[:-1] + ("0" if tok[-1] != "0" else "1")) is None
    assert auth.verify_token(tmp_path, "garbage") is None


def test_session_expiry(tmp_path: Path):
    tok = auth.make_token(tmp_path, "bob", ttl=-1)  # already expired
    assert auth.verify_token(tmp_path, tok) is None


def test_secret_is_stable(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("KB_SECRET", raising=False)
    t1 = auth.make_token(tmp_path, "a")
    # the secret is persisted in the store, so the token still verifies
    assert auth.verify_token(tmp_path, t1) == "a"
