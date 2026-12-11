"""Tests for the deterministic core (no LLM needed)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kb import cli, export, graph, lint, oq
from kb import workspace as ws
from kb.frontmatter import Document, load, parse


def test_chat_context_short_returns_full():
    from kb import commands
    body = "## A\n短内容\n## B\n更多内容"
    ctx, matched = commands._chat_context(body, "随便问", budget=1000)
    assert ctx == body          # short doc -> whole thing


def test_chat_context_long_picks_relevant_section():
    from kb import commands
    pad = "填充" * 800  # make each section big
    body = f"## 缓存策略\nRedis 旁路缓存 {pad}\n## 限流方案\n令牌桶 QPS 500 {pad}\n## 鉴权\nJWT {pad}"
    ctx, matched = commands._chat_context(body, "限流 QPS 怎么设的", budget=2000)
    assert len(ctx) < len(body)            # only a subset sent (省 token)
    assert "令牌桶" in ctx                  # the query-relevant section is included
    assert "文档较长" in ctx                # excerpt note prepended
    assert any("限流" in h for h in matched)  # matched section heading returned (for jump-to-edit)


def test_chat_persists_matched_sections(workspace, monkeypatch):
    """命中段落(matched)随聊天记录持久化 → 切文档/刷新后'定位跳转'入口不丢。"""
    from kb import commands
    monkeypatch.setattr(commands.llm, "chat", lambda s, m, **k: {"text": "答复", "web_sources": []})
    p = "经验/good/经验.md"
    commands.chat(workspace, p, [{"role": "user", "content": "Redis 旁路缓存"}], user="alice")
    asst = [m for m in commands.load_chat(workspace, "alice", p) if m["role"] == "assistant"][-1]
    assert "matched" in asst and asst["matched"]          # 新回复持久化了命中段落(非空)
    # 回传历史(含 matched)→ 下一轮仍保留旧的 matched,不被清掉
    hist = commands.load_chat(workspace, "alice", p)
    commands.chat(workspace, p, hist + [{"role": "user", "content": "再问"}], user="alice")
    assts = [m for m in commands.load_chat(workspace, "alice", p) if m["role"] == "assistant"]
    assert len(assts) == 2 and all("matched" in m for m in assts)


def test_chat_web_sources_flow(workspace, monkeypatch):
    """联网问答:web=True 透传给 llm.chat;回复的联网来源被返回并随记录持久化。"""
    from kb import commands
    captured = {}

    def fake(s, m, **k):
        captured["web"] = k.get("web")
        return {"text": "据网页整理…", "web_sources": [{"url": "https://x.com", "title": "X 站"}]}

    monkeypatch.setattr(commands.llm, "chat", fake)
    p = "经验/good/经验.md"
    r = commands.chat(workspace, p, [{"role": "user", "content": "最新情况?"}], user="alice", web=True)
    assert captured["web"] is True and r["web"] and r["web"][0]["url"] == "https://x.com"
    asst = [m for m in commands.load_chat(workspace, "alice", p) if m["role"] == "assistant"][-1]
    assert asst.get("web") and asst["web"][0]["title"] == "X 站"


def test_tokens_keeps_ascii_and_matches_cjk():
    from kb import commands
    toks = commands._tokens("Redis 旁路缓存 QPS 500")
    assert "redis" in toks and "qps" in toks and "500" in toks   # 技术词整体保留(精确匹配)
    assert "缓存" in toks                                          # 中文可命中(两种分词都成立)
    assert all(not t.isspace() and t not in {",", "。"} for t in toks)  # 标点/空白被滤掉
    if commands._HAS_JIEBA:
        # jieba 切真词:"旁路缓存"→[旁路,缓存],不会产生跨词垃圾二元组"路缓"
        assert "路缓" not in toks
    else:
        # 回退:相邻二元组
        assert "路缓" in toks


def test_bm25_rewards_density_over_length():
    """BM25 相对老的'二元组去重计数'的关键改进:词频饱和 + 长度归一化。
    一个短而密集命中的段落,应排在'超长但只顺带提一次'的段落前面 —— 老的二值打分会判成平手。"""
    from kb import commands
    dense = "缓存 缓存 缓存,选了 Redis 旁路缓存。"            # 短,反复命中
    sparse = "本项目背景信息很多很多。" * 200 + "顺带提一句缓存。"  # 超长,只命中一次
    toks = [commands._tokens(dense), commands._tokens(sparse)]
    scores = commands._bm25_scores(toks, commands._tokens("缓存怎么选"))
    assert scores[0] > scores[1]      # 密集短段 > 稀疏长段
    # 全部不命中的 query -> 全 0(不会乱给分)
    assert commands._bm25_scores(toks, commands._tokens("xyz 无关词")) == [0.0, 0.0]


def test_load_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("KB_WORKSPACE", raising=False)
    (tmp_path / ".env").write_text(
        '# comment\nexport ANTHROPIC_API_KEY="sk-from-dotenv"\nKB_PORT=9000\n', encoding="utf-8"
    )
    cli._load_dotenv()
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-from-dotenv"  # quotes + export stripped
    assert os.environ["KB_PORT"] == "9000"


def test_load_dotenv_does_not_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-explicit")
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-from-file\n", encoding="utf-8")
    cli._load_dotenv()
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-explicit"  # explicit env wins


# --- fixtures ---------------------------------------------------------------

GOOD_EXPERIENCE = """\
---
owner: alice
author: bob
source_type: 亲历
date: 2026-05-10
confidence: 高
status: Frozen
entities:
  - 是否给X做缓存
