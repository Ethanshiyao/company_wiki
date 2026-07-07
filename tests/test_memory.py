"""Tests for derived-memory rebuild: index.md + entities.md projections."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kb import commands, lint, memory
from kb import workspace as ws
from kb.frontmatter import load


def _mkdoc(path: Path, fm: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{fm}\n---\n{body}", encoding="utf-8")


@pytest.fixture
def w(tmp_path: Path) -> ws.Workspace:
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/订单缓存/经验.md",
           "owner: alice\nentities: [订单是否缓存]",
           "## 可复用教训\n- [规律] 高频只读才上 Redis 缓存\n")
    _mkdoc(tmp_path / "工程转化/订单服务/工程转化.md",
           "owner: alice\nsummary: 订单查询 spec",
           "## 数据契约\nx\n")
    _mkdoc(tmp_path / "shared/contracts/user-auth.md",
           "summary: 统一鉴权契约\nentities: [鉴权方案]",
           "body\n")
    _mkdoc(tmp_path / "canonical/鉴权方案.md",
           "title: 鉴权方案\nstatus: frozen\nsummary: 统一走 auth-service,服务不自建",
           "## 当前结论\n统一走 auth-service。\n")
    return ws.Workspace(tmp_path)


def test_index_lists_all_types_with_summaries(w):
    idx = memory.render_index(w)
    assert "## 项目经验" in idx and "[订单缓存](经验/订单缓存/经验.md)" in idx
    assert "高频只读才上 Redis 缓存" in idx                 # 经验摘要取自首条 [规律]
    assert "## 工程转化" in idx and "订单查询 spec" in idx    # 取 frontmatter summary
    assert "## 共享契约" in idx and "统一鉴权契约" in idx
    assert "[鉴权方案](canonical/鉴权方案.md)" in idx        # canonical 也进目录


def test_entities_merge_canonical_and_mounts(w):
    ent = memory.render_entities(w)
    # canonical 页 = 权威行:结论 + status + 被谁挂载
    assert "### 鉴权方案 |" in ent
    assert "统一走 auth-service,服务不自建" in ent
    assert "status: frozen" in ent
    assert "[shared/contracts/user-auth.md]" in ent          # 出现于
    # 只在 frontmatter 挂载、还没建 canonical 页的锚点也要冒出来
    assert "### 订单是否缓存 |" in ent
    assert "[经验/订单缓存/经验.md]" in ent
    assert "未建 canonical 页" in ent


def test_refresh_writes_files_and_is_idempotent(w):
    changed = memory.refresh(w)
    assert set(changed) == {"index.md", "memory/entities.md"}
    assert (w.root / "index.md").exists()
    assert (w.root / "memory/entities.md").exists()
    assert memory.refresh(w) == []          # 第二次:无变化


def test_mounted_conclusions_only_canonicalized_anchors(w):
    from kb.frontmatter import load
    exp = w.root / "经验/订单缓存/经验.md"          # mounts 订单是否缓存 (no canonical page)
    assert memory.mounted_conclusions(w, load(exp)) == []
    contract = w.root / "shared/contracts/user-auth.md"  # mounts 鉴权方案 (has canonical page)
    got = memory.mounted_conclusions(w, load(contract))
    assert len(got) == 1 and got[0]["anchor"] == "鉴权方案" and got[0]["status"] == "frozen"


def test_similar_docs_by_name(w):
    hits = memory.similar_docs(w, slug="订单缓存")
    assert any(h["path"] == "经验/订单缓存/经验.md" for h in hits)


def test_similar_docs_by_anchor(w):
    hits = memory.similar_docs(w, slug="随便写的名字", anchor="鉴权方案")
    hit = next(h for h in hits if h["path"] == "shared/contracts/user-auth.md")
    assert "锚点" in hit["why"] and hit["score"] == 1.0


def test_similar_docs_none_for_unrelated(w):
    assert memory.similar_docs(w, slug="与已有毫不相干的全新主题") == []


def test_related_anchors_mounted_vs_mentioned(w):
    from kb.frontmatter import load
    # user-auth 挂载 鉴权方案(有 canonical 页)→ mounted
    rel = memory.related_anchors(w, load(w.root / "shared/contracts/user-auth.md"))
    assert len(rel) == 1 and rel[0]["anchor"] == "鉴权方案" and rel[0]["mounted"] is True
    assert rel[0]["page"] == "canonical/鉴权方案.md" and "auth-service" in rel[0]["conclusion"]
    # 订单缓存 挂的 订单是否缓存 没有 canonical 页,且不提及 鉴权方案 → 空
    assert memory.related_anchors(w, load(w.root / "经验/订单缓存/经验.md")) == []
    # 仅正文提及 鉴权方案(未挂载)→ mentioned
    _mkdoc(w.root / "经验/提到鉴权/经验.md", "owner: x\nentities: []", "## 情境\n我们讨论了鉴权方案的选型。\n")
    rel2 = memory.related_anchors(w, load(w.root / "经验/提到鉴权/经验.md"))
    assert len(rel2) == 1 and rel2[0]["anchor"] == "鉴权方案" and rel2[0]["mounted"] is False


def _q(path: Path, source_person: str, question: str, answer: str) -> None:
    _mkdoc(path, f"source_person: {source_person}\nstatus: open", f"# {question}\n## 答案\n{answer}\n")


def test_deposit_flags_contradiction_to_conflicts(tmp_path, monkeypatch):
    """沉淀一条与已冻结 canonical 结论相反的答案 → 写入 conflicts.md 并回传(需 LLM,此处 mock)。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "canonical/鉴权方案.md",
           "title: 鉴权方案\nowner: carol\nstatus: frozen\nsummary: 所有服务统一走 auth-service,不自建",
           "## 当前结论\n统一走 auth-service。\n")
    _mkdoc(tmp_path / "经验/订单鉴权/经验.md", "owner: bob\nentities: [鉴权方案]", "## 情境\nx\n")
    _q(tmp_path / "经验/订单鉴权/questions/Q1.md", "bob",
       "订单服务要不要自建鉴权", "订单服务内置了轻量鉴权缓存,不再调用 auth-service。")

    monkeypatch.setattr("kb.llm.available", lambda: True)
    monkeypatch.setattr("kb.llm.complete", lambda *a, **k: "## 情境\nx\n\n沉淀后的正文\n")
    monkeypatch.setattr("kb.llm.complete_json",
                        lambda *a, **k: {"contradicts": True, "why": "自建鉴权 与 统一走 auth-service 相反"})

    w = ws.Workspace(tmp_path)
    res = commands.deposit(w, tmp_path / "经验/订单鉴权/经验.md", "Q1")
    assert len(res["conflicts"]) == 1 and res["conflicts"][0]["anchor"] == "鉴权方案"
    conflicts = (tmp_path / "memory/conflicts.md").read_text(encoding="utf-8")
    assert "鉴权方案" in conflicts and "经验/订单鉴权/经验.md" in conflicts and "status: open" in conflicts
    assert "@carol" in conflicts          # 仲裁人 = canonical owner


