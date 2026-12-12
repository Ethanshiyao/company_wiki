"""agent loop 的上下文压缩与子 agent(对齐 deepseek-harness compaction / subagent seam)。"""
import json

import pytest

from kb import agent, auth, compaction as C, kernel as K, vcs
from kb import workspace as ws


def tu(i, name="read_doc"):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": {"path": "x.md"}}]}


def tr(i, text):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": text}]}


def test_cut_point_never_splits_tool_pair():
    msgs = [{"role": "user", "content": "问题"}, tu(1), tr(1, "a" * 3000), tu(2), tr(2, "b" * 30)]
    cut = C.cut_point(msgs, retain=30)              # 预算只够最后一条 tool_result → 必须连同它的 tool_use 一起留
    assert cut == 3 and msgs[cut]["role"] == "assistant"
    assert C.cut_point(msgs, retain=0) == 3          # 强制模式也留最新的不可分单元


def test_prune_relieves_pressure_without_model_call(monkeypatch):
    monkeypatch.setattr(C.llm, "complete", lambda *a, **k: pytest.fail("裁剪已解压,不该调模型"))
    msgs = [{"role": "user", "content": "问题"}, tu(1), tr(1, "x" * 9000), tu(2), tr(2, "ok")]
    used = C.estimate(msgs)
    r = C.Compaction().if_needed(msgs, used=used, budget=int(used / 0.85))
    assert r and r["pruned"] == 1 and r["summary"] is None and r["after"] < r["before"]
    assert "已裁剪" in r["messages"][2]["content"][0]["content"] and r["messages"][4] == msgs[4]


def test_summary_checkpoint_at_head_and_must_shrink(monkeypatch):
    msgs = [{"role": "user", "content": "q" * 600}, {"role": "assistant", "content": "a" * 600},
            {"role": "user", "content": "最新问题"}]
    monkeypatch.setattr(C.llm, "complete", lambda *a, **k: "要点:用户在查 q")
    r = C.Compaction().if_needed(msgs, used=10 ** 6, budget=1000)
    assert r["messages"][0]["content"].startswith(C.CHECKPOINT) and r["messages"][-1] == msgs[-1]
    monkeypatch.setattr(C.llm, "complete", lambda *a, **k: "很长" * 5000)      # 摘要不比原文小 → 放弃
    assert C.Compaction().if_needed(msgs, used=10 ** 6, budget=1000) is None
    assert C.Compaction().if_needed(msgs, used=10, budget=1000) is None         # 没压力不动


@pytest.fixture
def kbroot(tmp_path):
    (tmp_path / "经验/订单缓存").mkdir(parents=True)
    (tmp_path / "经验/订单缓存/经验.md").write_text("---\ntitle: 订单缓存\nstatus: Draft\n---\n# 订单缓存\n正文\n", encoding="utf-8")
    vcs.init(tmp_path); vcs.snapshot(tmp_path, [], "init", author="seed")
    auth.add_user(tmp_path, "bob", "pw", role="trainer")
    from kb import config
    K.boot(config.load("headless", tmp_path))
    return tmp_path


def _as(user, role, fn):
    tok = K.CALL_CTX.set(K.CallCtx(user=user, role=role, origin="cli", session="ask"))
    try:
        return fn()
    finally:
        K.CALL_CTX.reset(tok)


def test_overflow_compacts_then_retries_once(kbroot, monkeypatch):
    calls = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def complete(self, *a, **k): return "摘要"
        def tool_turn(self, system, messages, tools, **k):
            calls.append(len(messages))
            if len(calls) == 1:
                raise K.ContextOverflow("prompt is too long")
            return {"text": "答", "tool_calls": [], "content": [], "usage_tokens": 10}

    K.current().provide("model", Fake(), replace=True)
    hist = [{"role": "user", "content": "旧" * 800}, {"role": "assistant", "content": "答" * 800}, {"role": "user", "content": "新问题"}]
    r = _as("bob", "trainer", lambda: agent.run(ws.Workspace(kbroot), "s", hist, purpose="ask", session="ask"))
    assert r["text"] == "答" and calls == [3, 2]          # 第二次请求是压缩后的(检查点 + 最新问题)
    ev = [json.loads(x) for x in (kbroot / ".kb/sessions/bob/ask.jsonl").read_text(encoding="utf-8").splitlines()]
    comp = [e for e in ev if e["type"] == "session.compaction"]
    assert comp and comp[0]["data"]["trigger"] == "context-overflow" and comp[0]["data"]["scope"] == "agent"


def test_subagent_fresh_context_readonly_and_reports_back(kbroot):
    seen = []

    class Fake:
        def available(self): return True
        def _api_key(self): return ""
        def tool_turn(self, system, messages, tools, **k):
            names = [t["name"] for t in tools]
            seen.append((system[:8], names, len(messages)))
            if "delegate" in names and len(messages) == 1:     # 父:派子任务
                return {"text": "", "content": [], "tool_calls": [{"id": "d1", "name": "delegate", "input": {"task": "查订单缓存"}}]}
            if "delegate" not in names and len(messages) == 1:  # 子:先试图改文档(应被拒),再读
                return {"text": "", "content": [], "tool_calls": [
                    {"id": "e1", "name": "edit_doc", "input": {"path": "经验/订单缓存/经验.md", "old": "正文", "new": "被子 agent 改了"}},
                    {"id": "r1", "name": "read_doc", "input": {"path": "经验/订单缓存/经验.md"}}]}
            if "delegate" not in names:
                assert messages[-1]["content"][0]["is_error"] and "正文" in messages[-1]["content"][1]["content"]
                return {"text": "结论:订单缓存有正文", "content": [], "tool_calls": []}
            assert messages[-1]["content"][0]["content"] == "结论:订单缓存有正文"   # 父只拿到报告
            return {"text": "汇总完成", "content": [], "tool_calls": []}

    K.current().provide("model", Fake(), replace=True)
    r = _as("bob", "trainer", lambda: agent.run(ws.Workspace(kbroot), "父", [{"role": "user", "content": "q"}],
                                                 purpose="ask", session="ask"))
    assert r["text"] == "汇总完成" and r["edits"] == []
    assert "正文" in (kbroot / "经验/订单缓存/经验.md").read_text(encoding="utf-8")
    parent_tools, child_tools = seen[0][1], seen[1][1]
    assert "delegate" in parent_tools and "edit_doc" in parent_tools
    assert {"search_kb", "read_doc"} <= set(child_tools) <= agent.SUB_TOOLS and seen[1][2] == 1     # 全新上下文,只读
    assert not set(child_tools) & (agent.WRITE_TOOLS | {"delegate"})                                 # 不能写,不能再派
    subs = list((kbroot / ".kb/sessions/bob").glob("ask.sub-*.jsonl"))
    assert len(subs) == 1 and "session.subagent_start" in subs[0].read_text(encoding="utf-8")