---

## 情境快照
8 人团队,3000 QPS。

## 关键决策
- 是否缓存 | 选了 Redis 旁路 | 否掉全链路缓存

## 为什么这么决
当时的假设:读多写少。

## 结果
p99 从 220ms 降到 38ms。

## 可复用教训
- [规律] 高频只读且容忍秒级陈旧的查询才上 Redis 旁路缓存
  - [事实] 本项目 p99 从 220ms 降到 38ms
  - 边界: 仅读多写少场景

## 适用边界
- 前提: 读多写少
- 失效信号: 写比例上升
- 已知不适用: 强一致场景
"""

BAD_EXPERIENCE = """\
---
owner: alice
status: Draft
---

## 情境快照
某项目。

## 可复用教训
- [规律] 要做好沟通
- [一次性] 这次客户特别配合
"""

ENGINEERING = """\
---
owner: alice
status: Reviewed
entities:
  - 是否给X做缓存
---

## 数据契约
```sql
CREATE TABLE t (id UUID PRIMARY KEY);
```

## API 契约
```yaml
GET /v1/x/{id}:
  auth: "@contract:user-auth"
```

## 不变量与边界
- GIVEN x WHEN y THEN z

## 验收用例
- GIVEN a WHEN b THEN 200

TODO(human): 延迟预算?

<!-- OQ:Q1 owner=alice -->
"""

QUESTION_Q1 = """\
---
id: Q1
status: open
question_type: engineering
blocks_freeze: true
anchors:
  - 工程转化/svc/工程转化.md
---

# 延迟预算是多少?

## 答案 / 研究结论
（待填）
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
    (tmp_path / "经验/good/经验.md").write_text(GOOD_EXPERIENCE, encoding="utf-8")
    (tmp_path / "经验/bad").mkdir(parents=True)
    (tmp_path / "经验/bad/经验.md").write_text(BAD_EXPERIENCE, encoding="utf-8")

    (tmp_path / "工程转化/svc").mkdir(parents=True)
    (tmp_path / "工程转化/svc/工程转化.md").write_text(ENGINEERING, encoding="utf-8")

    (tmp_path / "shared/contracts").mkdir(parents=True)
    (tmp_path / "shared/contracts/user-auth.md").write_text(
        "---\nsummary: 统一鉴权\nowner: alice\n---\n# auth\n", encoding="utf-8"
    )

    # Q1 属于 svc spec —— 存进该文档自己的问题集(每篇文档独立)
    (tmp_path / "工程转化/svc/questions").mkdir(parents=True)
    (tmp_path / "工程转化/svc/questions/Q1.md").write_text(QUESTION_Q1, encoding="utf-8")
    return ws.Workspace(tmp_path)


# --- frontmatter ------------------------------------------------------------

def test_frontmatter_roundtrip():
    doc = parse(GOOD_EXPERIENCE)
    assert doc.frontmatter["owner"] == "alice"
    assert doc.frontmatter["author"] == "bob"
    # body preserved verbatim
    assert "## 情境快照" in doc.body
    # re-rendering keeps the body unchanged
    assert parse(doc.render()).body == doc.body


def test_frontmatter_missing():
    doc = parse("# no frontmatter\nbody")
    assert doc.frontmatter == {}
    assert doc.body.startswith("# no frontmatter")


def test_frontmatter_malformed_raises():
    with pytest.raises(ValueError):
        parse("---\n: : bad\n  oops\n---\nbody")


# --- lint -------------------------------------------------------------------

def test_lint_good_experience_passes(workspace):
    findings = lint.lint_experience(load(workspace.experience_dir / "good/经验.md"))
    errors = [f for f in findings if f.level == "error"]
    assert errors == [], errors


