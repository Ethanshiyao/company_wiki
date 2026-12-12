"""Tests for the git engine, review layer, freeze, and compile-from-frozen."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kb import commands, vcs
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


def test_freeze_marks_status_without_version_tags(workspace):
    """定稿只是状态标记:不再打版本标签;之后再改正文,状态回到 Draft。"""
    p = workspace.experience_dir / "good/经验.md"
    res = commands.freeze(workspace, p, author="alice")
    assert res["rev"] and load(p).get("status") == "Frozen"
    assert vcs.tags_with_prefix(workspace.root, "kb-freeze/") == []
    fm = dict(load(p).frontmatter)
    commands.unfreeze_on_edit(fm)
    assert fm["status"] == "Draft"


def test_freeze_blocked_by_lint(workspace):
    p = workspace.experience_dir / "good/经验.md"
    # break it: drop a required section
    p.write_text("---\nowner: a\n---\n## 情境快照\nx\n", encoding="utf-8")
    with pytest.raises(ValueError):
        commands.freeze(workspace, p, author="alice")


def test_compile_reads_current_content(workspace, monkeypatch):
    """编译读当前内容(不再要求/读取冻结版快照);无 LLM 时写 stub。"""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert commands.compile_spec(workspace, "good").exists()


def test_compile_from_research(workspace, monkeypatch):
    """调研 文档也能转化为工程转化文档(src_type=调研),来源指向调研文件。"""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rp = workspace.research_dir / "e-filing" / "调研.md"
    rp.parent.mkdir(parents=True)
    rp.write_text("---\nowner: alice\nstatus: Frozen\n---\n\n## 现状描述\n窗口纸质件录入归档。\n", encoding="utf-8")
    out = commands.compile_spec(workspace, "e-filing", src_type="调研")
    assert out.name == "工程转化.md" and out.exists()
    assert "调研" in load(out).get("source_experience")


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
