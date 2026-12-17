"""命令行:kb init / migrate / serve / ask / refresh / users / dump-config。CLI 与 web 走同一个内核和 LLM 管线。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import auth, config, permissions
from . import kernel as K
from . import workspace as ws


def cmd_init(args) -> int:
    w = ws.init(Path(args.path or os.environ.get("KB_WORKSPACE") or "."))
    cfg = config.load("cli", w.root)
    auth.ensure_default_admin(w.root, password=cfg.admin_password)
    print(f"知识库实例就绪\n  存储: {w.db.label()}\n  本地目录(附件): {w.root}")
    return 0


def cmd_migrate(args) -> int:
    from . import migrate
    n = migrate.run(ws.discover(), Path(args.old))
    print("导入完成:" + ",".join(f"{k} {v}" for k, v in n.items()))
    return 0


def cmd_serve(args) -> int:
    from . import app
    app.run(ws.discover(), host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_ask(args) -> int:
    from . import assistant
    r = assistant.ask(ws.discover(), args.question, K.CALL_CTX.get().user)
    print(r["answer"] or "(没接模型,下面是检索结果)")
    for i, s in enumerate(r["sources"], 1):
        print(f"  [来源 {i}] {s['title']} · {s.get('heading', '')} ({s['path']})")
    return 0


def cmd_refresh(args) -> int:
    from . import refresh
    if not refresh.configured():
        print("没有配置数据源:设 DB_HOST(或 KB_MYSQL_DSN)和 / 或 KB_OPENAPI_URLS")
        return 1
    r = refresh.run(ws.discover())
    print(f"更新 {len(r['changed'])} 篇,删除 {len(r['removed'])} 篇,解读 {r['interpreted']} 篇")
    for e in r["errors"]:
        print("  错误:", e)
    return 1 if r["errors"] else 0


def cmd_sources(args) -> int:
    """逐个检查 KB_OPENAPI_URLS 里的接口文档能不能读到(含登录),不做整轮刷新。"""
    from . import apitool
    if not apitool.configured():
        print("没有配置 KB_OPENAPI_URLS"); return 1
    bad = 0
    for name, url in apitool.sources():
        try:
            n = len((apitool.spec(url, name).get("paths") or {}))
            print(f"✓ {name}: {n} 个路径" + ("  (已登录)" if apitool.login_conf(name) else ""))
        except Exception as e:  # noqa: BLE001
            bad += 1
            print(f"✗ {name}: {type(e).__name__}: {e}")
    return 1 if bad else 0


def cmd_users(args) -> int:
    root = ws.discover().root
    if args.action == "add":
        import getpass
        pw = args.password or getpass.getpass(f"{args.name} 的密码: ")
        auth.add_user(root, args.name, pw, role=args.role)
        print(f"已添加 {args.name}({args.role})")
    elif args.action == "role":
        auth.set_role(root, args.name, args.role)
        print(f"{args.name} → {args.role}")
    elif args.action == "delete":
        auth.delete_user(root, args.name)
        print(f"已删除 {args.name}")
    else:
        for n, i in sorted(auth.load_users(root).items()):
            print(f"{n}\t{auth.norm_role(i.get('role'))}")
    return 0


def cmd_dump_config(args) -> int:
    root = ws.discover().root
    print(json.dumps(config.load("cli", root).dump(), ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kb", description="企业知识库平台")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="初始化工作区(缺省 KB_WORKSPACE → 当前目录)")
    s.add_argument("path", nargs="?")
    s.set_defaults(func=cmd_init)
    s = sub.add_parser("migrate", help="把旧的 git + 文件工作区导入存储库(文档、账号、对话、附件)")
    s.add_argument("old", help="旧工作区目录")
    s.set_defaults(func=cmd_migrate)
    s = sub.add_parser("serve", help="启动 web 服务")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(func=cmd_serve)
    s = sub.add_parser("ask", help="问知识库")
    s.add_argument("question")
    s.set_defaults(func=cmd_ask)
    s = sub.add_parser("users", help="账号管理")
    s.add_argument("action", choices=["list", "add", "role", "delete"])
    s.add_argument("name", nargs="?")
    s.add_argument("--role", choices=permissions.ROLES, default="viewer")
    s.add_argument("--password")
    s.set_defaults(func=cmd_users)
    s = sub.add_parser("refresh", help="按数据库表结构 / OpenAPI 规格刷新「系统/」下的文档(服务里会定时自动跑)")
    s.set_defaults(func=cmd_refresh)
    s = sub.add_parser("sources", help="逐个检查接口文档地址能不能读到(含登录),不做整轮刷新")
    s.set_defaults(func=cmd_sources)
    s = sub.add_parser("dump-config", help="打印生效配置及每项来源(密钥打码)")
    s.set_defaults(func=cmd_dump_config)
    return p


def main(argv: list[str] | None = None) -> int:
    ws.load_dotenv()
    args = build_parser().parse_args(argv)
    try:
        root = ws.discover().root
    except FileNotFoundError:
        root = None                      # init 之前还没有工作区
    K.boot(config.load("cli", root))
    who = os.environ.get("KB_USER") or "local"
    # ponytail: CLI 使用者能直接改工作区文件,等同本机操作员 → 没登记的名字按 admin;登记过的按其角色
    try:
        role = auth.get_role(root, who) if (root and auth.user_exists(root, who)) else "admin"
    except Exception:  # noqa: BLE001 —— 还没建表(init 之前)
        role = "admin"
    K.CALL_CTX.set(K.CallCtx(user=who, role=role, origin="cli"))
    try:
        return args.func(args)
    except (K.Denied, FileNotFoundError, ValueError, PermissionError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