def test_lint_bad_experience_fails(workspace):
    findings = lint.lint_experience(load(workspace.experience_dir / "bad/经验.md"))
    errors = [f for f in findings if f.level == "error"]
    assert errors  # missing sections, frontmatter, 一次性 in 教训
    msgs = " ".join(f.message for f in findings)
    assert "可复用教训" in msgs or "缺少必需段落" in msgs


def test_lint_engineering_blocks_on_todo(workspace):
    findings = lint.lint_engineering(load(workspace.engineering_dir / "svc/工程转化.md"), workspace)
    errors = [f for f in findings if f.level == "error"]
    assert any("TODO(human)" in f.message for f in errors)


def test_lint_engineering_shared_ref_resolves(workspace):
    findings = lint.lint_engineering(load(workspace.engineering_dir / "svc/工程转化.md"), workspace)
    # user-auth exists -> no "引用的共享契约不存在" error
    assert not any("不存在" in f.message for f in findings)


# --- open questions ---------------------------------------------------------

def test_oq_sync_consistent(workspace):
    res = oq.sync(workspace)
    assert res.ok, res.report()


def test_oq_sync_detects_orphan_anchor(workspace):
    # add an anchor with no question file
    p = workspace.experience_dir / "good/经验.md"
    p.write_text(p.read_text(encoding="utf-8") + "\n<!-- OQ:Q99 -->\n", encoding="utf-8")
    res = oq.sync(workspace)
    assert not res.ok
    assert any(qid == "Q99" for _, qid in res.orphan_anchors)


def test_oq_gate_blocks(workspace):
    res = oq.gate(workspace, workspace.engineering_dir / "svc/工程转化.md")
    assert not res.passed
    assert "Q1" in res.blocking_open
    assert res.todo_human == 1


def test_oq_gate_answered_not_blocking(workspace):
    """回答即完成:answered 的问题不再阻塞(沉淀是可选的)。"""
    spec = workspace.engineering_dir / "svc/工程转化.md"
    q = load(workspace.question_path_for(spec, "Q1"))
    q.frontmatter["status"] = "answered"   # 已回答,但未沉淀
    q.save()
    txt = spec.read_text(encoding="utf-8").replace("TODO(human): 延迟预算?", "p99 < 50ms")
    txt = ws.OQ_ANCHOR_RE.sub("", txt)
    spec.write_text(txt, encoding="utf-8")
    res = oq.gate(workspace, spec)
    assert "Q1" not in res.blocking_open      # answered 不阻塞
    assert res.passed


def test_oq_gate_passes_when_clean(workspace):
    # resolve Q1, clear TODO and anchor
    spec = workspace.engineering_dir / "svc/工程转化.md"
    q = load(workspace.question_path_for(spec, "Q1"))
    q.frontmatter["status"] = "resolved"
    q.save()
    txt = spec.read_text(encoding="utf-8").replace("TODO(human): 延迟预算?", "p99 < 50ms")
    txt = ws.OQ_ANCHOR_RE.sub("", txt)
    spec.write_text(txt, encoding="utf-8")
    res = oq.gate(workspace, spec)
    assert res.passed, res.report()


def test_oq_new_creates_and_anchors(workspace):
    spec = workspace.engineering_dir / "svc/工程转化.md"
    qid = oq.new(workspace, spec, "测试问题?", qtype="engineering")
    assert workspace.question_path_for(spec, qid).exists()
    assert qid in spec.read_text(encoding="utf-8")


def test_per_doc_question_numbering(workspace):
    """每篇文档各自独立的问题集,编号各自从 Q1 起(不再全局累计)。"""
    good = workspace.experience_dir / "good/经验.md"
    bad = workspace.experience_dir / "bad/经验.md"
    spec = workspace.engineering_dir / "svc/工程转化.md"   # fixture 已有 Q1
    assert oq.new(workspace, good, "q?") == "Q1"          # good 从 Q1
    assert oq.new(workspace, bad, "q?") == "Q1"           # bad 也从 Q1(互不影响)
    assert oq.new(workspace, good, "q2?") == "Q2"         # good 第二个 → Q2
    assert oq.new(workspace, spec, "q?") == "Q2"          # svc 已有 Q1 → 下一个 Q2


def test_materialize_todos_become_questions(workspace):
    """TODO(human) 行 → 本文档的开放问题 + OQ 锚点(TODO 当成留言&提问)。"""
    from kb import commands
    spec = workspace.engineering_dir / "svc/工程转化.md"
    out = commands._materialize_todos(workspace, spec, "## 数据契约\nx\n\nTODO(human): 延迟预算定多少?\n", owner="alice")
    assert "TODO(human)" not in out and "<!-- OQ:" in out          # TODO 行被替换成锚点
    texts = [load(qf).body for qf in workspace.question_files_for(spec)]
    assert any("延迟预算定多少" in t for t in texts)                 # 问题文件已建,带 TODO 文本


