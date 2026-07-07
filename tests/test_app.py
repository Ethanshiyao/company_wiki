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


def test_version_browsing_snapshots(client):
    """冻结后可按版本浏览:每个冻结版是只读快照,正文/状态各自定格;当前版可编辑。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/版本测试/经验.md"
    (root / "经验" / "版本测试").mkdir(parents=True)
    (root / rel).write_text(GOOD_EXP, encoding="utf-8")

    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "1"   # v1
    d = c.get("/api/doc", params={"path": rel}).json()
    c.post("/api/save", json={"path": rel, "raw": d["raw"] + "\n## 额外段v2\nv2 新增\n",
                              "base_hash": d["content_hash"]})
    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "2"   # v2

    cur = c.get("/api/doc", params={"path": rel}).json()
    assert cur["versions"] == ["current", "v2", "v1"] and cur["read_only"] is False
    v1 = c.get("/api/doc", params={"path": rel, "version": "v1"}).json()
    assert v1["read_only"] is True and v1["status"] == "Frozen" and "额外段v2" not in v1["raw"]
    v2 = c.get("/api/doc", params={"path": rel, "version": "v2"}).json()
    assert v2["read_only"] is True and "额外段v2" in v2["raw"]                   # v2 快照含新段


def test_slug_with_spaces_parens_merges_and_freezes(client):
    """slug 含空格/括号(git tag 非法字符)时,合并/冻结不报 'not a valid tag name'(回归)。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/NCA 窗口现状 (调研)/经验.md"
    (root / "经验" / "NCA 窗口现状 (调研)").mkdir(parents=True)
    (root / rel).write_text(GOOD_EXP, encoding="utf-8")
    assert c.post("/api/merge", json={"path": rel}).status_code == 200            # 原 bug 在此报错
    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "1"      # 冻结也 OK
    d = c.get("/api/doc", params={"path": rel}).json()
    assert "v1" in d["versions"]
    assert c.get("/api/doc", params={"path": rel, "version": "v1"}).json()["read_only"] is True


