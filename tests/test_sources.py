"""实时数据源:只读 SQL、OpenAPI 白名单接口、表结构/接口文档的自动刷新,以及它们在 agent 里的开放范围。"""
import http.server
import json
import sqlite3
import threading

import pytest

from kb import agent, apitool, config, docs, notes, refresh, sqltool
from kb import kernel as K
from kb import workspace as ws


@pytest.fixture
def root(tmp_path, monkeypatch):
    ws.init(tmp_path)
    monkeypatch.setenv("KB_MYSQL_DSN", "mysql://ro:pw@db.local:3306/shop")
    K.boot(config.load("headless", tmp_path))
    apitool._cache.clear()
    return tmp_path


def test_sql_check_only_allows_single_read_statements():
    assert sqltool.check("select * from orders -- 注释\n;") == "select * from orders"
    assert sqltool.check("SELECT REPLACE(name,'a','b'), update_time FROM t")      # 函数名/列名不误伤
    for bad in ["delete from t", "select 1; drop table t", "with x as (select 1) delete from t",
                "select * from t for update", "select sleep(10)", "select * into outfile '/tmp/x' from t", "  "]:
        with pytest.raises(ValueError):
            sqltool.check(bad)


def test_sql_query_caps_rows_and_masks_sensitive_columns(root):
    def conn():
        c = sqlite3.connect(":memory:")
        c.execute("create table u (id int, name text, phone text)")
        c.executemany("insert into u values (?,?,?)", [(i, f"n{i}", "13800138000") for i in range(250)])
        return c
    out = sqltool.query("select id, name, phone from u", conn_factory=conn)
    lines = out.splitlines()
    assert lines[0] == "id\tname\tphone" and lines[1] == "0\tn0\t***"
    assert "13800138000" not in out and "只显示前 200 行" in out and "已打码列:phone" in out


@pytest.fixture
def api(tmp_path):
    """本地起一个假服务:/api/orders/{id} 有 GET,/api/orders 只有 POST。"""
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers()
            self.wfile.write(json.dumps({"path": self.path, "auth": self.headers.get("Authorization")}).encode())
        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    spec = {"openapi": "3.0.0", "info": {"title": "订单服务"}, "servers": [{"url": f"http://127.0.0.1:{srv.server_port}/api"}],
            "paths": {"/orders/{id}": {"get": {"summary": "订单详情", "tags": ["订单"],
                                               "parameters": [{"name": "id", "in": "path", "required": True}]}},
                      "/orders": {"post": {"summary": "下单", "tags": ["订单"]}}}}
    f = tmp_path / "spec.json"
    f.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    yield f
    srv.shutdown()


def test_api_only_calls_get_endpoints_declared_in_spec(root, api, monkeypatch):
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}"); monkeypatch.setenv("KB_API_TOKEN", "ro-token")
    K.boot(config.load("headless", root))
    found = apitool.find("订单")                     # 找接口列出全部方法,非 GET 标明只能看不能调
    assert "GET /orders/{id}" in found and "POST /orders" in found and "下单  (只能查看说明,不能调用)" in found
    assert found.index("GET /orders/{id}") < found.index("POST /orders")
    out = apitool.get("/orders/42", {"fields": "status"})
    assert '"/api/orders/42?fields=status"' in out and "Bearer ro-token" in out
    for bad, why in [("/orders", "只开放了 POST"), ("/users/1", "规格里没有"), ("/orders/../admin", "不含"),
                     ("/orders/%2e%2e", "不含")]:
        with pytest.raises(ValueError, match=why):
            apitool.get(bad, {})


class FakeSchemaConn:
    def __init__(self, tables, cols):
        self.tables, self.cols, self.n = tables, cols, 0
    def cursor(self):
        return self
    def execute(self, sql, args=()):
        self.rows = [(None,)] if "DATABASE()" in sql else \
            [("shop", *t) for t in self.tables] if "TABLES" in sql else [("shop", *c) for c in self.cols]
    def fetchone(self):
        return self.rows[0]
    def fetchall(self):
        return self.rows
    def close(self):
        pass


