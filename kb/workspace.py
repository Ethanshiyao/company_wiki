"""工作区:一个 git 仓库,里面就是「文件夹 + Markdown 文档」,没有类型之分。

  <root>/
    <文件夹>/<子文件夹>/<文档>.md     知识本体(进 git)
    .kb/                              运行数据(账号、会话日志、附件、配置;不进 git)

以 `.kb/` 目录为工作区标记;或用 KB_WORKSPACE 指定。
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


def _hidden(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts)


@dataclass
class Workspace:
    root: Path

    def __post_init__(self):
        self.root = Path(self.root).resolve()

    def rel(self, p: Path) -> str:
        return Path(p).resolve().relative_to(self.root).as_posix()

    def resolve(self, rel: str) -> Path:
        """相对路径 → 绝对路径;挡目录穿越和 .kb/ .git/ 等隐藏目录。"""
        p = (self.root / (rel or "")).resolve()
        if p != self.root and self.root not in p.parents:
            raise PermissionError(f"路径越界: {rel}")
        if _hidden(p.relative_to(self.root)):
            raise PermissionError(f"不允许访问: {rel}")
        return p

    def docs(self) -> list[Path]:
        return sorted(p for p in self.root.rglob("*.md") if not _hidden(p.relative_to(self.root)))

    def folders(self) -> list[str]:
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")
                      if p.is_dir() and not _hidden(p.relative_to(self.root)))


def init(root: Path) -> Workspace:
    """新建/接管一个工作区(幂等):建目录、.kb/、git 仓库。"""
    from . import vcs
    root = Path(root).expanduser().resolve()
    (root / ".kb").mkdir(parents=True, exist_ok=True)
    if not vcs.is_repo(root):
        vcs.init(root)
    return Workspace(root)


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
