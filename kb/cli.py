"""`kb` command-line entry point.

Deterministic commands (lint / oq / graph / export / new / init) work offline.
LLM commands (draft / compile / critic / deposit) need ANTHROPIC_API_KEY; without
it they print the prompt and write a stub instead of failing.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import auth, commands, export, graph, lint, memory, oq, review, templates, vcs
from . import workspace as ws


def _load_dotenv() -> None:
    """Load KEY=value lines from ./.env (and $KB_WORKSPACE/.env) into the env,
    without overriding values already set. Zero-dependency; explicit exports win.
    Lets you put ANTHROPIC_API_KEY / KB_SECRET in a .env once instead of exporting
    in every shell."""
    candidates = [Path(".env")]
    wsroot = os.environ.get("KB_WORKSPACE")
    if wsroot:
        candidates.append(Path(wsroot) / ".env")
    seen: set[Path] = set()
    for p in candidates:
        rp = p.resolve()
        if rp in seen or not p.exists():
            continue
        seen.add(rp)
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, sep, val = line.partition("=")
            if not sep:
                continue
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _ws() -> ws.Workspace:
    try:
        return ws.discover()
    except FileNotFoundError as e:
        print(f"错误: {e}", file=sys.stderr)
        raise SystemExit(2)


# --- init -------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    for d in [ws.EXPERIENCE_DIR, ws.ENGINEERING_DIR, ws.CONTRACTS_DIR, ws.QUESTIONS_DIR, ws.MEMORY_DIR]:
        (root / d).mkdir(parents=True, exist_ok=True)
    _seed(root / "constraints.md", "# 组织技术约束\n\n## 技术栈白名单\n- 语言: \n- 存储: \n\n## 禁用\n- \n\n## 命名规范\n- \n\n## 必用内部库\n- \n")
    _seed(root / "index.md", "# 知识库目录\n\n## 项目经验\n\n## 工程转化\n")
    _seed(root / "memory/entities.md", "# 实体 / 规范锚点表(GENERATED-ish:由沉淀时重新摘取,勿大改)\n\n")
    _seed(root / "memory/conflicts.md", "# 矛盾台账(append-only)\n\n")
    print(f"✓ 已初始化知识库工作区: {root}")
    print("  下一步: git init && git add -A && git commit -m 'init kb'")
    return 0


def _seed(path: Path, content: str) -> None:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


# --- new --------------------------------------------------------------------

def cmd_new(args: argparse.Namespace) -> int:
    w = _ws()
    owner = args.owner or "owner"
    if args.kind == "经验":
        path = w.experience_dir / args.slug / "经验.md"
        body = templates.experience(args.slug, owner)
    elif args.kind == "工程转化":
        path = w.engineering_dir / args.slug / "工程转化.md"
        body = templates.engineering(args.slug, owner)
    elif args.kind == "canonical":
        path = w.root / "canonical" / f"{args.slug}.md"
        body = templates.canonical(args.slug, owner)
    elif args.kind == "contract":
        path = w.contracts_dir / f"{args.slug}.md"
        body = templates.contract(args.slug, owner)
    else:
        print(f"未知类型: {args.kind}", file=sys.stderr)
        return 2
    if path.exists():
        print(f"已存在: {w.rel(path)}", file=sys.stderr)
        return 1
    if args.kind in ("经验", "工程转化"):   # 创建"第一屏"去重(DESIGN §9):告警不阻塞
        sims = memory.similar_docs(w, slug=args.slug)
        if sims:
            print(f"⚠ 已有 {len(sims)} 篇相似,确认不是重复再建:")
            for s in sims:
                print(f"    - {s['path']} — {s['summary']}({s['why']})")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    print(f"✓ 已创建 {w.rel(path)}")
    return 0


# --- lint -------------------------------------------------------------------

def cmd_lint(args: argparse.Namespace) -> int:
    w = _ws()
    if args.path:
        paths = [Path(args.path).resolve()]
    else:
        paths = w.all_docs()
    if not paths:
        print("没有可检查的文档。")
        return 0
    n_err = 0
    for p in paths:
        findings = lint.lint_path(p, w)
        errs = [f for f in findings if f.level == "error"]
        n_err += len(errs)
        if findings:
            print(f"{w.rel(p)}:")
            for f in findings:
                print(f)
        else:
            print(f"{w.rel(p)}: ✓")
    print(f"\n{'✗' if n_err else '✓'} {len(paths)} 篇文档,{n_err} 个 error")
    return 1 if n_err else 0


def cmd_reindex(args: argparse.Namespace) -> int:
    """重建派生记忆(index.md + entities.md)使其与文档现状对齐,并提交一次。"""
    w = _ws()
    changed = memory.refresh(w)
    if not changed:
        print("索引已是最新,无需更新。")
        return 0
    if vcs.is_repo(w.root):
        vcs.snapshot(w.root, changed, "reindex (rebuild index.md + entities.md)", author="kb")
    print("已重建:", "、".join(changed))
    return 0


# --- oq ---------------------------------------------------------------------

def cmd_oq(args: argparse.Namespace) -> int:
    w = _ws()
    if args.oq_cmd == "sync":
        res = oq.sync(w)
        print(res.report())
        return 0 if res.ok else 1
    if args.oq_cmd == "gate":
        res = oq.gate(w, Path(args.doc).resolve())
        print(res.report())
        return 0 if res.passed else 1
    if args.oq_cmd == "new":
        qid = oq.new(w, Path(args.doc).resolve(), args.question, qtype=args.type,
                     source_person=args.source_person or "", blocks=not args.non_blocking)
        print(f"✓ 已创建 {qid} 并在 {args.doc} 末尾插入锚点")
        return 0
    return 2


# --- graph ------------------------------------------------------------------

def cmd_graph(args: argparse.Namespace) -> int:
    w = _ws()
    g = graph.build(w)
    if args.graph_cmd == "build":
        print(f"✓ 节点 {len(g.nodes)} · 边 {len(g.edges)} · dangling {len(g.dangling)}")
        if g.dangling:
            for e in g.dangling:
                print(f"  ⚠ {e.source_file}:{e.source_line} {e.src} --{e.rel}--> 『{e.dst}』(未声明)")
        return 0
    if args.graph_cmd == "report":
        text = graph.report(w, g)
        out = w.root / "report.md"
        out.write_text(text, encoding="utf-8")
        print(f"✓ 已生成 {w.rel(out)}")
        print(text)
        return 0
    if args.graph_cmd == "blast-radius":
        affected = graph.blast_radius(g, args.decision)
        if affected:
            print(f"改动决策『{args.decision}』影响以下 {len(affected)} 项,需复核:")
            for a in affected:
                print(f"  - {a}")
        else:
            print(f"决策『{args.decision}』无下游依赖(或不存在)。")
        return 0
    return 2


# --- export -----------------------------------------------------------------

def cmd_export(args: argparse.Namespace) -> int:
    w = _ws()
    spec = w.engineering_dir / args.slug / "工程转化.md"
    if not spec.exists():
        print(f"工程转化文档不存在: {w.rel(spec)}", file=sys.stderr)
        return 1
    text = export.export(w, spec)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"✓ 已导出可粘贴 spec 包到 {args.out}")
    else:
        print(text)
    return 0


# --- LLM commands -----------------------------------------------------------

def cmd_draft(args: argparse.Namespace) -> int:
    w = _ws()
    out = commands.draft(w, Path(args.source).resolve(), args.slug, args.author or "owner")
    print(f"✓ 已起草 {w.rel(out)}")
    print("  下一步: 亲历者核验、改标签;研究者回答开放问题后 `kb deposit Q<n>`;`kb lint` 自检。")
    return 0


def cmd_compile(args: argparse.Namespace) -> int:
    w = _ws()
    out = commands.compile_spec(w, args.slug, args.out_slug)
    print(f"✓ 已编译 {w.rel(out)}")
    print("  下一步: 填写 TODO(human) 槽位;`kb critic` 干跑;`kb lint`;`kb export` 递交 coding agent。")
    return 0


def cmd_critic(args: argparse.Namespace) -> int:
    w = _ws()
    res = commands.critic(w, args.slug)
    if not res["available"]:
        print("LLM 不可用。本应发送给「完整性检测」的 prompt(供人工执行):\n")
        print(res["prompt"][:4000])
        return 0
    findings, blocking = res["findings"], res["blocking"]
    print(f"完整性检测发现 {len(findings)} 条,其中 {len(blocking)} 条会卡住实现。")
    for f in findings:
        flag = "🔴BLOCK" if f.get("blocking") else "  "
        print(f"  {flag} [{f['type']}] {f['loc']}: {f['what_id_assume']}")
    print("\n(发现作为「全篇洞察」的可完善建议,不再自动建开放问题——留言&提问只做团队交互。)")
    return 0


def cmd_deposit(args: argparse.Namespace) -> int:
    w = _ws()
    res = commands.deposit(w, Path(args.doc).resolve(), args.qid)
    if not res["available"]:
        print(f"LLM 不可用,无法自动沉淀 {args.qid}。请手动把答案以脚注形式加入 {res['target']}。")
        return 0
    print(f"✓ 已把 {args.qid} 的答案沉淀进 {res['target']}(署名脚注,正文结论未改),并标记 resolved。")
    return 0


# --- git engine: freeze / review / serve ------------------------------------

def cmd_freeze(args: argparse.Namespace) -> int:
    w = _ws()
    res = commands.freeze(w, Path(args.doc).resolve(), args.author or "owner")
    print(f"✓ 已冻结 {res['doc']}" + (f" → tag {res['tag']}" if res["tag"] else " (status=Frozen;未 git init,无 tag)"))
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    w = _ws()
    sem = commands.semantic_diff(w, Path(args.doc).resolve()).get("semantic", "")
    p = review.propose(w, Path(args.doc).resolve(), args.by or "someone", semantic_diff=sem, note=args.note or "")
    print(f"✓ 已创建提案 {p.id}(待 owner 评审)")
    print(f"  语义 diff: {sem}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    w = _ws()
    p = review.get(w, args.pid)
    lazy = review.lazy_eligible(p)
    rev = review.approve(w, args.pid, args.by or "owner", lazy=lazy and args.lazy)
    print(f"✓ 已批准 {args.pid}" + (f"(lazy)" if lazy and args.lazy else "") + (f" → commit {rev[:8]}" if rev else ""))
    return 0


def cmd_review_list(args: argparse.Namespace) -> int:
    w = _ws()
    ps = review.list_proposals(w)
    if not ps:
        print("无提案。")
        return 0
    for p in ps:
        lazy = " ⏰可lazy" if review.lazy_eligible(p) else ""
        print(f"  {p.id} [{p.status}{lazy}] {p.path} · {p.author} · {p.created}")
    return 0


def cmd_deleted(args: argparse.Namespace) -> int:
    w = _ws()
    if not vcs.is_repo(w.root):
        print("工作区不是 git 仓库,无删除历史。", file=sys.stderr)
        return 1
    items = vcs.deleted_paths(w.root)
    if not items:
        print("没有已删除的文档。")
        return 0
    print("已删除(可用 `kb restore <路径>` 恢复):")
    seen = set()
    for path, commit, date in items:
        if path in seen:
            continue
        seen.add(path)
        print(f"  {date}  {path}   (删除提交 {commit[:8]})")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    w = _ws()
    rev = vcs.restore(w.root, args.path, author=args.author or "restore")
    print(f"✓ 已恢复 {args.path}(取自删除提交 {rev[:8]} 的前一版,并已提交)")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    w = _ws()
    if not vcs.is_repo(w.root):
        print("提示: 工作区还不是 git 仓库,版本/diff/冻结将不可用。建议先 `git init`。\n")
    try:
        from . import app
    except ImportError:
        print("未安装 FastAPI/uvicorn。先安装再启动:\n"
              "  pip install -r requirements.txt   或   pip install -e '.[server]'",
              file=sys.stderr)
        return 1
    app.run(w, host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_users(args: argparse.Namespace) -> int:
    w = _ws()
    if args.users_cmd == "add":
        import getpass
        pw = args.password or getpass.getpass(f"为 {args.username} 设置密码: ")
        if len(pw) < 4:
            print("密码至少 4 位", file=sys.stderr)
            return 1
        auth.add_user(w.root, args.username, pw, role=args.role)
        print(f"✓ 已创建/更新用户 {args.username}(角色 {args.role})")
        return 0
    if args.users_cmd == "list":
        users = auth.load_users(w.root)
        if not users:
            print("还没有用户。用 `kb users add <name> --role admin` 创建第一个管理员。")
        for name, info in sorted(users.items()):
            print(f"  {name} — {info.get('role', 'member')}")
        return 0
    return 2


# --- parser -----------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kb", description="企业 AI-Native 知识库平台 (Knowledge-as-Code)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="初始化一个知识库工作区")
    pi.add_argument("path", nargs="?", default=".", help="工作区目录(默认当前目录)")
    pi.set_defaults(func=cmd_init)

    pn = sub.add_parser("new", help="从模板创建文档")
    pn.add_argument("kind", choices=["经验", "工程转化", "canonical", "contract"])
    pn.add_argument("slug")
    pn.add_argument("--owner")
    pn.set_defaults(func=cmd_new)

    pl = sub.add_parser("lint", help="确定性质量门禁(经验可证伪性 / 工程 4 块)")
    pl.add_argument("path", nargs="?", help="单篇文档路径;省略则检查全部")
    pl.set_defaults(func=cmd_lint)

    prx = sub.add_parser("reindex", help="重建 index.md + entities.md 使其对齐文档现状")
    prx.set_defaults(func=cmd_reindex)

    po = sub.add_parser("oq", help="开放问题:sync / gate / new")
    oqsub = po.add_subparsers(dest="oq_cmd", required=True)
    oqsub.add_parser("sync", help="校验锚点↔问题文件双向一致").set_defaults(func=cmd_oq)
    g = oqsub.add_parser("gate", help="冻结门禁(阻塞问题清零 + 无 TODO)")
    g.add_argument("doc")
    g.set_defaults(func=cmd_oq)
    nq = oqsub.add_parser("new", help="新建开放问题并插入锚点")
    nq.add_argument("doc")
    nq.add_argument("question")
    nq.add_argument("--type", choices=["experience", "engineering"], default="experience")
    nq.add_argument("--source-person")
    nq.add_argument("--non-blocking", action="store_true")
    nq.set_defaults(func=cmd_oq)

    pg = sub.add_parser("graph", help="档1 知识图谱投影 + 体检报告")
    gsub = pg.add_subparsers(dest="graph_cmd", required=True)
    gsub.add_parser("build", help="编译图并报告 dangling").set_defaults(func=cmd_graph)
    gsub.add_parser("report", help="生成 report.md 待办").set_defaults(func=cmd_graph)
    br = gsub.add_parser("blast-radius", help="改某决策的影响半径")
    br.add_argument("decision")
    br.set_defaults(func=cmd_graph)

    pe = sub.add_parser("export", help="导出可粘贴 spec 包(给外部 coding agent)")
    pe.add_argument("slug")
    pe.add_argument("--out", help="写入文件;省略则打印")
    pe.set_defaults(func=cmd_export)

    pd = sub.add_parser("draft", help="[LLM] 把粗想法/纪要起草成经验骨架 + 开放问题")
    pd.add_argument("source", help="原始材料文件")
    pd.add_argument("slug")
    pd.add_argument("--author")
    pd.set_defaults(func=cmd_draft)

    pc = sub.add_parser("compile", help="[LLM] 编译经验 -> 工程转化 spec")
    pc.add_argument("slug", help="经验目录 slug")
    pc.add_argument("--out-slug", help="工程转化目录 slug(默认同名)")
    pc.set_defaults(func=cmd_compile)

    pcr = sub.add_parser("critic", help="[LLM] 完整性检测(消费方 agent 视角找缺口)-> 全篇洞察")
    pcr.add_argument("slug", help="工程转化目录 slug")
    pcr.set_defaults(func=cmd_critic)

    pdep = sub.add_parser("deposit", help="[LLM] 把开放问题答案受限沉淀进文档")
    pdep.add_argument("doc", help="文档路径(如 工程转化/订单查询服务/工程转化.md)")
    pdep.add_argument("qid")
    pdep.set_defaults(func=cmd_deposit)

    pf = sub.add_parser("freeze", help="跑门禁+lint,通过则提交并打 git tag(= 冻结)")
    pf.add_argument("doc")
    pf.add_argument("--author")
    pf.set_defaults(func=cmd_freeze)

    pr = sub.add_parser("propose", help="提交一篇文档的改动给 owner 评审(自研评审,非 GitHub PR)")
    pr.add_argument("doc")
    pr.add_argument("--by")
    pr.add_argument("--note")
    pr.set_defaults(func=cmd_propose)

    pa = sub.add_parser("approve", help="owner 批准提案并提交")
    pa.add_argument("pid")
    pa.add_argument("--by")
    pa.add_argument("--lazy", action="store_true", help="满足 SLA 时按 lazy approval 通过")
    pa.set_defaults(func=cmd_approve)

    prl = sub.add_parser("proposals", help="列出评审队列")
    prl.set_defaults(func=cmd_review_list)

    pdl = sub.add_parser("deleted", help="列出已删除的文档(可恢复)")
    pdl.set_defaults(func=cmd_deleted)

    prs = sub.add_parser("restore", help="从 git 历史恢复已删除的文档")
    prs.add_argument("path", help="被删除的路径,如 经验/订单查询服务 或 经验/x/经验.md")
    prs.add_argument("--author")
    prs.set_defaults(func=cmd_restore)

    psv = sub.add_parser("serve", help="启动 Web 系统(FastAPI + 登录鉴权)")
    psv.add_argument("--host", default="127.0.0.1")
    psv.add_argument("--port", type=int, default=8000)
    psv.add_argument("--reload", action="store_true", help="热加载:改 kb/*.py 自动重启(开发用,生产别开)")
    psv.set_defaults(func=cmd_serve)

    pu = sub.add_parser("users", help="用户管理(add / list)")
    usub = pu.add_subparsers(dest="users_cmd", required=True)
    ua = usub.add_parser("add", help="创建/更新用户")
    ua.add_argument("username")
    ua.add_argument("--role", choices=["admin", "member"], default="member")
    ua.add_argument("--password", help="省略则交互输入")
    ua.set_defaults(func=cmd_users)
    usub.add_parser("list", help="列出用户").set_defaults(func=cmd_users)

    return p


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