def test_refresh_writes_schema_and_api_docs_idempotently(root, api, monkeypatch):
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}")
    K.boot(config.load("headless", root))
    tables = [("orders", "订单表"), ("users", "")]
    cols = [("orders", "id", "bigint", "NO", "PRI", None, "主键"), ("users", "name", "varchar(32)", "YES", "", None, "")]
    monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables, cols))
    w = ws.Workspace(root)
    r = refresh.run(w)
    assert sorted(r["changed"]) == ["系统/接口/订单服务/订单.md", "系统/数据库/shop/orders.md", "系统/数据库/shop/users.md"] and r["rev"]
    d = docs.get(w, "系统/数据库/shop/orders.md")
    assert d["title"] == "表 shop.orders" and "| `id` | bigint |" in d["body"] and "订单表" in d["body"]
    assert d["owner"] == "system" and "`shop`.`orders`" in d["body"]
    api_doc = docs.get(w, "系统/接口/订单服务/订单.md")["body"]
    assert "## GET `/orders/{id}`" in api_doc and "AI 可直接调用" not in api_doc and "## POST `/orders`" in api_doc
    assert refresh.run(w)["rev"] == ""                                   # 没变化 → 不提交
    d = docs.get(w, "系统/数据库/shop/orders.md")                         # 人工补充:刷新后保留
    docs.save(w, d["path"], d["body"] + "\n## 人工补充\nstatus=9 表示已作废\n", d["content_hash"], "tom")
    cols = [("orders", "id", "bigint", "NO", "PRI", None, "主键"), ("orders", "status", "int", "NO", "", None, ""),
            ("users", "name", "varchar(32)", "YES", "", None, "")]
    monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables, cols))
    refresh.run(w)
    b = docs.get(w, "系统/数据库/shop/orders.md")["body"]
    ns = docs.get(w, "系统/数据库/shop/orders.md")["notes"]                # 文档里手写的补充 → 迁成知识条目,正文回到纯结构
    assert "| `status` | int |" in b and "## 人工补充" not in b and [n["body"] for n in ns] == ["status=9 表示已作废"]
    refresh.run(w)
    assert len(docs.get(w, "系统/数据库/shop/orders.md")["notes"]) == 1    # 不会重复迁移
    monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables[:1], cols[:1]))
    r = refresh.run(w)
    assert r["removed"] == ["系统/数据库/shop/users.md"] and [t["path"] for t in docs.trash(w)] == ["系统/数据库/shop/users.md"]
    monkeypatch.setattr(sqltool, "connect", lambda: (_ for _ in ()).throw(OSError("连不上")))
    r = refresh.run(w)                                                    # 数据源挂了:报错,但不删已有文档
    assert r["errors"] and docs.get(w, "系统/数据库/shop/orders.md") and not r["removed"]


