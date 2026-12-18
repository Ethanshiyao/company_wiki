"""文档域:文件夹 + Markdown 的读写、历史、回收站、附件、星图、检索(存储库)。"""
import pytest
from conftest import seed

from kb import docs, search
from kb import workspace as ws


@pytest.fixture
def w(tmp_path):
    w = ws.init(tmp_path)
    seed(w, {"订单/缓存策略.md": "---\ntitle: 订单缓存策略\nowner: tom\n---\n# 订单缓存策略\n\n大促期间订单查询 QPS 翻倍。\n\n"
                               "## 结论\n已完结订单缓存 5 分钟,见 [[限流]]。\n",
             "订单/限流.md": "# 限流\n\n令牌桶,每秒 500。\n", "说明.md": "根目录文档\n"})
    return w


def live(w, rel):
    return any(d["path"] == rel for d in docs.tree(w)["docs"])


def test_tree_and_get(w):
    t = docs.tree(w)
    assert t["folders"] == ["订单"]
    by = {d["path"]: d for d in t["docs"]}
    assert by["订单/缓存策略.md"]["title"] == "订单缓存策略" and by["订单/缓存策略.md"]["owner"] == "tom"
    assert by["订单/限流.md"]["title"] == "限流" and by["订单/限流.md"]["updated_by"] == "seed"
    d = docs.get(w, "订单/缓存策略.md")
    assert d["body"].startswith("# 订单缓存策略") and d["history"][0]["author"] == "seed"


def test_hidden_and_traversal_blocked(w):
    for bad in [".kb/secret.md", "../etc/passwd.md", ".git/HEAD", "a/../b.md"]:
        with pytest.raises(PermissionError):
            docs.get(w, bad)


def test_create_save_conflict(w):
    rel = docs.create(w, "订单", "退款流程", "tom")
    assert rel == "订单/退款流程.md" and docs.create(w, "订单", "退款流程", "tom") == "订单/退款流程-2.md"
    d = docs.get(w, rel)
    docs.save(w, rel, "# 退款\n新正文\n", d["content_hash"], "bob")
    d2 = docs.get(w, rel)
    assert d2["owner"] == "tom" and d2["history"][0]["author"] == "bob" and len(d2["history"]) == 2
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
    assert not live(w, new) and [t["path"] for t in docs.trash(w)] == [new]
    docs.create(w, "网关", "限流", "amy")                                   # 同名新文档和回收站里的旧文档共存
    with pytest.raises(ValueError):
        docs.restore(w, new, "tom")
    docs.delete(w, new, "amy")
    docs.restore(w, new, "tom")
    assert docs.get(w, new)["title"] == "限流规则" and docs.attachments(w, new)       # 恢复的是最近删的那篇


def test_history_diff_restore_to(w):
    rel = "订单/限流.md"
    first = docs.history(w, rel)[0]["rev"]
    docs.save(w, rel, "# 限流\n改成 600\n", "", "tom")
    assert "+改成 600" in docs.diff(w, rel, docs.history(w, rel)[0]["rev"])
    docs.restore_to(w, rel, first, "amy")
    assert "500" in docs.get(w, rel)["body"] and docs.history(w, rel)[0]["subject"].startswith("还原到 v1")


def test_folder_rename_and_delete(w):
    docs.attach(w, "订单/限流.md", "a.txt", b"x")
    new = docs.folder_rename(w, "订单", "交易", "tom")
    assert new == "交易" and live(w, "交易/限流.md") and docs.attachments(w, "交易/限流.md")
    assert docs.tree(w)["folders"] == ["交易"]
    docs.folder_delete(w, "交易", "tom")
    assert docs.tree(w)["folders"] == []
    assert {t["path"] for t in docs.trash(w)} == {"交易/限流.md", "交易/缓存策略.md"}


