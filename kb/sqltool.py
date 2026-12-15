"""只读 SQL 查询(MySQL)。

连接:KB_MYSQL_DSN,没有就用 .env 的 DB_HOST/DB_PORT/DB_USER/DB_PASSWORD(和知识库存储同一个账号,不指定库)。
最好的闸门是只读账号;账号有写权限时,只读全靠下面几层:
  1. 语句白名单:单条 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN,拒绝写和危险函数;
  2. 会话只读 + 执行超时;
  3. 结果最多 MAX_ROWS 行、敏感列(按列名匹配 sql_mask)打码。之后整段结果还会再过一遍管线脱敏;
  4. 知识库自己的 kb_ 表(账号、密钥、对话)一律不许查。
"""

from __future__ import annotations

import os
import re
from urllib.parse import unquote, urlsplit

from . import kernel as K

MAX_ROWS = 200
TIMEOUT_S = 15
OUT_LIMIT = 12000
CELL_LIMIT = 200

_COMMENTS = re.compile(r"/\*.*?\*/|--[^\n]*|#[^\n]*", re.S)
_ALLOWED = re.compile(r"^(select|with|show|describe|desc|explain)\b", re.I)
_BANNED = re.compile(r"\b(insert|update|delete|drop|alter|create|truncate|rename|grant|revoke|set|call|do|handler|"
                     r"lock|unlock|load_file|outfile|dumpfile|sleep|benchmark|get_lock|for\s+update)\b", re.I)
_KB_TABLES = re.compile(r"\bkb_(docs|doc_versions|folders|users|settings|session_events|auth_sessions|email_codes|api_keys)\b", re.I)


def check(sql: str) -> str:
    """通过返回清理后的语句,不通过抛 ValueError(原因会交回给模型,让它改写)。"""
    # ponytail: 正则级检查,字符串字面量里出现 ; 或关键字会被误拒;只读账号才是兜底的闸门
    s = _COMMENTS.sub(" ", sql or "").strip().rstrip(";").strip()
    if not s:
        raise ValueError("SQL 为空")
    if ";" in s:
        raise ValueError("一次只能执行一条语句")
    if not _ALLOWED.match(s):
        raise ValueError("只允许只读查询:SELECT / WITH / SHOW / DESCRIBE / EXPLAIN")
    m = _BANNED.search(s)
    if m:
        raise ValueError(f"查询里不能出现 {m.group(0)}(只读)")
    if _KB_TABLES.search(s):
        raise ValueError("知识库自己的数据表不开放查询")
    return s


def configured() -> bool:
    return bool(getattr(K.current().cfg, "mysql_dsn", "") or os.environ.get("DB_HOST"))


def connect():
    import pymysql
    dsn, e = K.current().cfg.mysql_dsn, os.environ
    if dsn:
        u = urlsplit(dsn)
        args = dict(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                    password=unquote(u.password or ""), database=u.path.lstrip("/") or None)
    else:
        args = dict(host=e["DB_HOST"], port=int(e.get("DB_PORT") or 3306), user=e.get("DB_USER", ""),
                    password=e.get("DB_PASSWORD", ""), database=e.get("DB_NAME") or None)
    conn = pymysql.connect(**args, charset="utf8mb4", connect_timeout=5, read_timeout=TIMEOUT_S + 5, autocommit=True)
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        try:
            cur.execute(f"SET SESSION MAX_EXECUTION_TIME={TIMEOUT_S * 1000}")   # 只管 SELECT;MySQL 5.7.8+
        except pymysql.err.MySQLError:
            cur.execute(f"SET SESSION max_statement_time={TIMEOUT_S}")         # MariaDB 的写法
    return conn


def _cell(v) -> str:
    s = "NULL" if v is None else v.hex() if isinstance(v, (bytes, bytearray)) else str(v)
    s = s.replace("\t", " ").replace("\n", " ")
    return s if len(s) <= CELL_LIMIT else s[:CELL_LIMIT] + "…"


def fetch(sql: str, limit: int, conn_factory=None) -> tuple[list[str], list[tuple], list[str]]:
    """执行只读查询,返回 (列名, 至多 limit+1 行, 被打码的列)。打码在这里完成:原值不出这个函数。"""
    s = check(sql)
    conn = (conn_factory or connect)()
    try:
        cur = conn.cursor()
        cur.execute(s)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(limit + 1)
    finally:
        conn.close()
    mask = re.compile(getattr(K.current().cfg, "sql_mask", "") or r"(?!)", re.I)
    hidden = [i for i, c in enumerate(cols) if mask.search(c)]
    if hidden:
        rows = [tuple("***" if i in hidden else v for i, v in enumerate(r)) for r in rows]
    return cols, rows, [cols[i] for i in hidden]


def query(sql: str, conn_factory=None) -> str:
    cols, rows, hidden = fetch(sql, MAX_ROWS, conn_factory)
    if not cols:
        return "(语句执行完毕,没有返回结果集)"
    more = len(rows) > MAX_ROWS
    lines = ["\t".join(cols)]
    for r in rows[:MAX_ROWS]:
        lines.append("\t".join(_cell(v) for v in r))
    out = "\n".join(lines)
    if len(out) > OUT_LIMIT:
        out = out[:OUT_LIMIT] + "\n…(结果过长已截断,请缩小查询范围或用聚合)"
    notes = [f"{len(rows[:MAX_ROWS])} 行" + (f"(只显示前 {MAX_ROWS} 行,还有更多)" if more else "")]
    if hidden:
        notes.append("已打码列:" + ", ".join(hidden))
    return out + "\n\n(" + ";".join(notes) + ")"
