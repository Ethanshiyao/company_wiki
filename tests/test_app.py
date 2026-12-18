"""HTTP 层:三级角色、默认拒、统一管线(脱敏 + 会话日志)、对话修改。"""
import json
import re

import pytest
from fastapi.testclient import TestClient

from conftest import events, seed

from kb import app as kbapp
from kb import auth, docs
from kb import kernel as K
from kb import workspace as ws

DOC = "订单/限流.md"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    w = ws.init(tmp_path)
    seed(w, {DOC: "---\ntitle: 限流\nowner: tom\n---\n# 限流\n\n令牌桶,每秒 500。\n"})
    for name, role in [("vic", "viewer"), ("tom", "trainer"), ("boss", "admin")]:
        auth.add_user(tmp_path, name, "pw12", role=role)
    return w


def client(w, who=None):
    c = TestClient(kbapp.create_app(w))
    if who:
        assert c.post("/api/login", json={"username": who, "password": "pw12"}).status_code == 200
    return c


def fake_model(replies):
    """按顺序吐出 tool_turn 结果;记录模型看到的每次请求。"""
    seen = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete(self, *a, **k): return "摘要"
        def complete_json(self, system, user, schema, **k):      # 答案板
            return {"title": "限流阈值", "cards": [{"src": 1, "label": "限流规则", "note": "给出每秒 500 的阈值"}, {"src": 99, "label": "x", "note": ""}],
                    "links": [{"from": 1, "to": 99}], "followups": ["超限会怎样?", "在哪里配置?"]}
        def tool_turn(self, system, messages, tools, **k):
            seen.append({"system": system, "messages": messages, "tools": [t["name"] for t in tools]})
            return replies.pop(0)

    K.current().provide("model", Fake(), replace=True)
    return seen


def done(text):
    return {"text": text, "tool_calls": [], "content": [], "usage_tokens": 10}


def test_viewer_reads_but_cannot_write(setup):
    c = client(setup, "vic")
    assert c.get("/api/me").json()["caps"] == ["read", "ask"]
    assert c.get("/api/tree").json()["docs"][0]["path"] == DOC
    d = c.get("/api/doc", params={"path": DOC}).json()
    assert "令牌桶" in d["body"]
    assert c.get("/api/search", params={"q": "令牌桶"}).json()["hits"]
    for url, body in [("/api/save", {"path": DOC, "body": "x"}), ("/api/doc/new", {"folder": "订单", "title": "t"}),
                      ("/api/doc/delete", {"path": DOC}), ("/api/folder/new", {"path": "x"})]:
        assert c.post(url, json=body).status_code == 403, url
    assert c.get("/api/deleted").status_code == 403 and c.get("/api/users").status_code == 403
    assert c.post("/api/chat", json={"path": DOC, "text": "改", "mode": "edit"}).status_code == 403
    assert c.post("/api/ask", json={"q": "改", "mode": "edit"}).status_code == 403          # 首页问答同样没有训练模式


def test_trainer_writes_and_admin_manages_users(setup):
    c = client(setup, "tom")
    d = c.get("/api/doc", params={"path": DOC}).json()
    r = c.post("/api/save", json={"path": DOC, "body": d["body"] + "补充\n", "base_hash": d["content_hash"]})
    assert r.status_code == 200
    stale = c.post("/api/save", json={"path": DOC, "body": "覆盖", "base_hash": d["content_hash"]})
    assert stale.status_code == 409 and "补充" in stale.json()["current"]["body"]
    assert c.post("/api/users", json={"username": "x", "password": "pw12"}).status_code == 403
    a = client(setup, "boss")
    assert a.post("/api/users", json={"username": "tom", "role": "viewer"}).status_code == 200
    assert c.post("/api/save", json={"path": DOC, "body": "x", "base_hash": ""}).status_code == 403   # 降级即时生效