def test_fork_from_old_version_makes_subversion(client):
    """选旧版继续编辑→分支:从 v1 分叉,工作副本切到 v1 内容,冻结产出 v1.1(小版本),再冻结 v1.2。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/分支测试/经验.md"
    (root / "经验" / "分支测试").mkdir(parents=True)
    (root / rel).write_text(GOOD_EXP, encoding="utf-8")
    c.post("/api/freeze", json={"path": rel})                                    # v1
    d = c.get("/api/doc", params={"path": rel}).json()
    c.post("/api/save", json={"path": rel, "raw": d["raw"] + "\nMAIN线改动\n", "base_hash": d["content_hash"]})
    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "2"     # v2(主线)

    # 从 v1 分叉(v1 不是最新主版本 → 进分支)
    assert c.post("/api/fork", json={"path": rel, "version": "1"}).json()["fork_base"] == "1"
    cur = c.get("/api/doc", params={"path": rel}).json()
    assert cur["fork_base"] == "1" and "MAIN线改动" not in cur["raw"]             # 工作副本=v1 内容(无主线改动)
    assert cur["next_version"] == "1.1"                                           # 冻结将出 v1.1
    c.post("/api/save", json={"path": rel, "raw": cur["raw"] + "\n分支改动\n", "base_hash": cur["content_hash"]})
    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "1.1"   # 分支冻结 → v1.1
    # 继续在分支上 → v1.2
    d2 = c.get("/api/doc", params={"path": rel}).json()
    assert d2["fork_base"] == "1.1" and d2["next_version"] == "1.2"
    c.post("/api/save", json={"path": rel, "raw": d2["raw"] + "\n再改\n", "base_hash": d2["content_hash"]})
    assert c.post("/api/freeze", json={"path": rel}).json()["version"] == "1.2"
    # 版本下拉含 v2 / v1.2 / v1.1 / v1;切回主线最新(v2)→ 不再是分支
    assert c.post("/api/fork", json={"path": rel, "version": "2"}).json()["fork_base"] is None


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


def test_pending_mine_reflects_authorship(client):
    """pending.mine:待评审改动里有没有当前用户自己的提交。"""
    c, root = client
    path = "经验/订单缓存/经验.md"
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    c.post("/api/merge", json={"path": path})
    base = c.get("/api/doc", params={"path": path}).json()
    c.post("/api/save", json={"path": path, "raw": base["raw"] + "\nadmin的改动\n",
                              "base_hash": base["content_hash"]})
    assert c.get("/api/doc", params={"path": path}).json()["pending"]["mine"] is True   # 作者=admin
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    assert c.get("/api/doc", params={"path": path}).json()["pending"]["mine"] is False  # 不是 bob 的


def test_default_admin_seeded_and_invite_register(tmp_path, monkeypatch):
    """全新工作区:create_app 种入默认管理员 admin/0086(免首次建号);
    自助注册需正确邀请码 200032,成功即登录为 member。"""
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
    assert r.status_code == 200 and r.json()["role"] == "member"                       # 注册成功=member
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


def test_propose_uncommitted_doc_shows_diff_and_commits(client):
    """复现并锁住:新建/沉淀后还没进 git 的文档,提交评审应显示全文为新增,而非'(无改动)'。
    旧 bug:propose 用 `git diff HEAD`,对未跟踪文件永远为空 → 误显示无改动。
    修复:propose 先把当前状态提交,再 diff 自上次冻结基线以来的变化(从未冻结则跟空树比)。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    rel = "经验/新经验/经验.md"
    d = root / "经验" / "新经验"
    d.mkdir(parents=True)
    (d / "经验.md").write_text(EXP + "\n全新的内容标记ABC\n", encoding="utf-8")
    assert not vcs.history(root, rel)            # 提交前:未跟踪,无历史

    r = c.post("/api/propose", json={"path": rel})
    assert r.status_code == 200, r.text
    sem = r.json()["semantic_diff"]
    assert sem and sem != "(无改动)"             # 不再是"无改动"
    assert "全新的内容标记ABC" in sem            # 全文作为新增出现在评审 diff 里(无 LLM 时回退文本 diff)
    assert vcs.history(root, rel)                # propose 已把它提交进 git → 从此有版本历史


def test_propose_note_is_stored_and_returned(client):
    """提交评审时填的备注随提案保存,owner 能在 /api/doc 的 proposals 里看到(留空也合法)。"""
    c, root = client
    path = "经验/订单缓存/经验.md"
    c.post("/api/login", json={"username": "bob", "password": "pw"})
    base = c.get("/api/doc", params={"path": path}).json()
    c.post("/api/save", json={"path": path, "raw": base["raw"] + "\nbob的补充\n",
                              "base_hash": base["content_hash"]})
    r = c.post("/api/propose", json={"path": path, "author": "bob", "note": "补充了 A 场景,请重点看"})
    assert r.status_code == 200, r.text
    props = c.get("/api/doc", params={"path": path}).json()["proposals"]
    assert props and props[0]["note"] == "补充了 A 场景,请重点看"

    # 留空备注也应被接受(默认空串)
    c.post("/api/save", json={"path": path, "raw": base["raw"] + "\nbob又改\n",
                              "base_hash": c.get("/api/doc", params={"path": path}).json()["content_hash"]})
    assert c.post("/api/propose", json={"path": path, "author": "bob"}).status_code == 200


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


