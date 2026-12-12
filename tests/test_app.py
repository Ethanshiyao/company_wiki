"""End-to-end tests for the FastAPI app: login + delete (auth & permission)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("httpx")  # FastAPI TestClient needs httpx
from fastapi.testclient import TestClient  # noqa: E402

from kb import app as kbapp  # noqa: E402
from kb import auth, vcs  # noqa: E402
from kb import workspace as ws  # noqa: E402

pytestmark = pytest.mark.skipif(not vcs.available(), reason="git not installed")

EXP = """\
---
owner: alice
author: alice
source_type: 亲历
date: 2026-05-10
confidence: 高
status: Draft
entities: []
---

## 情境快照
x
"""

GOOD_EXP = """\
---
owner: admin
author: admin
source_type: 亲历
date: 2026-05-10
confidence: 高
status: Draft
entities: []
---

## 情境快照
8 人团队,3000 QPS。

## 关键决策
- 是否缓存 | 选了 Redis 旁路 | 否掉全链路

## 为什么这么决
当时的假设:读多写少。

## 结果
p99 从 220ms 降到 38ms。

## 可复用教训
- [规律] 高频只读且容忍秒级陈旧才上 Redis 旁路缓存
  - [事实] 本项目 p99 从 220ms 降到 38ms
  - 边界: 仅读多写少

