"""Tests for the git engine, review layer, freeze, and compile-from-frozen."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kb import commands, review, vcs
from kb import workspace as ws
from kb.frontmatter import load

pytestmark = pytest.mark.skipif(not vcs.available(), reason="git not installed")


FROZEN_EXP = """\
---
owner: alice
author: bob
source_type: 亲历
date: 2026-05-10
confidence: 高
status: Reviewed
entities:
  - 是否给X做缓存
---

## 情境快照
8 人团队。

## 关键决策
- 是否缓存 | 选了 Redis | 否掉全链路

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
def workspace(tmp_path: Path) -> ws.Workspace:
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("# 约束\n- Go", encoding="utf-8")
    (tmp_path / "memory/entities.md").write_text(
        "### 是否给X做缓存 | 缓存 | 只读才缓存 | 出现于:[x] | status: frozen\n", encoding="utf-8"
    )
    (tmp_path / "memory/conflicts.md").write_text("", encoding="utf-8")
    (tmp_path / "经验/good").mkdir(parents=True)
    (tmp_path / "经验/good/经验.md").write_text(FROZEN_EXP, encoding="utf-8")
    (tmp_path / "shared/contracts").mkdir(parents=True)
    w = ws.Workspace(tmp_path)
    vcs.init(tmp_path)
    vcs.snapshot(tmp_path, [], "init", author="seed")
    return w


def test_git_snapshot_and_history(workspace):
    p = workspace.experience_dir / "good/经验.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n<!-- tweak -->\n", encoding="utf-8")
    rev = vcs.snapshot(workspace.root, ["经验/good/经验.md"], "edit", author="bob")
    assert rev
    hist = vcs.history(workspace.root, "经验/good/经验.md")
    assert len(hist) >= 2
    assert hist[0].author == "bob"


def test_freeze_tags_and_sets_status(workspace):
    p = workspace.experience_dir / "good/经验.md"
    res = commands.freeze(workspace, p, author="alice")
    assert res["tag"] == "kb-freeze/good/v1"
    assert load(p).get("status") == "Frozen"
    assert vcs.latest_freeze(workspace.root, "good") == "kb-freeze/good/v1"


def test_freeze_blocked_by_lint(workspace):
    p = workspace.experience_dir / "good/经验.md"
    # break it: drop a required section
    p.write_text("---\nowner: a\n---\n## 情境快照\nx\n", encoding="utf-8")
    with pytest.raises(ValueError):
        commands.freeze(workspace, p, author="alice")


def test_compile_requires_frozen(workspace, monkeypatch):
    # no LLM -> compile writes a stub, but must still gate on frozen-ness
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # not frozen yet -> refuse
    with pytest.raises(ValueError):
        commands.compile_spec(workspace, "good")
    # after freeze -> allowed (writes stub since no LLM)
    commands.freeze(workspace, workspace.experience_dir / "good/经验.md", author="alice")
    out = commands.compile_spec(workspace, "good")
    assert out.exists()


def test_compile_from_research(workspace, monkeypatch):
    """调研 文档也能转化为工程转化文档(src_type=调研),来源指向调研文件。"""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rp = workspace.research_dir / "e-filing" / "调研.md"
    rp.parent.mkdir(parents=True)
    rp.write_text("---\nowner: alice\nstatus: Frozen\n---\n\n## 现状描述\n窗口纸质件录入归档。\n", encoding="utf-8")
    out = commands.compile_spec(workspace, "e-filing", src_type="调研")
    assert out.name == "工程转化.md" and out.exists()
    assert "调研" in load(out).get("source_experience")