def test_register_with_company_email(setup, monkeypatch):
    c = client(setup)
    assert c.post("/api/register/code", json={"email": "z@tolead.com"}).status_code == 503        # 没配发信
    for k, v in {"KB_SMTP_HOST": "smtp.test", "KB_SMTP_USER": "kb@tolead.com", "KB_SMTP_PASSWORD": "x"}.items():
        monkeypatch.setenv(k, v)
    sent = []
    monkeypatch.setattr(kbapp.mailer, "send", lambda cfg, to, subject, body: sent.append((to, body)))
    c = client(setup)
    assert c.post("/api/register/code", json={"email": "z@gmail.com"}).status_code == 400          # 不是公司邮箱
    assert c.post("/api/register/code", json={"email": " Zed@ToLead.com "}).status_code == 200
    to, body = sent[-1]
    code = next(w for w in body.replace(",", " ").split() if w.isdigit() and len(w) == 6)
    assert to == "zed@tolead.com" and c.post("/api/register/code", json={"email": "zed@tolead.com"}).status_code == 400  # 冷却
    r = c.post("/api/register", json={"email": "zed@tolead.com", "code": "000000" if code != "000000" else "1", "password": "longpass1"})
    assert r.status_code == 400
    assert c.post("/api/register", json={"email": "zed@tolead.com", "code": code, "password": "short"}).status_code == 400
    r = c.post("/api/register", json={"email": "zed@tolead.com", "code": code, "password": "longpass1"})
    assert r.status_code == 200 and r.json()["role"] == "viewer" and c.get("/api/me").json()["user"] == "zed@tolead.com"
    # 一个邮箱只能注册一个账号(大小写不同也算同一个)
    assert c.post("/api/register/code", json={"email": "ZED@tolead.com"}).status_code == 409
    # 邮箱登录不分大小写;退出后旧 cookie 在服务器端失效
    c2 = client(setup)
    assert c2.post("/api/login", json={"username": "Zed@TOLEAD.com", "password": "longpass1"}).status_code == 200
    stolen = c2.cookies.get("kb_session")
    c2.post("/api/logout")
    c3 = client(setup); c3.cookies.set("kb_session", stolen)
    assert c3.get("/api/me").status_code == 401


def test_admin_force_logout(setup):
    v = client(setup, "vic")
    a = client(setup, "boss")
    assert next(u for u in a.get("/api/users").json()["users"] if u["username"] == "vic")["sessions"] == 1
    assert v.post("/api/users/logout", json={"username": "boss"}).status_code == 403              # 只有管理员能踢人
    assert a.post("/api/users/logout", json={"username": "vic"}).json()["revoked"] == 1
    assert v.get("/api/me").status_code == 401


def test_unranked_route_refuses_to_start(setup, monkeypatch):
    from kb import permissions
    monkeypatch.delitem(permissions.ROUTE_MIN_ROLE, ("POST", "/api/save"))
    with pytest.raises(RuntimeError, match="未定级"):
        kbapp.create_app(setup)


def test_ask_is_redacted_and_logged(setup, monkeypatch):
    monkeypatch.setenv("KB_REDACTION_ENFORCE", "1")
    c = client(setup, "vic")
    seen = fake_model([done("每秒 500 [来源 1]")])
    r = c.post("/api/ask", json={"q": "令牌桶 服务器 10.20.30.40 联系 a.b@corp.com 账号 1410934254313483"},
               headers={"X-Forwarded-For": "203.0.113.9", "User-Agent": "UA-probe-77"}).json()
    sent = json.dumps(seen, ensure_ascii=False)                              # 发给模型的全部内容(系统提示、消息、工具)
    assert "203.0.113.9" not in sent and "UA-probe-77" not in sent and not re.search(r"\bvic\b", sent)   # 不带来访 IP、请求头、账号
    assert r["answer"].startswith("每秒 500") and r["sources"][0]["path"] == DOC
    prompt = seen[0]["messages"][0]["content"]
    assert "10.20.30.40" not in prompt and "a.b@corp.com" not in prompt and "1410934254313483" not in prompt
    assert "edit_doc" not in seen[0]["tools"]                              # 使用者看不到改文档工具
    lines = events(setup.root, "vic", "ask")
    assert [x["type"] for x in lines] == ["session.user_message"] + ["session.model_request", "session.model_response"] * 2   # 提问 + 回答 + 答案板
    assert lines[1]["data"]["redaction_hits"]["ip"] == 1 and "10.20.30.40" not in json.dumps(lines, ensure_ascii=False)


