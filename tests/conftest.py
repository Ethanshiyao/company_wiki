"""测试默认用每个用例自己的 SQLite;设 KB_TEST_MYSQL=mysql://user:pw@host:port 则每个用例建一个临时 MySQL 库跑同一套用例。"""
import os
import uuid

import pytest

from kb import migrate, store


@pytest.fixture(autouse=True)
def _isolated_store(monkeypatch):
    for k in ("DB_HOST", "KB_STORE", "KB_STORE_DB", "KB_MYSQL_DSN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):   # 测试绝不碰真模型
        monkeypatch.delenv(k, raising=False)
    base = os.environ.get("KB_TEST_MYSQL")
    if not base:
        yield
        return
    name = f"kbt_{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("KB_STORE", f"{base.rstrip('/')}/{name}")
    yield
    s = store._stores.pop(f"{base.rstrip('/')}/{name}", None)
    if s:
        s.q(f"DROP DATABASE IF EXISTS `{name}`")


def seed(w, files: dict, author: str = "seed") -> None:
    """按 {路径: 内容} 灌测试文档(内容可带 frontmatter title/owner),走真实的导入逻辑。"""
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        for rel, text in files.items():
            p = Path(d) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        migrate.run(w, Path(d), author=author)


def events(root, user: str, session: str) -> list[dict]:
    from kb.sessionlog import SessionLog
    return list(SessionLog(root).iter(user, session))