def test_compile_reads_frozen_version_not_working_tree(workspace, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    p = workspace.experience_dir / "good/经验.md"
    commands.freeze(workspace, p, author="alice")
    # mutate working tree AFTER freezing
    p.write_text(p.read_text(encoding="utf-8") + "\nWORKING_TREE_ONLY_MARKER\n", encoding="utf-8")
    frozen = commands._read_frozen_experience(workspace, "good", p, allow_draft=False)
    assert "WORKING_TREE_ONLY_MARKER" not in frozen.body  # reads the tag, not the working tree


def test_review_propose_approve(workspace):
    p = workspace.experience_dir / "good/经验.md"
    prop = review.propose(workspace, p, author="bob", semantic_diff="改了缓存结论")
    assert prop.status == "pending"
    # non-owner cannot approve
    with pytest.raises(PermissionError):
        review.approve(workspace, prop.id, approver="charlie")
    # owner can
    rev = review.approve(workspace, prop.id, approver="alice")
    assert review.get(workspace, prop.id).status == "approved"


def test_lazy_approval_restricted_to_proposer(workspace):
    """lazy approval(SLA 到期、owner 沉默):仅提案发起人可自行推进;无关成员即使 lazy 也不行。"""
    p = workspace.experience_dir / "good/经验.md"      # owner=alice
    prop = review.propose(workspace, p, author="bob")  # 发起人 bob
    # 无关成员 charlie 即使带 lazy 也批不了(堵住"任何成员可批"的 API 口子)
    with pytest.raises(PermissionError):
        review.approve(workspace, prop.id, approver="charlie", lazy=True)
    # 发起人 bob 在 SLA 到期后可自行 lazy 通过(owner 沉默 → 当事人自解)
    review.approve(workspace, prop.id, approver="bob", lazy=True)
    assert review.get(workspace, prop.id).status == "approved"


def test_approve_advances_merge_baseline(workspace):
    """批准 = 合并:把该文档的合并基线推进到当前 HEAD(待评审改动并入正文)。"""
    p = workspace.experience_dir / "good/经验.md"
    assert vcs.merged_baseline(workspace.root, "good") is None      # 尚未合并
    p.write_text(p.read_text(encoding="utf-8") + "\n<!-- 新改动 -->\n", encoding="utf-8")
    vcs.snapshot(workspace.root, ["经验/good/经验.md"], "edit", author="bob")
    prop = review.propose(workspace, p, author="bob")
    review.approve(workspace, prop.id, approver="alice")
    assert vcs.merged_baseline(workspace.root, "good") == vcs.current_rev(workspace.root)  # 基线=当前
    # 合并后,自基线以来无改动
    assert not vcs.diff(workspace.root, "经验/good/经验.md", vcs.merged_baseline(workspace.root, "good")).strip()


def test_propose_dedupes_one_request_per_doc(workspace):
    """一篇文档同时只保留一条待评审请求:多人/多次提交评审 → 更新同一条、累加发起人,而非堆多条。"""
    p = workspace.experience_dir / "good/经验.md"
    a = review.propose(workspace, p, author="bob")
    b = review.propose(workspace, p, author="carol", semantic_diff="又改了点")
    assert a.id == b.id                                  # 同一条,没新建
    pending = [x for x in review.list_proposals(workspace) if x.status == "pending" and x.path == "经验/good/经验.md"]
    assert len(pending) == 1                             # 只有一条
    assert set(pending[0].requesters) == {"bob", "carol"}  # 两个发起人都记上


def test_resolve_pending_clears_all(workspace):
    """合并/冻结调用 resolve_pending,把该文档所有待评审请求一并解决(避免孤儿)。"""
    p = workspace.experience_dir / "good/经验.md"
    review.propose(workspace, p, author="bob")
    n = review.resolve_pending(workspace, "经验/good/经验.md", by="alice")
    assert n == 1
    assert not [x for x in review.list_proposals(workspace) if x.status == "pending"]


def test_review_reject(workspace):
    p = workspace.experience_dir / "good/经验.md"
    prop = review.propose(workspace, p, author="bob")
    review.reject(workspace, prop.id, approver="alice", reason="证据不足")
    assert review.get(workspace, prop.id).status == "rejected"


def test_delete_then_restore(workspace):
    import shutil
    p = workspace.experience_dir / "good/经验.md"
    rel = workspace.rel(p.parent)
    # baseline commit so the doc exists in history
    vcs.snapshot(workspace.root, [], "baseline", author="seed")
    original = p.read_text(encoding="utf-8")
    # delete the whole dir + commit
    shutil.rmtree(p.parent)
    vcs.snapshot(workspace.root, [rel], "delete good", author="alice")
    assert not p.exists()
    # it shows up as deleted
    assert any(rel in dp or "经验/good/经验.md" in dp for dp, _, _ in vcs.deleted_paths(workspace.root))
    # restore
    vcs.restore(workspace.root, rel, author="alice")
    assert p.exists()
    assert p.read_text(encoding="utf-8") == original  # exact prior content recovered


def test_restore_missing_raises(workspace):
    with pytest.raises(vcs.GitError):
        vcs.restore(workspace.root, "经验/不存在的东西", author="x")


def test_llm_runs_outside_git_lock(workspace, monkeypatch):
    """并发:AI 命令调 LLM 期间不得占着写锁,否则一个人的长调用会冻住全组保存。
    做法验证:draft 卡在(模拟的慢)LLM 时,另一个线程仍能立刻拿到 GIT_LOCK。"""
    import threading
    from kb import llm
    entered, release = threading.Event(), threading.Event()

    def slow_complete(system, user, **kw):
        entered.set()
        release.wait(3)   # 模拟耗时 LLM
        return "## 情境快照\nx\n## 关键决策\n- a | b | c\n"

    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete", slow_complete)
    src = workspace.root / "src.txt"
    src.write_text("一段讨论材料", encoding="utf-8")

    errs = []
    def run():
        try:
            commands.draft(workspace, src, "并发草稿", "bob")
        except Exception as e:   # noqa: BLE001
            errs.append(e)

    t = threading.Thread(target=run)
    t.start()
    assert entered.wait(3), "draft 未进入 LLM 调用"
    # LLM 正在跑:此刻写锁必须空闲(没被 draft 线程占着)——不同线程,RLock 不会误判
    got = vcs.GIT_LOCK.acquire(timeout=1.5)
    if got:
        vcs.GIT_LOCK.release()
    release.set()
    t.join(3)
    assert not errs, errs
    assert got, "LLM 调用期间 GIT_LOCK 被占用 —— 说明 LLM 仍在锁内"
    assert (workspace.root / "经验/并发草稿/经验.md").exists()