def test_attachment_text(w, monkeypatch):
    """附件上传即解析:文本类抽字,图片让模型转写;解析出的文字进检索、给 AI 读(图片连原图),删附件时一起清掉。"""
    from kb import agent, attext, llm, search
    for name, data in [("notes.txt", "附件里的事实"), ("job.py", "def settle(): pass  # 结算批处理入口"),
                       ("页.html", "<p>运费险<b>七天</b>内可退</p>"), ("记.md", "# 纪要\n仓库盘点每月一次")]:
        docs.attach(w, "说明.md", name, data.encode())
        assert attext.index(w, "说明.md", name)["how"] == "text"
    assert attext.read(w, "说明.md", "notes.txt")["text"] == "附件里的事实"
    assert "<b>" not in attext.read(w, "说明.md", "页.html")["text"]
    hit = search.search(w, "结算批处理入口")[0]
    assert (hit["path"], hit["heading"]) == ("说明.md", "附件 job.py")

    png, seen = b"\x89PNG\r\n\x1a\n" + b"0" * 32, []
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "complete_blocks", lambda system, content, **k: seen.append(content) or "退款超过 5000 元由财务总监审批")
    docs.attach(w, "说明.md", "流程.png", png)
    assert attext.index(w, "说明.md", "流程.png", png)["how"] == "vision" and seen[0][0]["type"] == "image"
    assert search.search(w, "财务总监审批")[0]["heading"] == "附件 流程.png"
    out = agent.TOOLS["read_attachment"].fn(agent.Env(workspace=w, user="tom"), "说明.md", "流程.png")
    assert "财务总监" in out[0]["text"] and out[1]["type"] == "image"            # 文字 + 原图一起回给模型
    docs.attach(w, "说明.md", "扫描.pdf", b"%PDF-1.4 no text")                    # 抽不出字的 PDF → 整份给模型看
    assert attext.index(w, "说明.md", "扫描.pdf")["how"] == "vision" and seen[-1][0]["type"] == "document"

    (w.root / ".kb" / "raw" / docs._ns(w, "说明.md") / "旧.txt").write_text("老附件没解析过")   # 功能上线前就有的附件
    assert [a["how"] for a in docs.attachments(w, "说明.md") if a["name"] == "旧.txt"] == [""]
    assert attext.backfill(w) == 1 and search.search(w, "老附件没解析过")[0]["heading"] == "附件 旧.txt"
    docs.detach(w, "说明.md", "流程.png")
    assert "附件 流程.png" not in [h["heading"] for h in search.search(w, "财务总监审批")]
    assert "流程.png" not in [a["name"] for a in docs.attachments(w, "说明.md")]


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


def test_grep_exact_regex_and_case(w):
    seed(w, {"接口/错误码.md": "# Error codes\n\nE1042 order not found\nSee GET /v2/orders/{id}\nretry e1042 later\n"})
    r = search.grep(w, "E1042", ignore_case=False)
    assert [d["path"] for d in r["docs"]] == ["接口/错误码.md"] and r["docs"][0]["lines"] == [(3, "E1042 order not found")]
    assert search.grep(w, "e1042")["docs"][0]["total"] == 2                     # 默认忽略大小写
    assert search.grep(w, "/v2/orders/{id}")["docs"]                            # 特殊字符按原文
    assert search.grep(w, r"E\d{4}", regex=True)["docs"][0]["total"] == 2
    assert search.grep(w, "E1042", folder="订单")["docs"] == []
    with pytest.raises(ValueError):
        search.grep(w, "(", regex=True)


def test_english_search(w):
    seed(w, {"guides/refund.md": "# Refund policy\n\n## Cancellation\nOrders can be cancelled within 7 days.\n",
             "guides/shipping.md": "# Shipping\n\nLabels are printed at the warehouse.\n"})
    assert search.search(w, "order cancellation")[0]["path"] == "guides/refund.md"   # orders ↔ order
    assert search.search(w, "label printing", per_doc=True)[0]["path"] == "guides/shipping.md"