## 适用边界
- 前提: 读多写少
- 失效信号: 写比例上升
- 已知不适用: 强一致场景
"""


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("KB_SECRET", raising=False)
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    (tmp_path / "memory/entities.md").write_text("", encoding="utf-8")
    (tmp_path / "经验/订单缓存/").mkdir(parents=True)
    (tmp_path / "经验/订单缓存/经验.md").write_text(EXP, encoding="utf-8")
    vcs.init(tmp_path)
    vcs.snapshot(tmp_path, [], "init", author="seed")
    auth.add_user(tmp_path, "admin", "pw", role="admin")
    auth.add_user(tmp_path, "alice", "pw", role="member")  # owner of 订单缓存
    auth.add_user(tmp_path, "bob", "pw", role="member")
    return TestClient(kbapp.create_app(ws.Workspace(tmp_path))), tmp_path


def test_delete_requires_login(client):
    c, _ = client
    assert c.post("/api/delete", json={"path": "经验/订单缓存/经验.md"}).status_code == 401


def test_delete_permission_member_blocked_admin_allowed(client):
    """删除权限 = owner 本人 或 管理员;普通成员(非 owner)不行。"""
    c, root = client
    # bob (member, not owner) -> 403
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    assert c.post("/api/delete", json={"path": "经验/订单缓存/经验.md"}).status_code == 403
    assert (root / "经验/订单缓存/经验.md").exists()  # still there
    # admin (not owner) -> 200 (管理员可越权删除)
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    assert c.post("/api/delete", json={"path": "经验/订单缓存/经验.md"}).status_code == 200
    assert not (root / "经验/订单缓存").exists()


def test_delete_by_owner_removes_dir_and_commits(client):
    c, root = client
    c.post("/api/login", json={"username": "alice", "password": "pw"})  # owner
    r = c.post("/api/delete", json={"path": "经验/订单缓存/经验.md"})
    assert r.status_code == 200, r.text
    assert not (root / "经验/订单缓存").exists()      # whole dir gone
    # recoverable: the deletion is a git commit, prior content still in history
    log = vcs.history(root, "经验/订单缓存/经验.md")
    assert any("delete" in c2.subject for c2 in log)


def test_trash_lists_and_restores(client):
    c, root = client
    c.post("/api/login", json={"username": "alice", "password": "pw"})  # owner deletes
    # delete
    assert c.post("/api/delete", json={"path": "经验/订单缓存/经验.md"}).status_code == 200
    assert not (root / "经验/订单缓存").exists()
    # shows in trash as the doc unit (dir)
    trash = c.get("/api/deleted").json()["deleted"]
    assert any(x["path"] == "经验/订单缓存" for x in trash)
    # restore
    assert c.post("/api/restore", json={"path": "经验/订单缓存"}).status_code == 200
    assert (root / "经验/订单缓存/经验.md").exists()
    # gone from trash after restore
    trash2 = c.get("/api/deleted").json()["deleted"]
    assert not any(x["path"] == "经验/订单缓存" for x in trash2)


def test_trash_auto_purges_after_30_days(client, monkeypatch):
    """删除满 30 天的文档自动清出垃圾桶,且不再可恢复(返回 410)。"""
    import datetime
    c, root = client
    c.post("/api/login", json={"username": "alice", "password": "pw"})
    today = datetime.date.today()
    fresh = (today - datetime.timedelta(days=3)).isoformat()
    old = (today - datetime.timedelta(days=40)).isoformat()
    # 伪造两条删除历史:一条 3 天前、一条 40 天前
    monkeypatch.setattr(vcs, "deleted_paths", lambda r: [
        ("经验/新删除/经验.md", "a" * 40, fresh),
        ("经验/旧删除/经验.md", "b" * 40, old),
    ])
    paths = {x["path"] for x in c.get("/api/deleted").json()["deleted"]}
    assert "经验/新删除" in paths       # 3 天前的仍可见、可恢复
    assert "经验/旧删除" not in paths    # 满 30 天的已自动清除
    # 已清除的不可恢复
    assert c.post("/api/restore", json={"path": "经验/旧删除"}).status_code == 410


def test_login_bad_password(client):
    c, _ = client
    assert c.post("/api/login", json={"username": "admin", "password": "wrong"}).status_code == 401


def test_status_auto_reviewed_then_draft_on_blocking(client):
    """自动判定:lint 全绿 + 无阻塞问题 → Reviewed;挂上阻塞性开放问题 → 降回 Draft。"""
    from kb import oq
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/良好经验/经验.md"
    (root / "经验" / "良好经验").mkdir(parents=True)
    (root / rel).write_text(GOOD_EXP, encoding="utf-8")
    assert c.get("/api/doc", params={"path": rel}).json()["status"] == "Reviewed"
    oq.new(ws.Workspace(root), root / rel, "还缺个数据?", blocks=True)   # 阻塞性问题
    assert c.get("/api/doc", params={"path": rel}).json()["status"] == "Draft"


def test_freeze_is_status_only_and_edit_reverts_to_draft(client):
    """定稿=状态标记(slug 含空格/括号也行);没有版本下拉/快照;定稿后再改正文 → 状态自动回 Draft。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/NCA 窗口现状 (调研)/经验.md"
    (root / "经验" / "NCA 窗口现状 (调研)").mkdir(parents=True)
    (root / rel).write_text(GOOD_EXP, encoding="utf-8")
    assert c.post("/api/freeze", json={"path": rel}).status_code == 200
    d = c.get("/api/doc", params={"path": rel}).json()
    assert d["status"] == "Frozen" and "versions" not in d and "proposals" not in d
    c.post("/api/save", json={"path": rel, "raw": d["raw"] + "\n补一句\n", "base_hash": d["content_hash"]})
    assert c.get("/api/doc", params={"path": rel}).json()["frontmatter"]["status"] == "Draft"


def test_delete_question_permissions_and_anchor(client):
    """删除提问:owner/发起人/管理员可删,旁人不可;删后正文 OQ 锚点也清掉。"""
    from kb import oq
    c, root = client
    path = "经验/订单缓存/经验.md"                       # owner=alice(无账号)
    qid = oq.new(ws.Workspace(root), root / path, "agent 提的", blocks=False)   # raised_by_user 空
    c.post("/api/login", json={"username": "bob", "password": "pw"})            # member,非 owner、非发起人
    assert c.post("/api/oq/delete", json={"path": path, "qid": qid}).status_code == 403
    # bob 自己提的 → 能删,且正文锚点被清除
    q2 = c.post("/api/oq/new", json={"path": path, "question": "bob 提的"}).json()["qid"]
    assert q2 in (root / path).read_text(encoding="utf-8")
    assert c.post("/api/oq/delete", json={"path": path, "qid": q2}).status_code == 200
    assert q2 not in (root / path).read_text(encoding="utf-8")
    # admin 能删 agent 那条
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    assert c.post("/api/oq/delete", json={"path": path, "qid": qid}).status_code == 200