def test_migrate_flat_questions(workspace):
    """迁移:旧扁平 questions/Qn.md → 按 anchor 移到 <文档目录>/questions/。"""
    from kb import commands
    flat = workspace.root / "questions"
    flat.mkdir(exist_ok=True)
    (flat / "Q7.md").write_text(
        "---\nid: Q7\nstatus: open\nanchors:\n  - 经验/good/经验.md\n---\n# 旧问题\n", encoding="utf-8")
    assert commands.migrate_flat_questions(workspace) == 1
    good = workspace.experience_dir / "good/经验.md"
    assert workspace.question_path_for(good, "Q7").exists()   # 移到 good 的问题集
    assert not (flat / "Q7.md").exists()


# --- graph ------------------------------------------------------------------

def test_graph_build_no_dangling(workspace):
    g = graph.build(workspace)
    # the only Decision used is declared in entities.md -> no dangling attaches_to
    assert g.dangling == [], [f"{e.src}->{e.dst}" for e in g.dangling]
    assert g.nodes.get("是否给X做缓存") == "Decision"


def test_graph_blast_radius(workspace):
    g = graph.build(workspace)
    affected = graph.blast_radius(g, "是否给X做缓存")
    # both the experience and the spec attach to this decision
    assert any("经验" in a for a in affected)
    assert any("工程转化" in a for a in affected)


def test_graph_report_marks_generated(workspace):
    g = graph.build(workspace)
    text = graph.report(workspace, g)
    assert "GENERATED" in text
    assert "DO NOT EDIT" in text


def test_graph_reads_related_as_doc_edge(workspace):
    # frontmatter related: [otherdoc] 应编译成一条 relates_to 边(文档↔文档)
    p = workspace.experience_dir / "good/经验.md"
    doc = load(p)
    doc.frontmatter["related"] = ["工程转化/svc/工程转化.md"]
    doc.save()
    g = graph.build(workspace)
    rel_edges = [e for e in g.edges if e.rel == "relates_to"]
    assert any(e.dst == "工程转化/svc/工程转化.md" for e in rel_edges)
    # 目标是真实文档 → 不算 dangling
    assert not any(e.rel == "relates_to" for e in g.dangling)


def test_suggest_links_returns_anchor_and_doc_candidates(workspace):
    from kb import commands
    p = workspace.experience_dir / "good/经验.md"
    out = commands.suggest_links(workspace, p)
    assert "anchors" in out and "docs" in out
    # 相似文档候选里不应出现自己
    assert all(d["path"] != workspace.rel(p) for d in out["docs"])


def test_link_anchor_writes_entities_and_is_owner_gated(workspace):
    from kb import commands
    p = workspace.experience_dir / "good/经验.md"
    owner = str(load(p).frontmatter.get("owner"))
    # 非 owner、非 admin → 拒绝
    with pytest.raises(PermissionError):
        commands.link_anchor(workspace, p, "新锚点X", "someone-else", is_admin=False)
    # owner 采纳 → entities 追加
    res = commands.link_anchor(workspace, p, "新锚点X", owner, is_admin=False)
    assert res["added"] and "新锚点X" in res["entities"]
    assert "新锚点X" in (load(p).frontmatter.get("entities") or [])
    # 幂等:再挂一次不重复
    res2 = commands.link_anchor(workspace, p, "新锚点X", owner, is_admin=False)
    assert res2["added"] is False


def test_link_doc_writes_related_and_rejects_self(workspace):
    from kb import commands
    p = workspace.experience_dir / "good/经验.md"
    owner = str(load(p).frontmatter.get("owner"))
    with pytest.raises(ValueError):
        commands.link_doc(workspace, p, workspace.rel(p), owner, is_admin=False)   # 关联自己
    res = commands.link_doc(workspace, p, "工程转化/svc/工程转化.md", owner, is_admin=False)
    assert res["added"] and "工程转化/svc/工程转化.md" in res["related"]
    assert "工程转化/svc/工程转化.md" in (load(p).frontmatter.get("related") or [])