def test_chat_edit_by_trainer(setup):
    c = client(setup, "tom")
    seen = fake_model([
        {"text": "", "content": [], "tool_calls": [{"id": "t1", "name": "edit_doc",
                                                     "input": {"path": DOC, "old": "每秒 500", "new": "每秒 800"}}]},
        done("已把限流改为每秒 800"),
    ])
    r = c.post("/api/chat", json={"path": DOC, "text": "把限流改成 800", "mode": "edit"}).json()
    assert r["edited"] == 1 and "800" in docs.get(setup, DOC)["body"]
    assert docs.history(setup, DOC)[0]["author"] == "tom"
    assert "edit_doc" in seen[0]["tools"] and "每秒 500" in seen[0]["system"]        # 文档正文进了上下文
    hist = c.get("/api/doc", params={"path": DOC}).json()["chat_history"]
    assert [m["role"] for m in hist] == ["user", "assistant"] and hist[1]["edited"] == 1


def test_chat_ask_mode_never_edits(setup):
    c = client(setup, "tom")
    seen = fake_model([done("限流是每秒 500")])
    c.post("/api/chat", json={"path": DOC, "text": "限流多少?"})
    assert "edit_doc" not in seen[0]["tools"]                              # 训练者在问答模式也拿不到


def test_home_board_query_vs_train(setup):
    c = client(setup, "boss")                                              # 管理员也有训练模式
    seen = fake_model([done("限流是每秒 500")])
    c.post("/api/ask", json={"q": "限流多少?"})
    assert "edit_doc" not in seen[0]["tools"]                              # 查询模式:只读
    seen = fake_model([
        {"text": "", "content": [], "tool_calls": [{"id": "t1", "name": "edit_doc",
                                                     "input": {"path": DOC, "old": "每秒 500", "new": "每秒 900"}}]},
        done("已改"),
    ])
    r = c.post("/api/ask", json={"q": "限流调到 900", "mode": "edit"}).json()
    assert r["edits"] and "900" in docs.get(setup, DOC)["body"]
    assert "edit_doc" in seen[0]["tools"] and "训练" in seen[0]["system"]
    assert docs.history(setup, DOC)[0]["author"] == "boss"


def test_ask_stream_and_follow_up(setup):
    c = client(setup, "vic")
    seen = fake_model([
        {"text": "", "tool_calls": [{"id": "t1", "name": "search_kb", "input": {"query": "令牌桶"}}],
         "content": [{"type": "tool_use", "id": "t1", "name": "search_kb", "input": {"query": "令牌桶"}}], "usage_tokens": 10},
        done("每秒 500 [来源 1]")])
    r = c.post("/api/ask", json={"q": "限流多少?", "stream": True,
                                 "history": [{"q": "令牌桶是什么", "a": "一种限流算法"}]})
    assert r.headers["content-type"].startswith("application/x-ndjson")
    evs = [json.loads(x) for x in r.text.splitlines()]
    assert [e["t"] for e in evs] == ["step", "tool", "step", "tool", "done"] and evs[1]["name"] == "search_kb"
    assert evs[3]["name"] == "answer_board" and evs[-1]["data"]["answer"].startswith("每秒 500")
    b = evs[-1]["data"]["board"]                     # 越界的出处和指向它的连线被丢掉
    assert b["title"] == "限流阈值" and [c["label"] for c in b["cards"]] == ["限流规则"] and b["links"] == [] and len(b["followups"]) == 2
    first = seen[0]["messages"]                      # 追问:前一轮问答在当前问题之前
    assert [m["role"] for m in first] == ["user", "assistant", "user"] and first[1]["content"] == "一种限流算法"
    # 使用者在流里请求训练模式:流开始前就 403
    assert c.post("/api/ask", json={"q": "x", "mode": "edit", "stream": True}).status_code == 403