def test_graph_each_system_and_db_is_a_star(w):
    for rel in ["系统/接口/WMS/入库.md", "系统/接口/WMS/出库.md", "系统/接口/CBS/订单.md", "系统/数据库/prd_cbs/t_order.md"]:
        docs.upsert(w, rel, rel.rsplit("/", 1)[-1][:-3], "内容", "system", "seed")
    n = {x["id"]: x for x in docs.graph(w)["nodes"]}
    assert n["系统/接口/WMS"]["kind"] == "Folder" and n["系统/接口/WMS"]["size"] == 2 and n["系统/接口/WMS"]["title"] == "WMS"
    assert n["系统/数据库/prd_cbs"]["summary"].startswith("数据库 · 1")
    assert n["系统/接口/CBS/订单.md"]["parent"] == "系统/接口/CBS" and "系统" not in n     # 不再有一整颗「系统」大星
    assert n["订单"]["kind"] == "Folder"                                                      # 普通顶层文件夹照旧


def test_notes_layer(w):
    from kb import agent, notes, search
    A, B = "订单/缓存策略.md", "订单/限流.md"
    nid = notes.save(w, [A + "#ttl", B], "缓存 TTL 的单位是秒,不是分钟;限流阈值按租户算", "tom")
    d = docs.get(w, A)
    assert d["notes"][0]["id"] == nid and "人工补充" not in d["body"]              # 条目不写进原始文档
    assert [x["path"] for x in d["links"]] == [B] and d["links"][0]["origin"] == "human"   # 同一条知识挂的对象彼此相关
    assert {"s": A, "d": B} in docs.graph(w)["edges"]                                # 星图连线读关联层
    hit = search.search(w, "TTL 单位", k=3)[0]
    assert hit["path"] in (A, B) and hit["heading"] == "人工补充"                    # 检索能搜到条目,记在对象名下
    assert any(ln[0] == f"人工补充 #{nid}" for g in search.grep(w, "按租户算")["docs"] for ln in g["lines"])
    env = agent.Env(w, "vic")
    out = agent.TOOLS["read_doc"].fn(env, A)
    assert f"条目 #{nid}" in out and "字段 ttl" in out and "相关对象" in out and B in out   # AI 读文档时带出条目和相关对象
    assert "人工补充" in agent.add_sources(env, search.search(w, "大促 QPS", k=2))    # 命中文档的别的段落,也带出它的条目
    n2 = notes.save(w, [A], "缓存 TTL 的单位是秒;大促期间改为 60 秒", "tom", replaces=nid)
    live_ = docs.get(w, A)["notes"]
    assert {n["id"]: n["status"] for n in live_} == {nid: "void", n2: "active"} and f"#{n2}" in live_[1]["reason"]
    assert docs.get(w, A)["links"] == [] and f"条目 #{nid}" not in agent.TOOLS["read_doc"].fn(env, A)   # 作废的不再被使用
    notes.link(w, A, B, "同一流程", "都在下单链路上", "tom")
    assert docs.get(w, B)["links"][0]["kind"] == "同一流程"
    with pytest.raises(ValueError):
        notes.save(w, ["不存在.md"], "x", "tom")