def test_graph_related_scalar_does_not_char_explode(workspace):
    # 手写标量 related(非列表)不能被逐字符拆成一堆 "?" 节点/dangling 边
    p = workspace.experience_dir / "good/经验.md"
    doc = load(p)
    doc.frontmatter["related"] = "工程转化/svc/工程转化.md"   # 标量,非列表
    doc.save()
    g = graph.build(workspace)
    rel_edges = [e for e in g.edges if e.rel == "relates_to"]
    assert len(rel_edges) == 1
    assert rel_edges[0].dst == "工程转化/svc/工程转化.md"


def test_link_doc_rejects_non_knowledge_target(workspace):
    from kb import commands
    p = workspace.experience_dir / "good/经验.md"
    owner = str(load(p).frontmatter.get("owner"))
    with pytest.raises(ValueError):   # constraints.md 存在但不是知识文档 → 拒绝(否则投影成永久 dangling)
        commands.link_doc(workspace, p, "constraints.md", owner, is_admin=False)


def test_entities_md_lists_research_doc_mounts(workspace):
    # 调研文档挂载锚点也要出现在 entities.md 的"出现于"(与 graph 口径一致)
    from kb import memory
    rp = workspace.research_dir / "r1"
    rp.mkdir(parents=True)
    (rp / "调研.md").write_text(
        "---\nowner: admin\nentities:\n- 是否给X做缓存\n---\n# 调研\n正文", encoding="utf-8"
    )
    text = memory.render_entities(workspace)
    assert "调研/r1/调研.md" in text


def test_ask_kb_matches_live_search_on_fuzzy_title(workspace, monkeypatch):
    # 一致性:实时检索(search_docs,含标题模糊)能命中的前缀/变体,回车 AI 作答也要能命中
    # (纯 BM25 的 search_corpus 对前缀 "ef" 落空 → ask_kb 回退到 search_docs)
    from kb import commands
    monkeypatch.setattr(commands.llm, "available", lambda: False)   # 只测检索链路,不打真实 LLM
    rp = workspace.research_dir / "efiling"
    rp.mkdir(parents=True)
    (rp / "调研.md").write_text("---\nowner: admin\ntitle: Efiling调研\n---\n# 调研\n窗口业务现状梳理。", encoding="utf-8")
    corpus = [h["path"] for h in commands.search_corpus(workspace, "ef")]
    assert not any("efiling" in p.lower() for p in corpus)             # 纯 BM25 整词:前缀落空
    assert any("efiling" in h["path"].lower() for h in commands.search_docs(workspace, "ef"))  # 实时检索命中
    assert any("efiling" in h["path"].lower() for h in commands.ask_kb(workspace, "ef")["sources"])  # AI 作答同款命中


def test_graph_node_hover_enriches_docs_and_contracts(workspace):
    # 星图 hover 摘要:文档节点带 title+summary,契约节点带契约 summary
    from kb import app as kbapp
    doc_meta = kbapp._node_hover(workspace, "经验/good/经验.md", "Experience")
    assert doc_meta["title"]
    assert doc_meta["summary"]   # frontmatter summary/title 或正文首段
    con_meta = kbapp._node_hover(workspace, "user-auth", "Contract")
    assert con_meta["summary"] == "统一鉴权"
    dec_meta = kbapp._node_hover(workspace, "是否给X做缓存", "Decision")
    assert "决策" in dec_meta["title"]


# --- export -----------------------------------------------------------------

def test_export_inlines_contract_and_strips_rationale(workspace):
    spec = workspace.engineering_dir / "svc/工程转化.md"
    text = export.export(workspace, spec)
    assert "任务上下文" in text          # PASTE_HEADER
    assert "技术约束" in text             # constraints injected
    assert "shared/contracts/user-auth.md" in text  # referenced contract inlined
    assert "content-hash:" in text       # version marker
    assert "可复用资产清单" in text


def test_export_drops_background_section(tmp_path):
    # a spec whose ONLY content is 背景与理由 should be stripped out of the package body
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("# c", encoding="utf-8")
    (tmp_path / "工程转化/s").mkdir(parents=True)
    (tmp_path / "工程转化/s/工程转化.md").write_text(
        "---\nowner: a\n---\n## 背景与理由(不喂 agent)\n秘密内部信息不应导出\n", encoding="utf-8"
    )
    w = ws.Workspace(tmp_path)
    text = export.export(w, tmp_path / "工程转化/s/工程转化.md")
    assert "秘密内部信息不应导出" not in text


def test_init_honors_kb_workspace(tmp_path, monkeypatch):
    """kb init 不带 path 时落到 KB_WORKSPACE,而不是污染当前目录。"""
    target, elsewhere = tmp_path / "ws", tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("KB_WORKSPACE", str(target))
    assert cli.main(["init"]) == 0
    assert (target / "constraints.md").exists()
    assert not (elsewhere / "constraints.md").exists()