def test_prompt_cache_breakpoints():
    from kb.providers.model_anthropic import _cache_tail, _cached_system
    assert _cached_system("S")[0]["cache_control"] == {"type": "ephemeral"}
    msgs = [{"role": "user", "content": "q"}, {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "r"}]}]
    out = _cache_tail(msgs)
    assert out[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in msgs[-1]["content"][-1]          # 不改调用方的列表
    assert _cache_tail([{"role": "user", "content": "q"}])[0]["content"][0]["cache_control"]


def test_api_key_access(setup):
    t = client(setup, "tom")
    k = t.post("/api/keys", json={"name": "脚本"}).json()
    assert k["key"].startswith("kbk_") and t.get("/api/keys").json()["keys"][0]["name"] == "脚本"
    b = client(setup); b.headers["Authorization"] = "Bearer " + k["key"]
    assert b.get("/api/me").json()["user"] == "tom"                                   # 密钥代表本人
    d = b.get("/api/doc", params={"path": DOC}).json()
    assert b.post("/api/save", json={"path": DOC, "body": d["body"] + "API 补充\n", "base_hash": d["content_hash"]}).status_code == 200
    assert b.get("/api/users").status_code == 403                                      # 权限 = 角色
    assert "Bearer" in b.get("/api/apidoc").json()["body"]
    assert b.post("/api/keys", json={"name": "偷偷再建一把"}).status_code == 403            # 密钥不能自己生成新密钥
    boss = client(setup, "boss"); bk = boss.post("/api/keys", json={"name": "运维"}).json()
    bb = client(setup); bb.headers["Authorization"] = "Bearer " + bk["key"]
    assert bb.get("/api/users").status_code == 200                                     # 管理员密钥能看看板
    assert bb.post("/api/users", json={"username": "evil", "password": "evilpass1", "role": "admin"}).status_code == 403
    assert bb.post("/api/users/delete", json={"username": "vic"}).status_code == 403   # 账号管理只能网页登录后做
    v = client(setup, "vic"); vk = v.post("/api/keys", json={"name": "x"}).json()
    vb = client(setup); vb.headers["Authorization"] = "Bearer " + vk["key"]
    assert vb.post("/api/save", json={"path": DOC, "body": "x", "base_hash": ""}).status_code == 403   # 使用者的密钥不能写
    assert t.post("/api/keys/delete", json={"id": vk["id"]}).status_code == 404        # 删不了别人的
    bad = client(setup); bad.headers["Authorization"] = "Bearer kbk_nope"
    assert bad.get("/api/me").status_code == 401
    assert t.post("/api/keys/delete", json={"id": k["id"]}).status_code == 200
    assert b.get("/api/me").status_code == 401                                         # 删掉即失效
    client(setup, "boss").post("/api/users/logout", json={"username": "vic"})
    assert vb.get("/api/me").status_code == 401                                        # 管理员下线连密钥一起作废


def test_admin_user_dashboard(setup):
    fake_model([done("每秒 500 [来源 1]")])
    client(setup, "vic").post("/api/ask", json={"q": "限流多少?"})
    t = client(setup, "tom")
    d = t.get("/api/doc", params={"path": DOC}).json()
    t.post("/api/save", json={"path": DOC, "body": d["body"] + "\n补充", "base_hash": d["content_hash"]})
    assert client(setup, "vic").get("/api/users").status_code == 403
    users = {u["username"]: u for u in client(setup, "boss").get("/api/users").json()["users"]}
    assert users["vic"]["asks"] == 1 and users["vic"]["last_seen"] and users["tom"]["edits"] == 1
    assert users["boss"]["sessions"] >= 1 and users["vic"]["role"] == "viewer"
    created = users["vic"]["created_at"]
    client(setup, "boss").post("/api/users", json={"username": "vic", "password": "newpass1", "role": "viewer"})
    assert next(u for u in client(setup, "boss").get("/api/users").json()["users"] if u["username"] == "vic")["created_at"] == created


def test_follow_up_joins_running_answer(setup):
    from kb import agent
    c = client(setup, "vic")
    seen = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete_json(self, *a, **k): raise RuntimeError("no board")
        def tool_turn(self, system, messages, tools, **k):
            seen.append(messages)
            n = len(seen)
            if n == 1:                                   # 第一步还在查:用户补了一句
                assert agent.inject("vic", "r1", "只看 WMS 的") and not agent.inject("tom", "r1", "别人的运行")
                return {"text": "", "tool_calls": [{"id": "t1", "name": "search_kb", "input": {"query": "限流"}}],
                        "content": [{"type": "tool_use", "id": "t1", "name": "search_kb", "input": {"query": "限流"}}]}
            if n == 2:                                   # 写完回答的同时又补了一句:不收尾,接着处理
                assert "只看 WMS 的" in json.dumps(messages[-1], ensure_ascii=False)
                agent.inject("vic", "r1", "顺便说下超限怎么办")
                return done("草稿")
            assert "顺便说下超限怎么办" in json.dumps(messages[-1], ensure_ascii=False)
            return done("WMS 每秒 500,超限返回 429 [来源 1]")

    K.current().provide("model", Fake(), replace=True)
    r = c.post("/api/ask", json={"q": "限流多少?", "run": "r1"}).json()
    assert r["answer"].startswith("WMS 每秒 500") and len(seen) == 3
    assert c.post("/api/ask/inject", json={"run": "r1", "text": "晚了"}).json()["ok"] is False   # 已答完:前端改成排队


def test_chat_uploads_reach_model_and_trainer_can_file_them(setup):
    """对话里带文件:图片给模型看、zip 给文字;只有本人取得到;训练者让 AI 存成附件,使用者那一轮没有这个工具。"""
    import io, zipfile
    v, t = client(setup, "vic"), client(setup, "tom")
    path = t.get("/api/tree").json()["docs"][0]["path"]
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("说明.txt", "退款超过 30 天要主管审批")
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    up = lambda c, name, data: c.post("/api/upload", files={"file": (name, data)}).json()["id"]   # noqa: E731
    seen = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete_json(self, *a, **k): raise RuntimeError("no board")
        def tool_turn(self, system, messages, tools, **k):
            seen.append((messages, {x["name"] for x in tools}))
            if len(seen) == 2:                                  # 训练者那一轮:让它存附件
                call = {"id": "t1", "name": "attach_upload", "input": {"name": "图.png", "path": path}}
                return {"text": "", "tool_calls": [call], "content": [{"type": "tool_use", **call}]}
            return done("好")

    K.current().provide("model", Fake(), replace=True)
    tid = up(t, "图.png", png)
    assert v.post("/api/ask", json={"q": "看看", "files": [up(v, "材料.zip", z.getvalue()), tid]}).json()["answer"] == "好"
    msgs, tools = seen[0]
    last = msgs[-1]["content"]
    assert "主管审批" in json.dumps(last, ensure_ascii=False) and not any(b["type"] == "image" for b in last)   # 别人的文件 id 取不到
    assert "attach_upload" not in tools
    assert t.post("/api/ask", json={"q": "存到这篇", "mode": "edit", "files": [tid]}).json()["edits"][0]["path"] == path
    assert any(b["type"] == "image" for b in seen[1][0][-1]["content"]) and "attach_upload" in seen[1][1]
    assert [a["name"] for a in t.get("/api/doc", params={"path": path}).json()["attachments"]] == ["图.png"]
    assert v.post("/api/upload", files={"file": ("空.txt", b"")}).status_code == 400


def test_apidoc_only_shows_own_role(setup):
    v = client(setup, "vic").get("/api/apidoc").json()["body"]
    t = client(setup, "tom").get("/api/apidoc").json()["body"]
    a = client(setup, "boss").get("/api/apidoc").json()["body"]
    assert "/api/ask" in v and "/api/save" not in v and "/api/users" not in v and "训练者接口" not in v
    assert "/api/save" in t and "/api/users/delete" not in t and "管理员 `admin`" not in t
    assert "/api/save" in a and "/api/users/delete" in a
    assert "<!--" not in v + t + a and "**使用者**" in v and "**管理员**" in a
    heads = [int(x) for x in re.findall(r"^## (\d+)\. ", v, flags=re.M)]
    assert heads == list(range(1, len(heads) + 1))                         # 删节后重新编号,不跳号


def test_graph_cached_by_version_and_gzipped(setup, monkeypatch):
    c = client(setup, "vic")
    calls = []
    real = kbapp.docs.graph
    monkeypatch.setattr(kbapp.docs, "graph", lambda w: calls.append(1) or real(w))
    r = c.get("/api/graph")
    assert r.status_code == 200 and r.json()["nodes"] and r.headers["content-encoding"] == "gzip"
    et = r.headers["etag"]
    assert c.get("/api/graph", headers={"If-None-Match": et}).status_code == 304
    c.get("/api/graph"); assert len(calls) == 1                        # 没人改过:不重算
    client(setup, "tom").post("/api/save", json={"path": DOC, "body": "# 限流\n改了\n", "base_hash": c.get("/api/doc", params={"path": DOC}).json()["content_hash"]})
    r2 = c.get("/api/graph", headers={"If-None-Match": et})
    assert r2.status_code == 200 and r2.headers["etag"] != et and len(calls) == 2


def test_avatar_upload(setup):
    import base64 as b64
    v = client(setup, "vic")
    assert v.get("/api/avatar", params={"u": "vic"}).status_code == 404
    png = b64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    assert v.post("/api/avatar", json={"data": "data:image/png;base64," + png}).status_code == 200
    r = client(setup, "tom").get("/api/avatar", params={"u": "vic"})          # 别人能看到
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content.startswith(b"\x89PNG")
    assert v.post("/api/avatar", json={"data": "data:image/svg+xml;base64," + png}).status_code == 400   # 不收 SVG
    assert v.post("/api/avatar", json={"data": "data:image/png;base64," + "A" * 70000}).status_code == 400
    assert v.get("/api/avatar", params={"u": "vic"}).status_code == 200        # 失败的上传不影响原头像
    v.post("/api/avatar", json={"data": ""})
    assert v.get("/api/avatar", params={"u": "vic"}).status_code == 404


def test_login_with_email_prefix(setup):
    from kb import auth as A
    A.add_user(setup.root, "ann@tolead.com", "pw12", role="viewer")
    c = client(setup)
    assert c.post("/api/login", json={"username": "Ann", "password": "pw12"}).json()["user"] == "ann@tolead.com"
    assert c.post("/api/login", json={"username": "vic", "password": "pw12"}).status_code == 200      # 非邮箱账号照旧
    assert c.post("/api/login", json={"username": "ann", "password": "bad"}).status_code == 401


def test_notes_api_roles(setup):
    v, t = client(setup, "vic"), client(setup, "tom")
    path = t.get("/api/tree").json()["docs"][0]["path"]
    assert v.post("/api/note", json={"targets": [path], "body": "x"}).status_code == 403      # 使用者只能看
    nid = t.post("/api/note", json={"targets": [path], "body": "这里的金额单位是分"}).json()["id"]
    assert t.post("/api/note", json={"targets": ["没有.md"], "body": "x"}).status_code == 400
    d = v.get("/api/doc", params={"path": path}).json()
    assert [n["id"] for n in d["notes"]] == [nid] and v.get("/api/notes").json()["notes"][0]["body"] == "这里的金额单位是分"
    assert v.post("/api/note/status", json={"id": nid, "status": "void"}).status_code == 403
    assert t.post("/api/note/status", json={"id": nid, "status": "void"}).status_code == 200
    assert v.get("/api/notes", params={"status": "active"}).json()["notes"] == []
    from kb import notes                                                                      # AI 建议和知识缺口:只有训练者看得到、能处理
    notes.flag(setup, [path], "金额单位", "金额单位可能是分", "样本值都是整数")
    assert t.get("/api/notes/pending").json() == {"suggest": 1, "review": 0, "gaps": 1} and v.get("/api/notes/pending").status_code == 403
    assert v.get("/api/notes").json()["gaps"] == [] and "suggest" not in {n["status"] for n in v.get("/api/notes").json()["notes"]}
    assert "suggest" not in {n["status"] for n in v.get("/api/doc", params={"path": path}).json()["notes"]}
    sid = t.get("/api/notes", params={"status": "suggest"}).json()["notes"][0]["id"]
    assert v.post("/api/note/confirm", json={"id": sid}).status_code == 403
    assert t.post("/api/note/confirm", json={"id": sid, "body": "金额单位是分"}).status_code == 200
    d = v.get("/api/doc", params={"path": path}).json()
    assert [(n["author"], n["body"]) for n in d["notes"] if n["status"] == "active"] == [("tom", "金额单位是分")]
    assert t.get("/api/notes").json()["gaps"] == [] and t.post("/api/note/confirm", json={"id": sid}).status_code == 400


def test_mcp_endpoint_for_external_agents(setup):
    """别人的 agent 通过 /mcp 查询和修改知识:只认 API 密钥,工具和权限跟着角色走,走的是网页接口的同一套函数。"""
    def keyed(who):
        c = client(setup); c.headers["Authorization"] = "Bearer " + client(setup, who).post("/api/keys", json={"name": "agent"}).json()["key"]
        return c
    rpc = lambda c, method, params=None, i=1: c.post("/mcp", json={"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}})  # noqa: E731
    call = lambda c, name, **args: rpc(c, "tools/call", {"name": name, "arguments": args}).json()                                    # noqa: E731
    text = lambda r: r["result"]["content"][0]["text"]                                                                                # noqa: E731
    v, t = keyed("vic"), keyed("tom")
    assert client(setup).post("/mcp", json={}).status_code == 401 and client(setup, "tom").post("/mcp", json={}).status_code == 401   # 没密钥、只有网页登录态都不行
    init = rpc(v, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}).json()["result"]
    assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"] and init["serverInfo"]["name"] == "company-wiki"
    assert rpc(v, "initialize", {"protocolVersion": "2099-01-01"}).json()["result"]["protocolVersion"] == "2025-11-25"                # 不认识的版本:给我们最新的
    assert v.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202                           # 通知不回内容
    assert rpc(v, "ping").json()["result"] == {} and rpc(v, "resources/list").json()["error"]["code"] == -32601
    names = lambda c: [x["name"] for x in rpc(c, "tools/list").json()["result"]["tools"]]                                             # noqa: E731
    assert names(v) == ["ask_kb", "search_kb", "read_doc"] and names(t)[3:] == ["save_note", "train_kb", "save_doc"]                  # 使用者看不到写工具
    assert DOC in text(call(v, "search_kb", query="令牌桶"))
    seen = fake_model([done("每秒 500 [来源 1]")])
    assert "每秒 500" in text(call(v, "ask_kb", question="限流阈值是多少?")) and "edit_doc" not in seen[0]["tools"]                    # 查询:只读工具
    assert call(v, "save_note", targets=[DOC], body="x")["error"]["code"] == -32602                                                   # 使用者调写工具:当它不存在
    assert "#1" in text(call(t, "save_note", targets=[DOC], body="阈值按租户算"))
    read = text(call(t, "read_doc", path=DOC))
    assert "令牌桶" in read and "人工补充" in read and "阈值按租户算" in read                                                          # 读到的是文档 + 人工补充
    assert "tom" not in read and "tom" not in text(call(v, "search_kb", query="阈值按租户算")) and "条目 #1 · 20" in read             # 记录人账号不带给对方的模型
    boom = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Access denied for user 'kb'@'10.0.0.8'"))                              # noqa: E731
    real, docs.get = docs.get, boom
    try:
        leak = call(t, "read_doc", path=DOC)["result"]
    finally:
        docs.get = real
    assert leak["isError"] and "10.0.0.8" not in leak["content"][0]["text"]                                                           # 意外错误的原文不外传
    h = read.split("content_hash: ")[1].split("\n")[0]
    assert "已保存" in text(call(t, "save_doc", path=DOC, body="# 限流\n\n令牌桶,每秒 800。\n", base_hash=h))
    stale = call(t, "save_doc", path=DOC, body="覆盖别人的", base_hash=h)
    assert stale["result"]["isError"] and "800" in docs.get(setup, DOC)["body"]                                                        # 版本对不上:不覆盖
    assert call(t, "read_doc", path="没有.md")["result"]["isError"] and call(t, "read_doc")["result"]["isError"]                       # 出错放进结果里,对面的模型能看到原因
    seen = fake_model([done("已按要求修改")])
    assert "已按要求修改" in text(call(t, "train_kb", instruction="把阈值改成 800")) and "edit_doc" in seen[0]["tools"]                 # 训练:带写工具