def test_refresh_interprets_and_reinterprets_after_human_correction(root, api, monkeypatch):
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}")
    K.boot(config.load("headless", root))
    calls = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete(self, system, user, **k):
            calls.append(user)
            return "按人工补充:9 = 已作废" if "已作废" in user else "订单主表(推测)"
    K.current().provide("model", Fake(), replace=True)
    tables = [("orders", "订单表")]
    cols = [("orders", "id", "bigint", "NO", "PRI", None, "主键"), ("orders", "status", "int", "NO", "", None, "")]
    monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables, cols))
    w = ws.Workspace(root)
    T, A = "系统/数据库/shop/orders.md", "系统/接口/订单服务/订单.md"
    r = refresh.run(w)
    assert r["interpreted"] == 2 and len(calls) == 2
    assert "GET /orders/{id}" in next(c for c in calls if c.startswith("## 对象\n表 shop.orders"))      # 表的解读带上了相关接口
    assert "## AI 解读\n\n订单主表(推测)" in docs.get(w, T)["body"]
    calls.clear()
    assert refresh.run(w)["interpreted"] == 0 and not calls                            # 输入没变:不调模型
    st = refresh.status(w)
    assert not st["running"] and st["last_interp"] and st["next_refresh"] - st["last_refresh"] == 24 * 3600
    d = docs.get(w, T)                                                                 # 人纠正:status=9 是已作废
    docs.save(w, T, d["body"] + "\n## 人工补充\norders.status=9 表示已作废,不计营收\n", d["content_hash"], "tom")
    r = refresh.run(w)
    assert r["interpreted"] == 2 and all("已作废" in c for c in calls)                  # 这张表和相关接口都按纠正重新解读
    t, a = docs.get(w, T)["body"], docs.get(w, A)["body"]
    assert "按人工补充:9 = 已作废" in t and "按人工补充:9 = 已作废" in a
    assert len(docs.get(w, A)["history"]) == 1                                         # 接口文档只是解读变了:不新增版本
    assert docs.get(w, T)["notes"][0]["body"].endswith("不计营收") and t.count("<!-- kb:interp") == 1
    # 系统归类:模型按内容把接口来源和数据库归到业务系统,只问一次;人可以改,KB_SYSTEMS 优先
    assert docs.systems(w) == {} and docs.ungrouped(w) == ["系统/接口/订单服务", "系统/数据库/shop"]      # 上面的假模型不会归类
    asked = []
    def group(self, system, user, schema, **k):
        asked.append(user)
        return {"items": [{"source": "系统/接口/订单服务", "system": "OMS"}, {"source": "系统/数据库/shop", "system": "OMS"},
                          {"source": "系统/数据库/编的", "system": "X"}]}
    K.current().provide("model", type("Grouper", (Fake,), {"complete_json": group})(), replace=True)
    refresh.run(w)
    assert "表 shop.orders:按人工补充" in asked[0] and docs.systems(w) == {"OMS": ["系统/接口/订单服务", "系统/数据库/shop"]}  # 看的是内容;编出来的来源不收
    assert {"业务/OMS", "业务/跨系统"} <= set(docs.tree(w)["folders"])
    assert {"s": "业务/OMS", "d": "系统/数据库/shop"} in docs.graph(w)["edges"]
    refresh.run(w)
    assert len(asked) == 1                                                             # 归过的不再问
    from kb import agent
    assert "shop 属于 商城" in agent.TOOLS["set_system"].fn(agent.Env(w, "tom"), "shop", "商城")   # 训练者纠正
    assert docs.systems(w) == {"OMS": ["系统/接口/订单服务"], "商城": ["系统/数据库/shop"]}
    monkeypatch.setenv("KB_SYSTEMS", "ERP=shop")
    assert docs.systems(w)["ERP"] == ["系统/数据库/shop"] and docs.systems(w)["商城"] == []    # .env 覆盖一切
    monkeypatch.delenv("KB_SYSTEMS")
    K.current().provide("model", type("Down", (Fake,), {"available": lambda self: False})(), replace=True)
    notes.save(w, [T], "orders 表补一句", "tom")
    r = refresh.run(w)                                                                 # 模型不可用:沿用旧解读,记为待解读
    assert "按人工补充:9 = 已作废" in docs.get(w, T)["body"] and r["pending"] == 2


def test_live_data_tools_offered_by_config_and_role(root, monkeypatch):
    seen = {}

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def tool_turn(self, system, messages, tools, **k):
            seen["tools"] = {t["name"] for t in tools}
            return {"text": "ok", "tool_calls": [], "content": [], "usage_tokens": 1}

    def tools_for(role):
        K.current().provide("model", Fake(), replace=True)
        tok = K.CALL_CTX.set(K.CallCtx(user="u", role=role, origin="cli", session="ask"))
        try:
            agent.run(ws.Workspace(root), "s", [{"role": "user", "content": "q"}], purpose="ask", session="ask")
        finally:
            K.CALL_CTX.reset(tok)
        return seen["tools"]

    viewer = tools_for("viewer")
    assert "sql_query" in viewer and "edit_doc" not in viewer and "create_doc" not in viewer
    assert "api_get" not in viewer                                        # 没配 OpenAPI → 不提供
    assert {"create_doc", "edit_doc", "sql_query"} <= tools_for("trainer")
    monkeypatch.delenv("KB_MYSQL_DSN")
    K.boot(config.load("headless", root))
    assert "sql_query" not in tools_for("viewer")


def test_sandbox_runs_hardened_container_with_masked_csv(root, monkeypatch):
    def conn():
        c = sqlite3.connect(":memory:")
        c.execute("create table o (amount int, phone text)")
        c.executemany("insert into o values (?,?)", [(10, "13800138000"), (30, "13900139000")])
        return c
    monkeypatch.setattr(sqltool, "connect", conn)
    from kb import sandbox
    seen = {}

    def fake_run(cmd, **kw):
        d = cmd[cmd.index("-v") + 1].split(":")[0]
        seen["cmd"], seen["csv"] = cmd, open(f"{d}/q1.csv", encoding="utf-8").read()
        return type("P", (), {"stdout": "mean=20\n", "stderr": "", "returncode": 0})()
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    out = sandbox.run("import pandas as pd\nprint(pd.read_csv('/data/q1.csv').amount.mean())", ["select amount, phone from o"])
    cmd = " ".join(seen["cmd"])
    for flag in ["--network none", "--read-only", "--user 65534:65534", "--cap-drop ALL", "--memory 512m", ":/data:ro"]:
        assert flag in cmd
    assert "13800138000" not in seen["csv"] and "10,***" in seen["csv"]          # 打码在进沙箱之前
    assert "q1.csv: 2 行" in out and "mean=20" in out