def test_deposit_requires_owner_or_admin(client):
    """沉淀进文档仅 owner/管理员可操作(权限在 LLM 调用之前就挡)。"""
    from kb import oq
    c, root = client
    path = "经验/订单缓存/经验.md"
    qid = oq.new(ws.Workspace(root), root / path, "补个数?", blocks=False)
    c.post("/api/login", json={"username": "bob", "password": "pw"})   # member,doc owner=alice
    c.post("/api/oq/answer", json={"path": path, "qid": qid, "answer": "42"})  # 作答不限身份
    assert c.post("/api/deposit", json={"path": path, "qid": qid}).status_code == 403  # 非 owner/admin 不能沉淀


def test_default_admin_seeded_and_invite_register(tmp_path, monkeypatch):
    """全新工作区:create_app 种入默认管理员 admin/0086(免首次建号);
    自助注册需正确邀请码 200032,成功即登录为 viewer(只读+问答,不能改知识)。"""
    monkeypatch.delenv("KB_SECRET", raising=False)
    monkeypatch.delenv("KB_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("KB_INVITE_CODE", raising=False)
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    (tmp_path / "memory/entities.md").write_text("", encoding="utf-8")
    vcs.init(tmp_path)
    vcs.snapshot(tmp_path, [], "init", author="seed")
    c = TestClient(kbapp.create_app(ws.Workspace(tmp_path)))

    assert c.post("/api/login", json={"username": "admin", "password": "0086"}).status_code == 200  # 默认管理员
    c.post("/api/logout")
    assert c.post("/api/register", json={"username": "zhao", "password": "pw12",
                                         "invite_code": "wrong"}).status_code == 403   # 邀请码错
    r = c.post("/api/register", json={"username": "zhao", "password": "pw12", "invite_code": "200032"})
    assert r.status_code == 200 and r.json()["role"] == "viewer"                       # 注册成功=viewer
    assert c.get("/api/me").json()["caps"] == ["read", "ask"]
    assert c.post("/api/save", json={"path": "constraints.md", "raw": "x"}).status_code == 403   # 使用者不能改知识
    assert c.get("/api/users").status_code == 403                                      # 也不能管账号
    assert c.get("/api/docs").status_code == 200                                       # 注册即登录(带 cookie)
    assert c.post("/api/register", json={"username": "zhao", "password": "pw12",
                                         "invite_code": "200032"}).status_code == 409   # 重名拒绝


def test_unhandled_error_surfaces_message(client, monkeypatch):
    """A failing LLM call (or any unexpected error) must return a readable detail,
    not an opaque blank 500 — this is the fix for the 起草 HTTP 500."""
    from kb import commands
    c, _ = client
    # TestClient defaults to re-raising server exceptions; turn that off so we
    # observe the JSON response the catch-all handler returns (prod behavior).
    c2 = TestClient(c.app, raise_server_exceptions=False)
    c2.post("/api/login", json={"username": "admin", "password": "pw"})
    monkeypatch.setattr(commands, "draft",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("调用 Claude 失败(model=claude-opus-4-7): NotFoundError")))
    r = c2.post("/api/draft", json={"text": "x", "slug": "t"})
    assert r.status_code == 500
    assert "调用 Claude 失败" in r.json()["detail"]   # real error is visible, not blank