def test_business_mirrors_systems_on_star_map(w, monkeypatch):
    """业务/<系统名> 各成一颗星,和同一系统的接口星、数据库星编成一组并连线;系统/ 下不收附件。"""
    for rel in ["系统/接口/tl_cbs/订单.md", "系统/数据库/prd_cbs_2.0/t_order.md", "系统/数据库/prd_oversea_wms/t_pallet.md",
                "系统/接口/API DOC/仓库主单.md", "业务/CBS/退款流程.md"]:
        docs.upsert(w, rel, rel.rsplit("/", 1)[-1][:-3], "内容", "system", "seed")
    assert docs.systems(w) == {"CBS": ["系统/接口/tl_cbs", "系统/数据库/prd_cbs_2.0"]}            # 没配置时按名字包含来认
    monkeypatch.setenv("KB_SYSTEMS", "WMS=prd_oversea_wms, API DOC")
    docs.ensure_business(w)                                                                      # 配了的系统自动建文件夹
    assert {"业务/WMS", "业务/跨系统"} <= set(docs.tree(w)["folders"])
    assert docs.systems(w)["WMS"] == ["系统/接口/API DOC", "系统/数据库/prd_oversea_wms"]
    g = docs.graph(w)
    n = {x["id"]: x for x in g["nodes"]}
    assert n["业务/CBS"]["kind"] == "Folder" and n["业务/CBS"]["group"] == "CBS" and "业务" not in n
    assert n["业务/CBS/退款流程.md"]["parent"] == "业务/CBS" and n["系统/接口/tl_cbs"]["group"] == "CBS"
    assert n["系统/接口/API DOC"]["summary"].startswith("WMS · 接口") and n["业务/WMS"]["size"] == 0
    assert {"s": "业务/CBS", "d": "系统/数据库/prd_cbs_2.0"} in g["edges"] and {"s": "业务/WMS", "d": "系统/接口/API DOC"} in g["edges"]
    order = [x["id"] for x in g["nodes"] if x["kind"] == "Folder"]
    assert abs(order.index("业务/CBS") - order.index("系统/接口/tl_cbs")) <= 2                   # 同组相邻
    with pytest.raises(ValueError):
        docs.attach(w, "系统/接口/tl_cbs/订单.md", "a.txt", b"x")
    from kb import agent
    mk = agent.TOOLS["create_doc"].fn                                                            # AI 新建:文件夹已有或没有都行,系统/ 下不行
    assert mk(agent.Env(w, "tom"), "业务/WMS", "托盘盘点", "正文").endswith("业务/WMS/托盘盘点.md")
    assert mk(agent.Env(w, "tom"), "业务/BMS/计费", "账期", "正文").endswith("业务/BMS/计费/账期.md")
    with pytest.raises(ValueError):
        mk(agent.Env(w, "tom"), "系统/数据库", "x", "y")


def test_ai_suggestions_and_gaps_need_a_human(w):
    """AI 的推断只进待确认清单:确认前不进人工补充、不进检索;确认后署确认人的名字,对应的知识缺口消失。"""
    from kb import agent, notes, search
    A, B = "订单/缓存策略.md", "订单/限流.md"
    flag = agent.TOOLS["flag_gap"].fn
    env = agent.Env(w, "vic")
    assert "flag_gap" in agent.read_tools()                                                      # 只读的问答里也能用
    out = flag(env, [A + "#ttl", "编的/没有.md"], "ttl 的单位", "ttl 的单位很可能是秒", "同表其他时间字段都是秒")
    assert "AI 建议" in out and "没有重复记" in flag(env, [A + "#ttl"], "TTL 单位是什么", "应该是秒", "")   # 同一对象不重复提
    flag(env, [], "退货运费谁承担")                                                               # 没有对应文档、也没有推断:只记缺口
    gaps = {g["target"]: g for g in notes.gaps(w)}
    assert gaps[A + "#ttl"]["hits"] == 2 and gaps[""]["topic"] == "退货运费谁承担" and len(gaps) == 2
    sug = notes.listing(w, "suggest")[0]
    assert sug["author"] == "AI" and notes.pending(w) == {"suggest": 1, "review": 0, "gaps": 2}
    read = agent.TOOLS["read_doc"].fn(env, A)
    assert "待确认的 AI 建议" in read and "人工补充" not in read                                  # AI 看得到有人提过,但不当事实
    assert not search.search(w, "很可能是秒") and notes.for_docs(w, [A]) == {}                    # 不进检索、不参与解读
    notes.confirm(w, sug["id"], "tom", "ttl 的单位是秒")
    n = notes.for_docs(w, [A])[A][0]
    assert (n["author"], n["status"], n["body"]) == ("tom", "active", "ttl 的单位是秒")
    assert [g["target"] for g in notes.gaps(w)] == [""] and search.search(w, "单位是秒")[0]["heading"] == "人工补充"
    flag(env, [B], "限流阈值口径")
    notes.save(w, [B], "限流阈值按租户算", "tom")                                                 # 人直接补上了 → 缺口自动消失
    assert [g["target"] for g in notes.gaps(w)] == [""]
    with pytest.raises(ValueError):
        notes.confirm(w, sug["id"], "tom")                                                       # 已确认的不能再确认