def test_read_only_runs_never_get_write_tools():
    assert not agent.read_tools() & {"edit_doc", "create_doc", "save_note", "void_note", "link_docs", "attach_upload", "set_system"}      # 查询模式:训练者也拿不到任何改知识的工具
    assert {"sql_query", "api_get", "run_python", "delegate"} <= agent.read_tools()


def test_redaction_keeps_business_ids():
    from kb.pipeline import redact
    h = {}
    out = redact("身份证 11010519900307123X 订单 1410934254313483 卡号:6222021234567890123", h, [])
    assert "1410934254313483" in out and "11010519900307123X" not in out and "6222021234567890123" not in out
    assert h == {"id_card": 1, "account": 1}


def test_fallback_switches_to_backup_and_stays(monkeypatch):
    from kb.providers import model_gemini as G
    calls = []

    class Primary:
        def available(self): return True
        def model(self): return "p"
        def tool_turn(self, *a, **kw): calls.append("p"); raise RuntimeError("503")

    class Backup(G.GeminiAdapter):
        def available(self): return True
        def tool_turn(self, *a, **kw): calls.append("b"); return {"text": "ok"}

    import contextvars
    def run():
        fm = G.FallbackModel(Primary(), Backup("b"))
        fm.tool_turn("s", [], [])
        fm.tool_turn("s", [], [])
        return fm.model()
    assert contextvars.copy_context().run(run) == "b" and calls == ["p", "b", "b"]   # 切过去后不再回主模型


def test_gemini_message_conversion():
    from kb.providers.model_gemini import _to_contents
    out = _to_contents([
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "x"},
                                          {"type": "tool_use", "id": "t1", "name": "sql_query", "input": {"sql": "select 1"}, "_gsig": "S"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1"}]},
    ])
    assert out[1] == {"role": "model", "parts": [{"functionCall": {"name": "sql_query", "args": {"sql": "select 1"}}, "thoughtSignature": "S"}]}
    assert out[2]["parts"][0]["functionResponse"] == {"name": "sql_query", "response": {"content": "1"}}


def test_api_folder_named_from_config_and_renamed_cleanly(root, monkeypatch, api):
    from kb import apitool
    monkeypatch.setenv("KB_OPENAPI_URLS", "https://wms.toleadus.com/api/doc.html, http://139.224.207.21:8101/bmsapi/swagger-ui.html,"
                       " http://12.174.7.154:11035/docs, 仓储=https://x.example.com/v3/api-docs")
    K.boot(config.load("headless", root))
    assert [n for n, _ in apitool.sources()] == ["wms.toleadus.com", "bmsapi", "12.174.7.154:11035", "仓储"]
    # 先用旧名字生成,写一条人工补充;改名后文档、人工补充搬到新文件夹,旧文件夹清掉
    monkeypatch.setattr(sqltool, "configured", lambda: False)
    w = ws.Workspace(root)
    monkeypatch.setenv("KB_OPENAPI_URLS", f"旧名={api}"); K.boot(config.load("headless", root)); refresh.run(w)
    old = "系统/接口/旧名/订单.md"
    docs.save(w, old, docs.get(w, old)["body"] + "\n## 人工补充\n人工:订单状态 9 表示作废\n", "", "tom")
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}"); K.boot(config.load("headless", root)); refresh.run(w)
    tree = docs.tree(w)
    assert "系统/接口/旧名" not in tree["folders"] and "系统/接口/订单服务" in tree["folders"]
    assert [n["body"] for n in docs.get(w, "系统/接口/订单服务/订单.md")["notes"]] == ["人工:订单状态 9 表示作废"]


def test_scheduler_waits_unless_sources_changed(root, api, monkeypatch):
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}"); monkeypatch.setattr(sqltool, "configured", lambda: False)
    K.boot(config.load("headless", root)); w = ws.Workspace(root)
    refresh.run(w)
    assert refresh._get_raw(w, "refresh_sig") == refresh._sources_sig()          # 没改配置:重启后等满间隔
    monkeypatch.setenv("KB_OPENAPI_URLS", f"WMS={api}"); K.boot(config.load("headless", root))
    assert refresh._get_raw(w, "refresh_sig") != refresh._sources_sig()          # 改了接口地址/名字:重启后立刻刷新