def test_version_diff_shows_per_commit_change(client):
    """版本&diff 页:点某一版要能看到「这一版改了什么」(vs 上一版;根提交 vs 空树)。
    旧 bug:用 git diff HEAD(工作区 vs 已提交),而每次改动都已提交 → 永远空。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    path = "经验/订单缓存/经验.md"
    # 制造第二个版本:编辑保存(会提交)
    base = c.get("/api/doc", params={"path": path}).json()
    raw = base["raw"] + "\n## 关键决策\n选了 Redis 旁路缓存\n"
    assert c.post("/api/save", json={"path": path, "raw": raw, "base_hash": base["content_hash"]}).status_code == 200

    hist = c.get("/api/doc", params={"path": path}).json()["history"]
    assert len(hist) >= 2
    # 最新一版的改动:应包含刚加的内容,而不是"(无改动)"
    latest = c.get("/api/diff", params={"path": path, "rev": hist[0]["rev"]}).json()
    assert "Redis 旁路缓存" in latest["raw"]
    # 根提交(最早一版)vs 空树 = 全文新增,也能正常出 diff
    root_commit = c.get("/api/diff", params={"path": path, "rev": hist[-1]["rev"]}).json()
    assert root_commit["raw"].strip()


def test_restore_to_reverts_content_and_keeps_history(client):
    """还原到历史版本:内容回退,且还原本身是一次新提交(旧版本不丢)。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    path = "经验/订单缓存/经验.md"
    base = c.get("/api/doc", params={"path": path}).json()
    c.post("/api/save", json={"path": path, "raw": base["raw"] + "\n新增内容XYZ\n",
                              "base_hash": base["content_hash"]})
    hist = c.get("/api/doc", params={"path": path}).json()["history"]
    assert len(hist) >= 2
    v1_rev = hist[-1]["rev"]                      # 最早那版(没有 XYZ)

    r = c.post("/api/restore_to", json={"path": path, "rev": v1_rev})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True
    after = c.get("/api/doc", params={"path": path}).json()
    assert "新增内容XYZ" not in after["raw"]       # 内容已回退到 v1
    assert len(after["history"]) >= 3             # 还原=新提交,历史完整保留


def test_restore_to_requires_owner_or_admin(client):
    """还原是文档级有损操作(覆盖当前内容),仅 owner/管理员可做。"""
    c, root = client
    path = "经验/订单缓存/经验.md"                 # owner=alice
    c.post("/api/login", json={"username": "bob", "password": "pw"})  # member,非 owner
    hist = c.get("/api/doc", params={"path": path}).json()["history"]
    r = c.post("/api/restore_to", json={"path": path, "rev": hist[-1]["rev"]})
    assert r.status_code == 403


def test_freeze_requires_owner_or_admin(client):
    """冻结 = owner 具名担保(🟢),仅 owner 本人或管理员可操作(与 merge/delete 一致,回归)。"""
    c, root = client
    path = "经验/订单缓存/经验.md"                 # owner=alice
    c.post("/api/login", json={"username": "bob", "password": "pw"})  # member,非 owner
    assert c.post("/api/freeze", json={"path": path}).status_code == 403  # 403 早于 lint/gate
    c.post("/api/login", json={"username": "alice", "password": "pw"})    # owner 本人可(内容差则卡门禁,非 403)
    assert c.post("/api/freeze", json={"path": path}).status_code != 403


def test_raw_sources_and_note_endpoints(client):
    """原始依据:上传→登记+可下载;/api/doc 带回 sources+note;非 owner 上传/删除/写说明 403。"""
    c, root = client
    path = "经验/订单缓存/经验.md"                 # owner=alice
    # 非 owner(bob)上传 → 403
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    r = c.post("/api/raw/upload", data={"path": path, "note": "x"},
               files={"file": ("试.txt", b"hello", "text/plain")})
    assert r.status_code == 403
    assert c.post("/api/note", json={"path": path, "text": "y"}).status_code == 403
    # owner(alice)上传 + 写说明
    c.post("/api/login", json={"username": "alice", "password": "pw"})
    r = c.post("/api/raw/upload", data={"path": path, "note": "现场纪要"},
               files={"file": ("调研.pdf", b"%PDF fake", "application/pdf")})
    assert r.status_code == 200 and r.json()["entry"]["type"] == "pdf"
    assert c.post("/api/note", json={"path": path, "text": "以主单为准"}).status_code == 200
    # /api/doc 带回 sources + note;可下载原件
    d = c.get("/api/doc", params={"path": path}).json()
    assert any(s["name"] == "调研.pdf" for s in d["sources"]) and d["note"] == "以主单为准"
    dl = c.get("/api/raw/file", params={"path": path, "name": "调研.pdf"})
    assert dl.status_code == 200 and dl.content == b"%PDF fake"
    assert (root / ".kb/raw/经验/订单缓存/调研.pdf").exists()  # 字节进 blob store(git 外)
    # owner 删除
    assert c.post("/api/raw/delete", json={"path": path, "name": "调研.pdf"}).status_code == 200
    assert c.get("/api/doc", params={"path": path}).json()["sources"] == []