def test_deposit_without_canonical_mount_skips_check(tmp_path, monkeypatch):
    """文档没挂载带结论的 canonical 锚点 → 连 LLM 比对都不发起,不产生冲突。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/无挂载/经验.md", "owner: bob\nentities: []", "## 情境\nx\n")
    _q(tmp_path / "经验/无挂载/questions/Q1.md", "bob", "一个问题", "一条普通答案。")

    monkeypatch.setattr("kb.llm.available", lambda: True)
    monkeypatch.setattr("kb.llm.complete", lambda *a, **k: "## 情境\nx\n\n沉淀后的正文\n")
    def _boom(*a, **k):
        raise AssertionError("没挂载 canonical 就不该发起矛盾比对")
    monkeypatch.setattr("kb.llm.complete_json", _boom)

    res = commands.deposit(ws.Workspace(tmp_path), tmp_path / "经验/无挂载/经验.md", "Q1")
    assert res["conflicts"] == []
    assert not (tmp_path / "memory/conflicts.md").exists()


def test_create_contract_writes_commits_and_indexes(tmp_path):
    """新建契约:写 shared/contracts/<slug>.md(注入 owner+摘要)、进 index.md、重复报错。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    w = ws.Workspace(tmp_path)
    p = commands.create_contract(w, "user-auth", "bob", summary="统一鉴权契约")
    assert p.exists()
    txt = p.read_text(encoding="utf-8")
    assert "统一鉴权契约" in txt and "owner: bob" in txt
    assert "[user-auth](shared/contracts/user-auth.md)" in (tmp_path / "index.md").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        commands.create_contract(w, "user-auth", "bob")
    with pytest.raises(ValueError):
        commands.create_contract(w, "  ", "bob")