def test_api_calls_offered_only_with_credential(root, api, monkeypatch):
    from kb import agent, apitool
    monkeypatch.setenv("KB_OPENAPI_URLS", f"订单服务={api}"); monkeypatch.delenv("KB_API_TOKEN", raising=False)
    K.boot(config.load("headless", root))
    assert not apitool.can_call() and not agent.TOOLS["api_get"].when()            # 没凭证:不给调用工具
    assert apitool.find("订单").startswith("(当前没有配置接口调用凭证") and "GET /orders/{id}  [订单服务 · 订单] 订单详情  参数: id(path*)  (只能查看说明" in apitool.find("订单")
    monkeypatch.setenv("KB_API_TOKEN", "ro"); K.boot(config.load("headless", root))
    assert apitool.can_call() and agent.TOOLS["api_get"].when()


def test_login_cookie_source(root, monkeypatch):
    """像 import office:先 POST /api/auth/login 拿 cookie,文档和接口都要带 cookie;cookie 失效时自动重登。"""
    import http.server, threading
    from kb import apitool
    state = {"logins": 0, "valid": set()}
    spec_doc = {"openapi": "3.0.0", "info": {"title": "IO"}, "servers": [{"url": "/"}],
                "paths": {"/api/items": {"get": {"summary": "清单", "tags": ["清单"]}}, "/api/items/save": {"post": {"summary": "保存"}}}}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _send(self, code, body, cookie=None):
            self.send_response(code); self.send_header("Content-Type", "application/json")
            if cookie: self.send_header("Set-Cookie", f"sid={cookie}; Path=/")
            self.end_headers(); self.wfile.write(json.dumps(body).encode())
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/auth/login" and body == {"username": "kb-bot", "password": "s3cret-pass"}:
                state["logins"] += 1; sid = f"c{state['logins']}"; state["valid"].add(sid)
                return self._send(200, {"ok": True}, cookie=sid)
            self._send(401, {"detail": "bad login"})
        def do_GET(self):
            sid = (self.headers.get("Cookie") or "").replace("sid=", "")
            if sid not in state["valid"]:
                return self._send(401, {"detail": "login required"})
            self._send(200, spec_doc if self.path == "/openapi.json" else {"items": [1, 2]})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        monkeypatch.setenv("KB_OPENAPI_URLS", f"ImportOffice={base}/docs"); monkeypatch.delenv("KB_API_TOKEN", raising=False)
        K.boot(config.load("headless", root)); apitool._cache.clear(); apitool._openers.clear()
        assert "401" in apitool.find("清单")                                   # 没配账号:文档都读不到
        monkeypatch.setenv("KB_API_IMPORTOFFICE_USER", "kb-bot"); monkeypatch.setenv("KB_API_IMPORTOFFICE_PASSWORD", "s3cret-pass")
        apitool._cache.clear()
        found = apitool.find("")
        assert "GET /api/items" in found and "POST /api/items/save" in found and apitool.can_call()
        assert '"items"' in apitool.get("/api/items")
        state["valid"].clear()                                                  # cookie 过期
        assert '"items"' in apitool.get("/api/items") and state["logins"] == 2  # 自动重登一次
        with pytest.raises(ValueError, match="只开放了 POST"):
            apitool.get("/api/items/save")
        monkeypatch.setenv("KB_API_IMPORTOFFICE_PASSWORD", "wrong-password"); apitool._cache.clear(); apitool._openers.clear()
        assert "登录失败(HTTP 401)" in apitool.find("") and state["logins"] == 2
        n = state["logins"]; apitool._cache.clear()
        for _ in range(5):                                                      # 密码错了不反复撞(防锁号)
            assert "暂停重试" in apitool.find("") and "wrong-password" not in apitool.find("")
        monkeypatch.setenv("KB_API_IMPORTOFFICE_PASSWORD", "s3cret-pass"); apitool._cache.clear()
        assert "GET /api/items" in apitool.find("") and state["logins"] == n + 1     # 改对密码立即重试
    finally:
        srv.shutdown()