def test_chat_history_persists_per_user_and_clears(client):
    """切换文档/刷新后对话不丢:/api/doc 带回 chat_history,且每个用户私有。
    用 save_chat 直接落盘(免 LLM key),走真实 HTTP 路径验证读取与清空。"""
    from kb import commands
    c, root = client
    w = ws.Workspace(root)
    path = "经验/订单缓存/经验.md"

    # admin 与 bob 各自留下不同对话(模拟两个人在同一文档聊过)
    commands.save_chat(w, "admin", path, [{"role": "user", "content": "管理员问的"},
                                          {"role": "assistant", "content": "回管理员"}])
    commands.save_chat(w, "bob", path, [{"role": "user", "content": "bob问的"}])

    # admin 打开文档 -> 只看到自己的历史(切文档再回来即走这条路径)
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    d = c.get("/api/doc", params={"path": path}).json()
    assert [m["content"] for m in d["chat_history"]] == ["管理员问的", "回管理员"]

    # bob 打开同一文档 -> 只看到 bob 自己的(私有隔离)
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    d = c.get("/api/doc", params={"path": path}).json()
    assert [m["content"] for m in d["chat_history"]] == ["bob问的"]

    # bob 清空只影响 bob
    assert c.post("/api/chat/clear", json={"path": path}).status_code == 200
    assert c.get("/api/doc", params={"path": path}).json()["chat_history"] == []
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    assert len(c.get("/api/doc", params={"path": path}).json()["chat_history"]) == 2  # admin 未受影响


def test_roles_viewer_trainer_admin(client):
    """三级角色:存量 member=trainer(能改);admin 把人降为 viewer 后即时生效(只读);账号管理仅 admin。"""
    c, root = client
    path = "经验/订单缓存/经验.md"
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    assert c.get("/api/me").json()["role"] == "trainer"
    base = c.get("/api/doc", params={"path": path}).json()
    assert c.post("/api/save", json={"path": path, "raw": base["raw"] + "\nbob 改\n",
                                     "base_hash": base["content_hash"]}).status_code == 200
    assert c.post("/api/users", json={"username": "x", "password": "pw12"}).status_code == 403
    c.post("/api/logout"); c.post("/api/login", json={"username": "admin", "password": "pw"})
    assert c.post("/api/users", json={"username": "bob", "role": "viewer"}).status_code == 200
    assert {"username": "bob", "role": "viewer"} in c.get("/api/users").json()["users"]
    assert c.post("/api/users", json={"username": "admin", "role": "viewer"}).status_code == 400   # 不能降级最后一个管理员
    c.post("/api/logout"); c.post("/api/login", json={"username": "bob", "password": "pw"})        # 同一 token 格式,角色即时生效
    base = c.get("/api/doc", params={"path": path}).json()
    assert base["body"] and c.get("/api/search", params={"q": "缓存"}).status_code == 200            # 读、搜照常
    assert c.post("/api/save", json={"path": path, "raw": base["raw"], "base_hash": base["content_hash"]}).status_code == 403
    assert c.post("/api/chat/edit", json={"path": path, "text": "把结论改掉"}).status_code == 403


def test_unranked_route_refuses_to_start(tmp_path, monkeypatch):
    """默认拒:权限表里漏掉任何一条路由 → 应用起不来。"""
    from kb import permissions
    (tmp_path / "memory").mkdir(); (tmp_path / "memory/entities.md").write_text("", encoding="utf-8")
    monkeypatch.delitem(permissions.ROUTE_MIN_ROLE, ("POST", "/api/save"))
    with pytest.raises(RuntimeError, match="未定级"):
        kbapp.create_app(ws.Workspace(tmp_path))