def test_doc_shows_pending_changes_until_merged(client):
    """评审合并模型:改动 commit 后仍是「待评审」(/api/doc 带 pending diff),
    批准合并(/api/merge)后才并入正文、pending 清空;再编辑又出现 pending。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    path = "经验/订单缓存/经验.md"
    base = c.get("/api/doc", params={"path": path}).json()
    assert base["pending"]["raw"]                 # 从未合并 → 整篇待评审
    assert base["pending"]["since"] is None

    assert c.post("/api/merge", json={"path": path}).status_code == 200
    d2 = c.get("/api/doc", params={"path": path}).json()
    assert d2["pending"]["raw"] == ""             # 已并入正文,无待评审

    c.post("/api/save", json={"path": path, "raw": d2["raw"] + "\n新增待评审ABC\n",
                              "base_hash": d2["content_hash"]})
    d3 = c.get("/api/doc", params={"path": path}).json()
    assert "新增待评审ABC" in d3["pending"]["raw"]  # 新编辑=待评审
    assert d3["pending"]["since"]                  # 已有合并基线

    c.post("/api/merge", json={"path": path})
    assert c.get("/api/doc", params={"path": path}).json()["pending"]["raw"] == ""  # 再次清空


def test_merge_requires_owner_or_admin(client):
    """批准合并是 owner/管理员的权力(把改动定为正文)。"""
    c, root = client
    path = "经验/订单缓存/经验.md"                 # owner=alice
    c.post("/api/login", json={"username": "bob", "password": "pw"})  # member,非 owner
    assert c.post("/api/merge", json={"path": path}).status_code == 403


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


def test_review_integrated_into_doc_and_sidebar(client):
    """评审队列并入文档:propose 后 /api/doc 带回该文档的 pending 提案、/api/docs 给它打
    pending_review 标记(替代独立队列的发现入口);管理员可就地批准,批准后标记与提案消失。"""
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    path = "经验/订单缓存/经验.md"                 # owner=alice(无账号)
    c.post("/api/merge", json={"path": path})      # 先建干净基线
    base = c.get("/api/doc", params={"path": path}).json()
    c.post("/api/save", json={"path": path, "raw": base["raw"] + "\n待审改动XYZ\n",
                              "base_hash": base["content_hash"]})
    pid = c.post("/api/propose", json={"path": path}).json()["id"]

    d = c.get("/api/doc", params={"path": path}).json()
    assert any(pr["id"] == pid and pr["status"] == "pending" for pr in d["proposals"])  # 提案就地可见
    assert any(x["path"] == path and x["pending_review"]
               for x in c.get("/api/docs").json()["docs"])                              # 侧栏标记

    # 管理员可越权批准(owner 是 alice;之前 admin 不能批,现已放开)
    assert c.post("/api/approve", json={"pid": pid}).status_code == 200
    d2 = c.get("/api/doc", params={"path": path}).json()
    assert d2["proposals"] == [] and d2["pending"]["raw"] == ""                          # 提案清空、已并入正文
    assert not any(x["path"] == path and x["pending_review"]
                   for x in c.get("/api/docs").json()["docs"])                           # 标记消失


def test_restructure_merges_material_as_pending(client, monkeypatch):
    """AI 整理并入:把未整理材料交给 AI → 整理结果写进文档,并作为「待评审改动」呈现(由 owner 审核合并)。"""
    from kb import commands
    c, root = client
    c.post("/api/login", json={"username": "admin", "password": "pw"})
    path = "经验/订单缓存/经验.md"
    c.post("/api/merge", json={"path": path})                       # 干净基线
    # 空材料 → 拒绝(ValueError → 400,在 LLM 之前就挡)
    assert c.post("/api/restructure", json={"path": path, "text": "  "}).status_code == 400
    # 用假 LLM 返回"并入后的正文"
    monkeypatch.setattr(commands.llm, "available", lambda: True)
    monkeypatch.setattr(commands.llm, "complete",
                        lambda sysp, usr, **k: "## 情境快照\nx\n## 关键决策\n- 新并入的决策ABC\n")
    assert c.post("/api/restructure", json={"path": path, "text": "一段未整理材料…"}).status_code == 200
    d = c.get("/api/doc", params={"path": path}).json()
    assert "新并入的决策ABC" in d["raw"]                              # 已写进文档
    assert "新并入的决策ABC" in d["pending"]["raw"]                    # 且是待评审(未合并)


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
