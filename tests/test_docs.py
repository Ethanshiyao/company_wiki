"""文档域:文件夹 + Markdown 的读写、历史、回收站、附件、星图、检索。"""
import pytest

from kb import docs, search, vcs
from kb import workspace as ws


@pytest.fixture
def w(tmp_path):
    w = ws.init(tmp_path)
    (tmp_path / "订单").mkdir()
    (tmp_path / "订单/缓存策略.md").write_text(
        "---\ntitle: 订单缓存策略\nowner: tom\n---\n# 订单缓存策略\n\n大促期间订单查询 QPS 翻倍。\n\n"
        "## 结论\n已完结订单缓存 5 分钟,见 [[限流]]。\n", encoding="utf-8")
    (tmp_path / "订单/限流.md").write_text("# 限流\n\n令牌桶,每秒 500。\n", encoding="utf-8")
    (tmp_path / "说明.md").write_text("根目录文档\n", encoding="utf-8")
    vcs.snapshot(tmp_path, [], "seed", author="seed")
    return w


def test_tree_and_get(w):
    t = docs.tree(w)
    assert t["folders"] == ["订单"]
    by = {d["path"]: d for d in t["docs"]}
    assert by["订单/缓存策略.md"]["title"] == "订单缓存策略" and by["订单/缓存策略.md"]["owner"] == "tom"
    assert by["订单/限流.md"]["title"] == "限流" and by["订单/限流.md"]["updated_by"] == "seed"
    d = docs.get(w, "订单/缓存策略.md")
    assert d["body"].startswith("# 订单缓存策略") and d["history"][0]["author"] == "seed"


def test_hidden_and_traversal_blocked(w):
    (w.root / ".kb/secret.md").write_text("x", encoding="utf-8")
    assert all(not p["path"].startswith(".kb") for p in docs.tree(w)["docs"])
    for bad in [".kb/secret.md", "../etc/passwd.md", ".git/HEAD"]:
        with pytest.raises(PermissionError):
            docs.get(w, bad)


def test_create_save_conflict_keeps_frontmatter(w):
    rel = docs.create(w, "订单", "退款流程", "tom")
    assert rel == "订单/退款流程.md" and docs.create(w, "订单", "退款流程", "tom") == "订单/退款流程-2.md"
    d = docs.get(w, rel)
    docs.save(w, rel, "# 退款\n新正文\n", d["content_hash"], "bob")
    assert "owner: tom" in (w.root / rel).read_text(encoding="utf-8")       # frontmatter 原样保留
    assert vcs.history(w.root, rel)[0].author == "bob"
    with pytest.raises(docs.Conflict):                                    # 拿旧 hash 再存 → 冲突
        docs.save(w, rel, "覆盖", d["content_hash"], "amy")


def test_rename_move_delete_restore(w):
    docs.rename(w, "订单/限流.md", "限流规则", "tom")
    assert docs.get(w, "订单/限流.md")["title"] == "限流规则"
    docs.attach(w, "订单/限流.md", "压测.txt", "峰值 800".encode())
    docs.folder_new(w, "网关", "tom")
    new = docs.move(w, "订单/限流.md", "网关", "tom")
    assert new == "网关/限流.md" and docs.attachments(w, new)[0]["name"] == "压测.txt"   # 附件跟着走
    docs.delete(w, new, "tom")
    assert not (w.root / new).exists() and [t["path"] for t in docs.trash(w)] == [new]
    docs.restore(w, new, "tom")
    assert (w.root / new).exists() and docs.trash(w) == []


def test_history_diff_restore_to(w):
    rel = "订单/限流.md"
    first = vcs.history(w.root, rel)[0].rev
    docs.save(w, rel, "# 限流\n改成 600\n", "", "tom")
    assert "+改成 600" in docs.diff(w, rel, vcs.history(w.root, rel)[0].rev)
    docs.restore_to(w, rel, first, "amy")
    assert "500" in (w.root / rel).read_text(encoding="utf-8")


def test_folder_rename_and_delete(w):
    docs.attach(w, "订单/限流.md", "a.txt", b"x")
    new = docs.folder_rename(w, "订单", "交易", "tom")
    assert new == "交易" and (w.root / "交易/限流.md").exists() and docs.attachments(w, "交易/限流.md")
    docs.folder_delete(w, "交易", "tom")
    assert not (w.root / "交易").exists()
    assert {t["path"] for t in docs.trash(w)} == {"交易/限流.md", "交易/缓存策略.md"}


def test_attachment_text(w):
    docs.attach(w, "说明.md", "notes.txt", "附件里的事实".encode())
    assert docs.attachment_text(w, "说明.md", "notes.txt") == "附件里的事实"
    docs.detach(w, "说明.md", "notes.txt")
    assert docs.attachments(w, "说明.md") == []


def test_graph_folders_are_big_stars(w):
    g = docs.graph(w)
    kinds = {n["id"]: n for n in g["nodes"]}
    assert kinds["订单"]["kind"] == "Folder" and kinds["订单"]["size"] == 2
    assert kinds["订单/限流.md"]["parent"] == "订单" and kinds["说明.md"]["parent"] is None
    assert {"s": "订单/缓存策略.md", "d": "订单/限流.md"} in g["edges"]          # [[限流]] 链接成连线


def test_search(w):
    hits = search.search(w, "令牌桶")
    assert hits[0]["path"] == "订单/限流.md"
    assert search.search(w, "订单缓存", per_doc=True)[0]["path"] == "订单/缓存策略.md"
    assert search.search(w, "") == []