def test_structure_change_flags_notes_and_reports_impact(root, monkeypatch):
    monkeypatch.setattr(apitool, "configured", lambda: False)
    K.boot(config.load("headless", root))
    tables = [("orders", "订单表"), ("order_items", "")]
    cols = [("orders", "id", "bigint", "NO", "PRI", None, ""), ("orders", "pay_status", "int", "NO", "", None, ""),
            ("orders", "remark", "varchar(64)", "YES", "", None, ""), ("order_items", "orders_id", "bigint", "NO", "", None, "")]
    monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables, cols))
    w = ws.Workspace(root)
    refresh.run(w)
    T, I = "系统/数据库/shop/orders.md", "系统/数据库/shop/order_items.md"
    assert [x["path"] for x in docs.get(w, I)["links"]] == [T] and docs.get(w, I)["links"][0]["origin"] == "struct"   # orders_id → orders
    a = notes.save(w, [T + "#pay_status"], "pay_status=2 表示已退款", "tom")
    b = notes.save(w, [T], "remark 只给客服看", "tom")
    c = notes.save(w, [T], "这张表按月归档", "tom")
    cols[1] = ("orders", "pay_status", "varchar(8)", "NO", "", None, "")      # 类型变了
    del cols[2]                                                               # remark 删了
    refresh.run(w)
    st = {n["id"]: (n["status"], n["reason"]) for n in docs.get(w, T)["notes"]}
    assert st[a][0] == "review" and "int → varchar(8)" in st[a][1]
    assert st[b] == ("review", "字段 remark 已不存在") and st[c][0] == "active"   # 没提到变动字段的条目不受影响
    rep = refresh.change_report(w)["items"][0]
    assert rep["path"] == T and rep["removed"] == ["remark"] and rep["affected"] == [I] and sorted(rep["notes"]) == [a, b]
    assert "[待复核:" in agent.TOOLS["read_doc"].fn(agent.Env(w, "vic"), T)    # 回答时能看到「可能过期」


def test_structure_change_drafts_suggestions_for_business_docs(root, monkeypatch):
    """表结构变了:提到这张表的业务文档交给模型看,可能过期的地方记成待确认的 AI 建议;不改正文,不重复记。"""
    K.boot(config.load("headless", root))
    asked = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete(self, system, user, **k): return "解读"
        def complete_json(self, system, user, schema, **k):
            if "业务文档" not in system:
                return {"items": []}                                               # 系统归类那一问
            asked.append(user)
            hit = "发货规则" in user
            return {"affected": hit, "note": "「状态」一节写 orders.status=2 表示已发货;status 列已删除,新增了 state 列。" if hit else ""}
    K.current().provide("model", Fake(), replace=True)
    w = ws.Workspace(root)
    A, C, T = "业务/订单/发货规则.md", "业务/订单/对账.md", "系统/数据库/shop/orders.md"
    docs.upsert(w, A, "发货规则", "## 状态\n\norders.status=2 表示已发货。\n", "tom", "seed")
    docs.upsert(w, C, "对账", "每天从 orders 表按 id 汇总。\n", "tom", "seed")
    docs.upsert(w, "业务/订单/无关.md", "无关", "这里说的是 reorders 和别的事。\n", "tom", "seed")
    tables = [("orders", "订单表")]
    col = lambda name, typ="int": ("orders", name, typ, "NO", "", None, "")              # noqa: E731
    conn = lambda *names: monkeypatch.setattr(sqltool, "connect", lambda: FakeSchemaConn(tables, [col(n) for n in names]))   # noqa: E731
    conn("id", "status"); assert refresh.run(w)["impacts"] == 0 and not asked            # 第一次生成:没有"变化"
    conn("id", "status", "remark"); assert refresh.run(w)["impacts"] == 0 and not asked  # 只是多了一列:不会让文档过期,不问
    conn("id", "state", "remark")
    r = refresh.run(w)
    assert r["impacts"] == 1 and len(asked) == 2 and not any("无关" in a for a in asked)  # 只看提到这张表的两篇
    assert "删除的字段:status" in asked[0] and "state" in asked[0]
    s = notes.listing(w, "suggest")
    assert len(s) == 1 and s[0]["author"] == "AI" and sorted(s[0]["targets"]) == sorted([A, T]) and "结构变化" in s[0]["reason"]
    assert "status=2 表示已发货" in docs.get(w, A)["body"] and notes.for_docs(w, [A]) == {}   # 正文没动;确认前不算知识
    assert refresh.run(w)["impacts"] == 0 and len(asked) == 2                              # 结构没再变:不再问
    conn("id", "state")
    assert refresh.run(w)["impacts"] == 0 and len(notes.listing(w, "suggest")) == 1        # 还有一条在等确认:不重复记
    notes.confirm(w, s[0]["id"], "tom")
    assert notes.for_docs(w, [A])[A][0]["author"] == "tom" and T in [x["path"] for x in docs.get(w, A)["links"]]   # 确认后成为条目,并连上那张表