def test_pipeline_logs_redacts_and_gates(client, monkeypatch):
    """统一管线:API 调用经 权限→脱敏→模型→会话日志;日志里是模型实际看到的(脱敏后)内容。"""
    import json
    from kb import kernel as K
    c, root = client
    seen = {}

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def tool_turn(self, system, messages, tools, **k):
            seen["prompt"] = messages[0]["content"]
            seen["tools"] = [t["name"] for t in tools]
            return {"text": "答:见 [来源 1]", "tool_calls": [], "content": [], "stop_reason": "end_turn"}

    monkeypatch.setenv("KB_REDACTION_ENFORCE", "1")
    app = kbapp.create_app(ws.Workspace(root))
    K.current().provide("model", Fake(), replace=True)
    c = TestClient(app)
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    r = c.post("/api/ask", json={"q": "缓存 服务器 10.20.30.40 联系 a.b@corp.com 账号 1410934254313483"})
    assert r.status_code == 200 and r.json()["answer"].startswith("答")
    assert "10.20.30.40" not in seen["prompt"] and "a.b@corp.com" not in seen["prompt"] and "1410934254313483" not in seen["prompt"]
    assert "[REDACTED:ip]" in seen["prompt"]
    assert "edit_doc" in seen["tools"]                                    # bob 是 trainer
    lines = [json.loads(x) for x in (root / ".kb/sessions/bob/ask.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [x["type"] for x in lines] == ["session.model_request", "session.model_response"]
    assert lines[0]["user"] == "bob" and lines[0]["origin"] == "web" and lines[0]["data"]["redaction_hits"]["ip"] == 1
    assert "10.20.30.40" not in json.dumps(lines[0], ensure_ascii=False)
    vcs.snapshot(root, [], "add everything", author="x")                 # 即使 git add -A,会话/账号/密钥也不进 git
    assert not vcs._git(root, "ls-files", ".kb", check=False).strip()


def test_agent_loop_edit_by_trainer_and_denied_for_viewer(client):
    """agent loop:训练者对话改知识 —— 模型调 edit_doc 工具 → 写入并提交(署名=本人),工具调用进会话日志;
    使用者(viewer)拿不到 edit_doc,硬调也被 tool.pre 拒绝。"""
    import json
    from kb import agent, kernel as K
    c, root = client
    path = "经验/订单缓存/经验.md"
    turns = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def tool_turn(self, system, messages, tools, **k):
            turns.append([t["name"] for t in tools])
            if len(turns) == 1:
                return {"text": "", "content": [{"type": "text", "text": "改"}], "stop_reason": "tool_use", "tool_calls": [
                    {"id": "t1", "name": "edit_doc", "input": {"path": path, "old": "## 情境快照\nx", "new": "## 情境快照\n新情境"}},
                    {"id": "t2", "name": "edit_doc", "input": {"path": path, "old": "不存在的原文", "new": "y"}},
                    {"id": "t3", "name": "read_doc", "input": {"path": ".kb/users.yaml"}}]}
            assert messages[-1]["content"][1]["is_error"] and messages[-1]["content"][2]["is_error"]   # 失败反馈给了模型
            return {"text": "已改", "tool_calls": [], "content": [], "stop_reason": "end_turn"}

    app = kbapp.create_app(ws.Workspace(root))
    K.current().provide("model", Fake(), replace=True)
    c = TestClient(app)
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    r = c.post("/api/chat/edit", json={"path": path, "text": "把情境改成新情境"}).json()
    assert r["reply"] == "已改" and r["edited"] == 1 and r["steps"] == 2
    assert "新情境" in (root / path).read_text(encoding="utf-8")
    assert vcs.history(root, path)[0].author == "bob"
    hist = c.get("/api/doc", params={"path": path}).json()["chat_history"]
    assert [m["role"] for m in hist] == ["user", "assistant"] and hist[1]["edited"] == 1
    sid = commands_session(path)
    types = [json.loads(x)["type"] for x in (root / f".kb/sessions/bob/{sid}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert types.count("session.tool_call") == 3 and types.count("session.tool_result") == 3
    # viewer:工具表里没有 edit_doc;即便模型硬调也被拒
    auth.set_role(root, "bob", "viewer")
    tok = K.CALL_CTX.set(K.CallCtx(user="bob", role="viewer", origin="web"))
    try:
        turns.clear()
        out = agent.run(ws.Workspace(root), "s", [{"role": "user", "content": "q"}], purpose="ask", session="ask")
    finally:
        K.CALL_CTX.reset(tok)
    assert "edit_doc" not in turns[0] and out["edits"] == []
    assert "新情境\n" in (root / path).read_text(encoding="utf-8") and "y" not in out["text"]


def commands_session(path):
    from kb import commands
    return commands._session_id(path)
