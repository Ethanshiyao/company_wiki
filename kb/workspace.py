"""工作区:一个知识库实例 = 一个存储库(见 kb/store.py)+ 一个本地目录。

  <root>/.kb/        本地运行数据:附件字节(raw/)、配置补丁;用 SQLite 时库文件 kb.db 也在这里

以 `.kb/` 目录为工作区标记;或用 KB_WORKSPACE 指定。文档、版本、账号、会话都在存储库里。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv() -> None:
    """把 ./.env 和 $KB_WORKSPACE/.env 的 KEY=value 载入环境(不覆盖已设的)。零依赖。"""
    candidates = [Path(".env")]
    if os.environ.get("KB_WORKSPACE"):
        candidates.append(Path(os.environ["KB_WORKSPACE"]) / ".env")
    seen: set = set()
    for p in candidates:
        rp = p.resolve()
        if rp in seen or not p.exists():
            continue
        seen.add(rp)
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, val = line.removeprefix("export ").partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if sep and key and key not in os.environ:
                os.environ[key] = val


@dataclass
class Workspace:
    root: Path

    def __post_init__(self):
        self.root = Path(self.root).resolve()

    @property
    def db(self):
        from . import store
        return store.for_root(self.root)


def init(root: Path) -> Workspace:
    """新建/接管一个知识库实例(幂等):建本地目录、建库建表。"""
    root = Path(root).expanduser().resolve()
    (root / ".kb").mkdir(parents=True, exist_ok=True)
    w = Workspace(root)
    w.db.create_schema()
    return w


def discover(start: Path | None = None) -> Workspace:
    env = os.environ.get("KB_WORKSPACE")
    if env:
        root = Path(env).expanduser().resolve()
        if (root / ".kb").is_dir():
            return Workspace(root)
        raise FileNotFoundError(f"KB_WORKSPACE={env} 不是知识库工作区(缺 .kb/ 目录;先 `kb init`)")
    cur = (start or Path.cwd()).resolve()
    for c in [cur, *cur.parents]:
        if (c / ".kb").is_dir():
            return Workspace(c)
    raise FileNotFoundError("没找到知识库工作区(从当前目录往上找 .kb/)。设 KB_WORKSPACE 或先 `kb init`。")
