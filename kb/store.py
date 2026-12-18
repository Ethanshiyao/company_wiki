"""知识库存储:一个关系库实例(生产 MySQL 8.x;本地开发 / 测试 SQLite),所有知识与运行数据都在这里。

选择顺序:KB_STORE(mysql://… 或 sqlite:///…)> .env 的 DB_HOST/DB_PORT/DB_USER/DB_PASSWORD(库名 KB_STORE_DB,
默认 company_wiki)> <工作区>/.kb/kb.db。附件字节不进库,在 <工作区>/.kb/raw/ 下。

SQL 统一用 ? 占位,MySQL 下自动换成 %s;两种方言只有建表语句分开写。
写入:进程内一把 WRITE_LOCK + 数据库事务;多实例部署靠事务、行锁(FOR UPDATE)和唯一索引兜底。
"""

from __future__ import annotations

import atexit
import os
import re
import sqlite3
import threading
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

WRITE_LOCK = threading.RLock()       # 「模型调用不许在写锁里」由 pipeline 检查
DEFAULT_DB = "company_wiki"

_MYSQL_DDL = [
    """CREATE TABLE IF NOT EXISTS kb_folders (
        path VARCHAR(500) NOT NULL PRIMARY KEY,
        created_at DATETIME NOT NULL, created_by VARCHAR(64) NOT NULL DEFAULT ''
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_docs (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        path VARCHAR(500) NOT NULL, live TINYINT NULL,
        folder VARCHAR(500) NOT NULL DEFAULT '', title VARCHAR(300) NOT NULL, body MEDIUMTEXT NOT NULL,
        owner VARCHAR(64) NOT NULL DEFAULT '', rev INT NOT NULL DEFAULT 1,
        updated_at DATETIME NOT NULL, updated_by VARCHAR(64) NOT NULL DEFAULT '',
        deleted_at DATETIME NULL, deleted_by VARCHAR(64) NULL,
        UNIQUE KEY uk_path_live (path, live), KEY k_folder (folder(191)), KEY k_deleted (deleted_at),
        FULLTEXT KEY ft_text (title, body) WITH PARSER ngram, FULLTEXT KEY ft_word (body)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_doc_versions (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        doc_id BIGINT NOT NULL, rev INT NOT NULL, path VARCHAR(500) NOT NULL, title VARCHAR(300) NOT NULL,
        body MEDIUMTEXT NOT NULL, author VARCHAR(64) NOT NULL, message VARCHAR(500) NOT NULL, created_at DATETIME NOT NULL,
        UNIQUE KEY uk_doc_rev (doc_id, rev)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    # 知识层:训练者的修正/补充,一条一件事,挂在它所说的对象(文档,可细到字段)上
    """CREATE TABLE IF NOT EXISTS kb_notes (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, body TEXT NOT NULL, author VARCHAR(64) NOT NULL,
        created_at DATETIME NOT NULL, status VARCHAR(16) NOT NULL DEFAULT 'active', reason VARCHAR(500) NOT NULL DEFAULT '',
        KEY k_status (status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_note_targets (
        note_id BIGINT NOT NULL, path VARCHAR(500) NOT NULL, field VARCHAR(128) NOT NULL DEFAULT '',
        UNIQUE KEY uk_target (note_id, path(191), field), KEY k_path (path(191))
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    # 关联层:谁和谁有关(origin:human 训练者 / struct 结构推断 / ai 解读产出);星图的连线读它
    """CREATE TABLE IF NOT EXISTS kb_links (
        src VARCHAR(500) NOT NULL, dst VARCHAR(500) NOT NULL, kind VARCHAR(32) NOT NULL, origin VARCHAR(16) NOT NULL,
        why VARCHAR(500) NOT NULL DEFAULT '', note_id BIGINT NULL,
        UNIQUE KEY uk_link (src(191), dst(191), kind, origin), KEY k_dst (dst(191)), KEY k_note (note_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    # 知识缺口:被问到却没有确定答案的对象 / 主题,只记次数,不存提问原文
    """CREATE TABLE IF NOT EXISTS kb_gaps (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        target VARCHAR(600) NOT NULL DEFAULT '', topic VARCHAR(80) NOT NULL, hits INT NOT NULL DEFAULT 1, last_at DATETIME NOT NULL,
        KEY k_gap (target(191))
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    # 附件的机器可读副本:上传时解析一次(抽字或模型识图),检索和 AI 读它;原件仍在 .kb/raw/
    """CREATE TABLE IF NOT EXISTS kb_attach_text (
        doc_id BIGINT NOT NULL, name VARCHAR(255) NOT NULL, how VARCHAR(16) NOT NULL, err VARCHAR(300) NOT NULL DEFAULT '',
        body MEDIUMTEXT NOT NULL, parsed_at DATETIME NOT NULL,
        UNIQUE KEY uk_att (doc_id, name),
        FULLTEXT KEY ft_att (body) WITH PARSER ngram
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_users (
        username VARCHAR(64) NOT NULL PRIMARY KEY, password_hash VARCHAR(255) NOT NULL,
        role VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_settings (
        k VARCHAR(64) NOT NULL PRIMARY KEY, v TEXT NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_auth_sessions (
        token_hash CHAR(64) NOT NULL PRIMARY KEY, username VARCHAR(64) NOT NULL,
        created_at BIGINT NOT NULL, expires_at BIGINT NOT NULL,
        KEY k_user (username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_api_keys (
        token_hash CHAR(64) NOT NULL PRIMARY KEY, username VARCHAR(64) NOT NULL, name VARCHAR(100) NOT NULL,
        created_at BIGINT NOT NULL, last_used_at BIGINT NULL,
        KEY k_user (username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_email_codes (
        email VARCHAR(191) NOT NULL PRIMARY KEY, code_hash CHAR(64) NOT NULL,
        sent_at BIGINT NOT NULL, expires_at BIGINT NOT NULL, attempts INT NOT NULL DEFAULT 0
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
    """CREATE TABLE IF NOT EXISTS kb_session_events (
        id BIGINT AUTO_INCREMENT PRIMARY KEY, eid CHAR(32) NOT NULL,
        username VARCHAR(64) NOT NULL, session VARCHAR(191) NOT NULL, ts VARCHAR(32) NOT NULL,
        type VARCHAR(64) NOT NULL, origin VARCHAR(32) NOT NULL DEFAULT '', data LONGTEXT NOT NULL,
        KEY k_user_session (username, session, id), KEY k_user_type (username, type)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin""",
]


def _sqlite_ddl() -> list[str]:
    out = []
    for s in _MYSQL_DDL:
        s = s.replace("BIGINT AUTO_INCREMENT PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        s = re.sub(r"\)\s*ENGINE=.*$", ")", s, flags=re.S)
        s = re.sub(r",\s*FULLTEXT KEY [^\n]+", "", s)
        s = re.sub(r"(\w+)\(191\)", r"\1", s)
        keys = re.findall(r",\s*(UNIQUE KEY|KEY) (\w+) \(([^)]*)\)", s)
        s = re.sub(r",\s*(UNIQUE KEY|KEY) \w+ \([^)]*\)", "", s)
        out.append(s)
        table = re.search(r"EXISTS (\w+)", s).group(1)
        out += [f"CREATE {'UNIQUE ' if kind.startswith('UNIQUE') else ''}INDEX IF NOT EXISTS {table}_{name} ON {table} ({cols})"
                for kind, name, cols in keys]
    return out


def resolve_url(root: Path) -> str:
    if os.environ.get("KB_STORE"):
        return os.environ["KB_STORE"]
    if os.environ.get("DB_HOST"):
        q = urllib.parse.quote
        return (f"mysql://{q(os.environ.get('DB_USER', ''), safe='')}:{q(os.environ.get('DB_PASSWORD', ''), safe='')}"
                f"@{os.environ['DB_HOST']}:{os.environ.get('DB_PORT', '3306')}/{os.environ.get('KB_STORE_DB', DEFAULT_DB)}")
    return f"sqlite:///{Path(root) / '.kb' / 'kb.db'}"


class Store:
    def __init__(self, url: str) -> None:
        self.url, self._local, self._open = url, threading.local(), []
        atexit.register(self._close_all)   # 进程退出前关掉连接,免得解释器清理阶段报 socket 错
        u = urllib.parse.urlsplit(url)
        self.dialect = "mysql" if u.scheme.startswith("mysql") else "sqlite"
        if self.dialect == "mysql":
            self.db = urllib.parse.unquote(u.path.lstrip("/")) or DEFAULT_DB
            self._args = dict(host=u.hostname, port=u.port or 3306, user=urllib.parse.unquote(u.username or ""),
                              password=urllib.parse.unquote(u.password or ""), charset="utf8mb4", connect_timeout=8)
        else:
            self.db = u.path if u.netloc == "" else u.netloc + u.path
            Path(self.db).parent.mkdir(parents=True, exist_ok=True)

    def label(self) -> str:
        return f"MySQL {self._args['host']}/{self.db}" if self.dialect == "mysql" else f"SQLite {self.db}"

    # --- 连接:每个线程一条(pymysql / sqlite 连接都不是线程安全的) ---
    def _conn(self):
        c = getattr(self._local, "c", None)
        if self.dialect == "mysql":
            import pymysql
            if c is None:
                c = pymysql.connect(**self._args, database=self.db, autocommit=True)
                self._open.append(c)
            else:
                c.ping(reconnect=True)
        elif c is None:
            c = sqlite3.connect(self.db, timeout=30, isolation_level=None, check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.create_function("REGEXP", 2, lambda p, s: s is not None and re.search(p, s) is not None, deterministic=True)
            self._open.append(c)
        self._local.c = c
        return c

    def _close_all(self) -> None:
        for c in self._open:
            try:
                c.close()
            except Exception:
                pass
        self._open.clear()

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.dialect == "mysql" else sql

    def q(self, sql: str, args: tuple | list = ()) -> list[tuple]:
        cur = self._conn().cursor()
        cur.execute(self._sql(sql), tuple(args))
        return list(cur.fetchall()) if cur.description else []

    def one(self, sql: str, args: tuple | list = ()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    @contextmanager
    def tx(self):
        """写事务:进程内串行 + 数据库事务,异常回滚。块内照常用 self.q / self.one。"""
        with WRITE_LOCK:
            c = self._conn()
            depth = getattr(self._local, "depth", 0)
            if depth == 0:
                c.cursor().execute("BEGIN" if self.dialect == "sqlite" else "START TRANSACTION")
            self._local.depth = depth + 1
            try:
                yield self
            except BaseException:
                self._local.depth = depth
                if depth == 0:
                    c.rollback() if self.dialect == "mysql" else c.execute("ROLLBACK")
                raise
            self._local.depth = depth
            if depth == 0:
                c.commit() if self.dialect == "mysql" else c.execute("COMMIT")

    def for_update(self) -> str:
        return " FOR UPDATE" if self.dialect == "mysql" else ""

    def is_conflict(self, e: Exception) -> bool:
        return isinstance(e, sqlite3.IntegrityError) or type(e).__name__ == "IntegrityError"

    # --- 建库建表 ---
    def create_schema(self) -> None:
        if self.dialect == "mysql":
            import pymysql
            try:
                c = pymysql.connect(**self._args)
                c.cursor().execute(f"CREATE DATABASE IF NOT EXISTS `{self.db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
                c.close()
            except pymysql.err.OperationalError as e:
                if e.args and e.args[0] in (1044, 1045, 1227):
                    raise PermissionError(
                        f"账号没有建库权限,请 DBA 执行:\n  CREATE DATABASE `{self.db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;\n"
                        f"  GRANT ALL PRIVILEGES ON `{self.db}`.* TO '{self._args['user']}'@'%';\n"
                        f"或把 KB_STORE_DB 设成这个账号有建表权限的现有库(表名都带 kb_ 前缀)。") from e
                raise
        for s in (_MYSQL_DDL if self.dialect == "mysql" else _sqlite_ddl()):
            self.q(s)
        if not self.one("SELECT 1 FROM kb_settings WHERE k = 'version'"):
            self.q("INSERT INTO kb_settings (k, v) VALUES ('version', '0')")

    def bump(self) -> None:
        """新鲜度令牌 +1:任何写入都调,前端据此知道「有人改过东西」。"""
        self.q("UPDATE kb_settings SET v = " + ("CAST(v AS UNSIGNED) + 1" if self.dialect == "mysql" else "CAST(v AS INTEGER) + 1")
               + " WHERE k = 'version'")

    def version(self) -> str:
        r = self.one("SELECT v FROM kb_settings WHERE k = 'version'")
        return str(r[0]) if r else "0"


_stores: dict[str, Store] = {}
_stores_lock = threading.Lock()


def for_root(root: Path) -> Store:
    """同一个库地址全进程共用一个 Store(连接按线程复用)。"""
    url = resolve_url(root)
    with _stores_lock:
        if url not in _stores:
            _stores[url] = Store(url)
        return _stores[url]