def test_create_canonical_writes_and_indexes(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    w = ws.Workspace(tmp_path)
    p = commands.create_canonical(w, "订单是否缓存", "bob", summary="高频只读才上缓存")
    assert p.exists() and "高频只读才上缓存" in p.read_text(encoding="utf-8")
    assert "[订单是否缓存](canonical/订单是否缓存.md)" in (tmp_path / "index.md").read_text(encoding="utf-8")


def test_folders_nesting_ownership_and_delete(tmp_path):
    from kb.frontmatter import load
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/订单缓存/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    # 建文件夹 + 嵌套子文件夹,记录创建者
    commands.create_folder(w, "经验", "线上事故", "bob")
    commands.create_folder(w, "经验", "线上事故/2026Q1", "bob")
    reg = w.load_folders()["经验"]
    assert [f["path"] for f in reg] == ["线上事故", "线上事故/2026Q1"]
    assert reg[0]["owner"] == "bob"
    # 文档归入嵌套文件夹(改 frontmatter,不动磁盘路径)
    dp = tmp_path / "经验/订单缓存/经验.md"
    commands.set_doc_folder(w, dp, "线上事故/2026Q1", "bob")
    assert load(dp).frontmatter.get("folder") == "线上事故/2026Q1" and dp.exists()
    # 非创建者、非管理员不能删
    with pytest.raises(PermissionError):
        commands.delete_folder(w, "经验", "线上事故", "carol", is_admin=False)
    # 创建者删父文件夹 → 子文件夹一并删,文档移回根(不删文档)
    commands.delete_folder(w, "经验", "线上事故", "bob", is_admin=False)
    assert w.load_folders().get("经验", []) == []
    assert "folder" not in load(dp).frontmatter and dp.exists()
    # 管理员可删他人文件夹
    commands.create_folder(w, "经验", "调研", "alice")
    commands.delete_folder(w, "经验", "调研", "someone", is_admin=True)
    assert w.load_folders().get("经验", []) == []
    # 未知类型 / 重名
    with pytest.raises(ValueError):
        commands.create_folder(w, "乱写类型", "x", "bob")
    commands.create_folder(w, "经验", "复盘", "bob")
    with pytest.raises(FileExistsError):
        commands.create_folder(w, "经验", "复盘", "bob")
    # 旧数据(纯字符串、无 owner)任何人都能清理
    import json
    w.folders_file.write_text(json.dumps({"经验": ["旧文件夹"]}, ensure_ascii=False), encoding="utf-8")
    commands.delete_folder(w, "经验", "旧文件夹", "carol", is_admin=False)
    assert w.load_folders().get("经验", []) == []


def test_rename_folder_cascades_subfolders_and_docs(tmp_path):
    from kb.frontmatter import load
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/订单缓存/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    commands.create_folder(w, "经验", "线上事故", "bob")
    commands.create_folder(w, "经验", "线上事故/2026Q1", "bob")
    dp = tmp_path / "经验/订单缓存/经验.md"
    commands.set_doc_folder(w, dp, "线上事故/2026Q1", "bob")
    # 非创建者、非管理员不能重命名
    with pytest.raises(PermissionError):
        commands.rename_folder(w, "经验", "线上事故", "线上故障", "carol", is_admin=False)
    # 创建者重命名父文件夹 → 自身 + 子文件夹路径 + 文档 frontmatter 全部级联
    res = commands.rename_folder(w, "经验", "线上事故", "线上故障", "bob", is_admin=False)
    assert res["new"] == "线上故障"
    assert [f["path"] for f in w.load_folders()["经验"]] == ["线上故障", "线上故障/2026Q1"]
    assert load(dp).frontmatter.get("folder") == "线上故障/2026Q1" and dp.exists()
    # 重命名子文件夹:只改末段,父路径不变
    commands.rename_folder(w, "经验", "线上故障/2026Q1", "Q1复盘", "bob")
    assert [f["path"] for f in w.load_folders()["经验"]] == ["线上故障", "线上故障/Q1复盘"]
    assert load(dp).frontmatter.get("folder") == "线上故障/Q1复盘"
    # 同级重名 → 冲突;不存在 → 404;空名 → 400
    commands.create_folder(w, "经验", "线上故障/别的", "bob")
    with pytest.raises(FileExistsError):
        commands.rename_folder(w, "经验", "线上故障/别的", "Q1复盘", "bob")
    with pytest.raises(FileNotFoundError):
        commands.rename_folder(w, "经验", "不存在", "x", "bob")
    with pytest.raises(ValueError):
        commands.rename_folder(w, "经验", "线上故障", "  ", "bob")
    # 管理员可重命名他人文件夹
    commands.create_folder(w, "经验", "alice的", "alice")
    commands.rename_folder(w, "经验", "alice的", "改名了", "someone", is_admin=True)
    assert any(f["path"] == "改名了" for f in w.load_folders()["经验"])


def test_research_type_light_lint_and_listing(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    w = ws.Workspace(tmp_path)
    rp = tmp_path / "调研/NCA窗口现状/调研.md"
    # 一篇合规调研纪要:有"调研背景与目的"+"关键发现"(轻门槛),没有经验的决策 6 段
    _mkdoc(rp, "owner: bob\nauthor: bob\ndate: 2026-06-30\nstatus: Draft",
           "## 调研背景与目的\n摸清 NCA 货站窗口文件处理现状。\n\n"
           "## 现状描述\n司机递交纸质件,窗口初审。\n\n"
           "## 关键发现\n- 以主单为锚判定文件齐全性。\n\n"
           "## 待确认问题\n- HAWB 是否每次到窗?\n")
    # 目录型文档判定 + 类型发现
    assert ws.is_unit_doc(rp) and rp in w.research_docs()
    # 轻 lint:两段齐全 → 无 error(经验的"情境快照/关键决策"等一律不要求)
    errs = [f for f in lint.lint_path(rp, w) if f.level == "error"]
    assert errs == [], errs
    # 缺"关键发现" → 硬门槛拦住(error);但不会报缺"关键决策/结果/可复用教训"
    _mkdoc(rp, "owner: bob\nauthor: bob\ndate: 2026-06-30\nstatus: Draft",
           "## 调研背景与目的\n只有背景。\n")
    msgs = [f.message for f in lint.lint_path(rp, w) if f.level == "error"]
    assert any("关键发现" in m for m in msgs)
    assert not any("关键决策" in m or "可复用教训" in m for m in msgs)


def test_rename_doc_sets_title_keeps_slug(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/订单缓存/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/订单缓存/经验.md"
    # 非 owner、非管理员不能改
    with pytest.raises(PermissionError):
        commands.rename_doc(w, dp, "订单缓存踩坑复盘", "carol", is_admin=False)
    # owner 改 → 写入 frontmatter title;磁盘目录/slug 一律不动
    commands.rename_doc(w, dp, "订单缓存踩坑复盘", "bob", is_admin=False)
    assert load(dp).frontmatter.get("title") == "订单缓存踩坑复盘"
    assert dp.exists() and dp.parent.name == "订单缓存"
    # 空标题 → 400;管理员可改他人文档
    with pytest.raises(ValueError):
        commands.rename_doc(w, dp, "  ", "bob")
    commands.rename_doc(w, dp, "管理员改的", "someone", is_admin=True)
    assert load(dp).frontmatter.get("title") == "管理员改的"


def test_raw_sources_and_note(tmp_path):
    """溯源基座:raw 依据存 blob(不进 git)+ 登记 sources.json(git 追踪);说明.md 可读写。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/订单缓存/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/订单缓存/经验.md"
    # 上传两份 raw,登记进 sources.json;字节落在 .kb/raw(不进 git 文本树)
    e1 = commands.add_raw(w, dp, "调研纪要.pdf", b"%PDF-1.4 fake", "bob", note="现场调研")
    commands.add_raw(w, dp, "样本.png", b"\x89PNG fake", "bob")
    srcs = commands.load_sources(w, dp)
    assert {s["name"] for s in srcs} == {"调研纪要.pdf", "样本.png"}
    assert e1["sha256"] and e1["type"] == "pdf" and e1["size"] == len(b"%PDF-1.4 fake")
    assert (tmp_path / ".kb/raw/经验/订单缓存/调研纪要.pdf").exists()          # 字节在 blob store
    assert w.blobs.get(w.blob_ns(dp), "样本.png") == b"\x89PNG fake"
    # 说明.md 读写
    commands.set_note(w, dp, "这些 raw 是 06/25 现场采集的原件,以主单为准。", "bob")
    assert "现场采集" in commands.get_note(w, dp)
    # 移除一条 raw
    commands.remove_raw(w, dp, "样本.png", "bob")
    assert {s["name"] for s in commands.load_sources(w, dp)} == {"调研纪要.pdf"}
    assert not (tmp_path / ".kb/raw/经验/订单缓存/样本.png").exists()
    with pytest.raises(FileNotFoundError):
        commands.remove_raw(w, dp, "不存在.pdf", "bob")


def test_concurrent_add_raw_no_lost_update(tmp_path):
    """并发上传同一篇文档的多份 raw,sources.json 不丢更新(读-改-写在锁内)。"""
    import threading
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/并发/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/并发/经验.md"
    errs = []

    def up(i):
        try:
            commands.add_raw(w, dp, f"f{i}.txt", f"content {i}".encode(), "bob")
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=up, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert not errs, errs
    names = {s["name"] for s in commands.load_sources(w, dp)}
    assert names == {f"f{i}.txt" for i in range(12)}   # 12 份全在,无丢失


def test_create_shell(tmp_path):
    """建空壳文档(不调 AI):写好 frontmatter + 占位正文,可随后上传 raw + 提取。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    w = ws.Workspace(tmp_path)
    out = commands.create_shell(w, "经验", "订单缓存", "bob", folder="线上事故")
    assert out.name == "经验.md" and out.exists()
    fm = load(out).frontmatter
    assert fm["owner"] == "bob" and fm["status"] == "Draft" and fm["folder"] == "线上事故"
    with pytest.raises(FileExistsError):
        commands.create_shell(w, "经验", "订单缓存", "bob")   # 重名
    with pytest.raises(ValueError):
        commands.create_shell(w, "经验", "  ", "bob")          # 空名
    out2 = commands.create_shell(w, "调研", "NCA调研", "bob")
    assert out2.name == "调研.md" and out2.exists()


def test_extract_anchor_validation_drops_fabricated():
    body = "结论A [[src:纪要.txt#c1]]。结论B 引了不存在的块 [[src:假.pdf#c9]]。"
    clean, dropped = commands._validate_anchors(body, {"纪要.txt#c1"})
    assert "[[src:纪要.txt#c1]]" in clean and "假.pdf#c9" not in clean and dropped == 1


def test_extract_from_raw_writes_anchored_body(tmp_path, monkeypatch):
    from kb import llm
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/缓存/经验.md", "owner: bob", "## 情境\n旧正文\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/缓存/经验.md"
    commands.add_raw(w, dp, "纪要.txt", "决定用 Redis 旁路缓存。\n\np99 从 220ms 降到 38ms。".encode("utf-8"), "bob")
    monkeypatch.setattr(llm, "available", lambda: True)

    def fake(system, user, **k):   # 模拟 LLM:一条挂真实块 id、一条挂编造 id
        ids = re.findall(r"\[([^\]]+#c\d+)\]", user)
        real = ids[0] if ids else "纪要.txt#c1"
        return f"## 关键决策\n- 上 Redis 旁路缓存 [[src:{real}]]\n- 编造出处的一条 [[src:假.pdf#c9]]\n"

    monkeypatch.setattr(llm, "complete", fake)
    res = commands.extract_from_raw(w, dp, "bob")
    assert res["chunks"] >= 1 and res["dropped"] == 1        # 编造锚点被丢弃
    body = load(dp).body
    assert "src:纪要.txt" in body and "假.pdf#c9" not in body  # 真实锚点留、幻觉锚点去
    # 没有 raw / 没有 LLM 的边界
    _mkdoc(tmp_path / "经验/空的/经验.md", "owner: bob", "## 情境\nx\n")
    with pytest.raises(ValueError):
        commands.extract_from_raw(w, tmp_path / "经验/空的/经验.md", "bob")


def test_extract_from_raw_handles_images(tmp_path, monkeypatch):
    """图片 raw → Claude 视觉:切成 image 块、走 complete_blocks(多模态),锚点照样校验。"""
    from kb import llm
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/图证/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/图证/经验.md"
    commands.add_raw(w, dp, "流程图.png", b"\x89PNG\r\n\x1a\n fake-image-bytes", "bob")
    chunks, skipped = commands._chunk_raw(w, dp)
    assert len(chunks) == 1 and chunks[0]["kind"] == "image"
    assert chunks[0]["id"] == "流程图.png#img" and chunks[0]["media_type"] == "image/png"

    monkeypatch.setattr(llm, "available", lambda: True)
    captured = {}

    def fake_blocks(system, content, **k):   # 多模态路径
        captured["content"] = content
        return "## 情境快照\n- 流程分三步 [[src:流程图.png#img]]\n- 编造出处 [[src:无此图.png#img]]\n"

    def no_text(*a, **k):
        raise AssertionError("有图时应走 complete_blocks,不该用纯文本 complete")

    monkeypatch.setattr(llm, "complete_blocks", fake_blocks)
    monkeypatch.setattr(llm, "complete", no_text)
    res = commands.extract_from_raw(w, dp, "bob")
    assert res["dropped"] == 1                                   # 编造锚点丢弃
    assert any(b.get("type") == "image" for b in captured["content"])  # 确实把图片当 image 块喂了
    body = load(dp).body
    assert "src:流程图.png#img" in body and "无此图.png#img" not in body


def test_chunk_pdf_by_page(tmp_path, monkeypatch):
    """PDF 按页切:锚点带页号 #p<n>(可精确跳页),空页跳过、页号不错位。"""
    from kb import extract
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/pdf证/经验.md", "owner: bob", "## 情境\nx\n")
    w = ws.Workspace(tmp_path)
    dp = tmp_path / "经验/pdf证/经验.md"
    commands.add_raw(w, dp, "报告.pdf", b"%PDF fake", "bob")
    monkeypatch.setattr(extract, "pdf_pages", lambda data: ["第一页:结论A", "", "第三页:结论C"])
    chunks, skipped = commands._chunk_raw(w, dp)
    assert [c["id"] for c in chunks] == ["报告.pdf#p1", "报告.pdf#p3"]   # 空页跳过,页号保留
    assert all(c["kind"] == "text" for c in chunks)


def test_search_corpus_ranks_across_docs(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/缓存/经验.md", "owner: a", "## 情境快照\n用 Redis 旁路缓存扛高并发只读查询。\n")
    _mkdoc(tmp_path / "经验/鉴权/经验.md", "owner: a", "## 情境快照\n统一鉴权走 auth-service 校验 token。\n")
    w = ws.Workspace(tmp_path)
    hits = commands.search_corpus(w, "Redis 缓存")
    assert hits and "缓存" in hits[0]["path"] and hits[0]["snippet"]
    hits2 = commands.search_corpus(w, "鉴权 token")
    assert hits2 and "鉴权" in hits2[0]["path"]
    assert commands.search_corpus(w, "") == []   # 空查询不报错
    # 关键词只在标题、正文没提 → 也应搜得到(标题计入检索,回归 Efiling 那个 bug)
    _mkdoc(tmp_path / "调研/Efiling调研/调研.md", "owner: a\ntitle: Efiling调研",
           "## 现状描述\n窗口人员递交纸质件,后端录入归档。\n")
    w2 = ws.Workspace(tmp_path)
    hitsE = commands.search_corpus(w2, "efiling")
    assert hitsE and any("Efiling" in h["path"] for h in hitsE)


def test_search_docs_top_similar(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/缓存/经验.md", "owner: a", "## 情境快照\n用 Redis 旁路缓存扛高并发只读查询。\n")
    _mkdoc(tmp_path / "经验/鉴权/经验.md", "owner: a", "## 情境快照\n统一鉴权走 auth-service 校验 token。\n")
    w = ws.Workspace(tmp_path)
    docs = commands.search_docs(w, "Redis 缓存", k=3)
    assert docs and "缓存" in docs[0]["path"] and len(docs) <= 3
    assert commands.search_docs(w, "") == []


def test_compile_assets_prefilters_when_many(tmp_path):
    from kb.frontmatter import load
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    cdir = tmp_path / "shared" / "contracts"; cdir.mkdir(parents=True)
    _mkdoc(cdir / "user-auth.md", "summary: 统一鉴权契约", "# user-auth\n定义。\n")
    _mkdoc(cdir / "order-api.md", "summary: 订单 API 契约", "# order-api\n定义。\n")
    _mkdoc(tmp_path / "经验/x/经验.md", "owner: a", "## 情境快照\n关于 user-auth 鉴权。\n")
    w = ws.Workspace(tmp_path)
    exp = load(tmp_path / "经验/x/经验.md")
    a1 = commands._compile_assets(w, exp)
    assert "user-auth" in a1 and "order-api" in a1 and "未列出" not in a1   # 少 → 全给
    for i in range(commands.COMPILE_CONTRACT_CAP + 5):                      # 变多 → 预筛
        _mkdoc(cdir / f"c{i}.md", f"summary: 无关契约{i}", f"# c{i}\n内容{i}。\n")
    a2 = commands._compile_assets(ws.Workspace(tmp_path), exp)
    assert "未列出" in a2 and a2.count("- `") == commands.COMPILE_CONTRACT_CAP   # 只列 top-CAP + 一行提示


def test_ask_kb_degrades_without_llm(tmp_path, monkeypatch):
    """无 LLM 时问知识库退化成检索:仍返回命中片段(available=False)。"""
    from kb import llm
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/缓存/经验.md", "owner: a", "## 情境快照\nRedis 旁路缓存。\n")
    monkeypatch.setattr(llm, "available", lambda: False)
    r = commands.ask_kb(ws.Workspace(tmp_path), "缓存怎么做")
    assert r["available"] is False and r["sources"]


def test_critic_drops_hallucinated_loc():
    body = "## API 契约\nGET /orders 返回 order_id\n"
    findings = [
        {"type": "guess", "loc": "order_id", "what_id_assume": "真实引用"},
        {"type": "guess", "loc": "user_token 字段", "what_id_assume": "瞎编的引用"},
        {"type": "guess", "loc": "", "what_id_assume": "没给位置"},
    ]
    kept, dropped = commands._filter_hallucinated_loc(findings, body)
    locs = [f["loc"] for f in kept]
    assert "order_id" in locs and "" in locs
    assert "user_token 字段" not in locs and dropped == 1


def test_critic_routes_to_insight_not_questions(tmp_path, monkeypatch):
    """干跑批评:发现作为「全篇洞察」建议返回,**不再创建开放问题**(留言&提问只做团队交互)。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    spec = tmp_path / "工程转化/svc/工程转化.md"
    _mkdoc(spec, "owner: bob", "## 数据契约\nx\n## API 契约\ny\n")
    monkeypatch.setattr("kb.llm.available", lambda: True)
    monkeypatch.setattr("kb.llm.complete_json", lambda *a, **k: {"findings": [
        {"type": "MISSING", "loc": "API 契约", "what_id_assume": "没写鉴权", "blocking": True},
        {"type": "GUESS", "loc": "数据契约", "what_id_assume": "字段类型靠猜", "blocking": False},
    ]})
    w = ws.Workspace(tmp_path)
    r = commands.critic(w, "svc")
    assert r["available"] and r["summary"] and len(r["suggestions"]) == 2
    assert any("🔴" in s for s in r["suggestions"])       # 阻塞项标红优先
    assert w.question_files_for(spec) == []               # 关键:一个开放问题都没建


def test_insight_degrades_without_llm(tmp_path, monkeypatch):
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    _mkdoc(tmp_path / "经验/x/经验.md", "owner: bob", "## 情境\nx\n")
    monkeypatch.setattr("kb.llm.available", lambda: False)
    r = commands.insight(ws.Workspace(tmp_path), tmp_path / "经验/x/经验.md")
    assert r["available"] is False and r["summary"] == "" and r["suggestions"] == []


def test_draft_catalogs_new_doc_in_index(tmp_path, monkeypatch):
    """回路接进 draft:新起草的经验应自动出现在 index.md(无 LLM 也生效)。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "constraints.md").write_text("x", encoding="utf-8")
    src = tmp_path / "src.md"
    src.write_text("一些粗略想法", encoding="utf-8")
    monkeypatch.setattr("kb.llm.available", lambda: False)   # 走 stub 路径,不调 LLM
    commands.draft(ws.Workspace(tmp_path), src, "新经验", "bob")
    idx = (tmp_path / "index.md").read_text(encoding="utf-8")
    assert "[新经验](经验/新经验/经验.md)" in idx
