"""Workspace layout, discovery, and the open-question anchor convention.

A *workspace* is the knowledge-base git repo (see DESIGN.md §2). It is located by
walking up from the cwd looking for a marker (`constraints.md` + a `memory/`
dir), or via the KB_WORKSPACE env var. Everything else in the package routes
file access through here so the layout lives in exactly one place.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import frontmatter
from . import vcs

DOC_PREFIXES = ("经验/", "工程转化/", "调研/", "shared/contracts/", "canonical/")


def load_dotenv() -> None:
    """把 ./.env 和 $KB_WORKSPACE/.env 的 KEY=value 载入环境(不覆盖已设的)。零依赖。
    让 ANTHROPIC_API_KEY / KB_SECRET 写一次 .env 即可,不必每个 shell 都 export。
    CLI 启动 **和** reload 工厂(app.get_app)都要调 —— reload 子进程不走 CLI,
    不在工厂里加载就会丢掉 .env 里的 key(表现为界面"未接入 API key")。"""
    candidates = [Path(".env")]
    wsroot = os.environ.get("KB_WORKSPACE")
    if wsroot:
        candidates.append(Path(wsroot) / ".env")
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
            if line.startswith("export "):
                line = line[len("export "):]
            key, sep, val = line.partition("=")
            if not sep:
                continue
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
TRASH_PURGE_DAYS = 30   # 删除满此天数的文档从垃圾桶消失、不再可恢复(自动清除)

# Inline anchor that binds a span of prose to an open question, e.g.
#   <!-- OQ:Q14 owner=? -->
OQ_ANCHOR_RE = re.compile(r"<!--\s*OQ:(Q\d+)(?:\s+[^>]*?)?-->")

EXPERIENCE_DIR = "经验"
ENGINEERING_DIR = "工程转化"
RESEARCH_DIR = "调研"
CONTRACTS_DIR = "shared/contracts"
QUESTIONS_DIR = "questions"
MEMORY_DIR = "memory"

# 目录型文档(<类型>/<slug>/<类型>.md,slug=父目录名,是稳定 id):支持问题集/版本/冻结/归档。
# 单文件型(契约/canonical)不在此列。加新目录型时改这一处即可(判定"是否目录型文档"统一走它)。
UNIT_DOC_FILES = ("经验.md", "工程转化.md", "调研.md")


def is_unit_doc(path) -> bool:
    """path 是否目录型文档单元(经验/工程转化/调研)。"""
    from pathlib import Path
    return Path(path).name in UNIT_DOC_FILES


@dataclass
class Workspace:
    root: Path

    # --- canonical paths ---
    @property
    def constraints(self) -> Path:
        return self.root / "constraints.md"

    @property
    def index(self) -> Path:
        return self.root / "index.md"

    @property
    def experience_dir(self) -> Path:
        return self.root / EXPERIENCE_DIR

    @property
    def engineering_dir(self) -> Path:
        return self.root / ENGINEERING_DIR

    @property
    def research_dir(self) -> Path:
        return self.root / RESEARCH_DIR

    @property
    def contracts_dir(self) -> Path:
        return self.root / CONTRACTS_DIR

    @property
    def questions_dir(self) -> Path:
        return self.root / QUESTIONS_DIR

    @property
    def memory_dir(self) -> Path:
        return self.root / MEMORY_DIR

    @property
    def entities_file(self) -> Path:
        return self.memory_dir / "entities.md"

    @property
    def folders_file(self) -> Path:
        return self.memory_dir / "folders.json"

    def load_folders(self) -> dict:
        """按类型归档的文件夹登记表 {类型: [文件夹名...]}。文件夹是"类型下的归档分组"——
        纯元数据(文档挂 frontmatter `folder`),不改磁盘 <类型>/<slug>/ 布局,故不影响冻结/编译/@contract。"""
        import json
        if self.folders_file.exists():
            try:
                d = json.loads(self.folders_file.read_text(encoding="utf-8"))
                return d if isinstance(d, dict) else {}
            except (ValueError, OSError):
                return {}
        return {}

    @property
    def conflicts_file(self) -> Path:
        return self.memory_dir / "conflicts.md"

    # --- raw 依据 + 说明(溯源:知识文档由这些原始文件 + 人填说明提炼而来)---
    def doc_dir(self, doc_path: Path) -> Path:
        """文档目录:目录型文档(经验/调研/工程转化)取其父目录;单文件文档取其所在目录。"""
        from pathlib import Path as _P
        p = _P(doc_path)
        return p.parent if p.name in UNIT_DOC_FILES else p.parent

    def note_path(self, doc_path: Path) -> Path:
        return self.doc_dir(doc_path) / "说明.md"          # 人填的说明文档(raw 的上下文/口径)

    def sources_path(self, doc_path: Path) -> Path:
        return self.doc_dir(doc_path) / "sources.json"     # raw 依据清单(git 追踪的溯源底账)

    def blob_ns(self, doc_path: Path) -> str:
        return self.rel(self.doc_dir(doc_path))            # blob 命名空间 = 文档目录相对路径

    @property
    def blobs(self):
        from . import blobstore
        return blobstore.get_blobstore(self.root)   # 本地 / S3(设 KB_S3_BUCKET 后),接口一致

    # --- discovery ---
    def experience_docs(self) -> list[Path]:
        return sorted(self.experience_dir.glob("*/经验.md"))

    def engineering_docs(self) -> list[Path]:
        return sorted(self.engineering_dir.glob("*/工程转化.md"))

    def research_docs(self) -> list[Path]:
        return sorted(self.research_dir.glob("*/调研.md"))

    def contract_files(self) -> list[Path]:
        if not self.contracts_dir.exists():
            return []
        return sorted(self.contracts_dir.glob("*.md"))

    def question_files(self) -> list[Path]:
        if not self.questions_dir.exists():
            return []
        return sorted(self.questions_dir.glob("Q*.md"))

    def all_docs(self) -> list[Path]:
        return self.experience_docs() + self.engineering_docs()

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def deleted_doc_units(self) -> list[dict]:
        """Deleted documents (from git history), grouped into restorable units:
        经验/工程转化 -> the <slug> directory; contracts/canonical -> the file."""
        if not vcs.is_repo(self.root):
            return []
        out: list[dict] = []
        seen: set[str] = set()
        today = _dt.date.today()
        for path, commit, date in vcs.deleted_paths(self.root):
            if not any(path.startswith(p) for p in DOC_PREFIXES):
                continue  # 只显示文档,忽略 memory/questions 等
            try:
                age = (today - _dt.date.fromisoformat(date)).days
            except ValueError:
                age = 0
            if age > TRASH_PURGE_DAYS:
                continue  # 满 30 天:自动清出垃圾桶,不再可恢复
            parts = path.split("/")
            unit = "/".join(parts[:2]) if parts[0] in (EXPERIENCE_DIR, ENGINEERING_DIR, RESEARCH_DIR) else path
            if unit in seen or (self.root / unit).exists():  # 已恢复的不再列
                continue
            seen.add(unit)
            out.append({"path": unit, "date": date, "commit": commit[:8], "age_days": age})
        return out

    # --- open-question helpers (每篇文档各自独立的问题集:存在 <文档目录>/questions/,编号各自从 Q1 起) ---
    def questions_dir_for(self, doc_path: Path) -> Path:
        return doc_path.parent / "questions"

    def question_files_for(self, doc_path: Path) -> list[Path]:
        d = self.questions_dir_for(doc_path)
        return sorted(d.glob("Q*.md")) if d.exists() else []

    def question_path_for(self, doc_path: Path, qid: str) -> Path:
        return self.questions_dir_for(doc_path) / f"{qid}.md"

    def next_question_id_for(self, doc_path: Path) -> str:
        used = {qf.stem for qf in self.question_files_for(doc_path)}
        n = 1
        while f"Q{n}" in used:
            n += 1
        return f"Q{n}"

    def all_question_files(self) -> list[tuple[Path, Path]]:
        """(doc_path, question_file) 遍历每篇文档的问题集——给 sync / 全局扫描用。"""
        out: list[tuple[Path, Path]] = []
        for doc in self.all_docs() + self.contract_files():
            for qf in self.question_files_for(doc):
                out.append((doc, qf))
        return out


def find_anchors(text: str) -> list[str]:
    """Return the list of OQ ids referenced by inline anchors in `text`."""
    return OQ_ANCHOR_RE.findall(text)


def discover(start: Path | None = None) -> Workspace:
    """Locate the workspace root. Raises if none is found."""
    env = os.environ.get("KB_WORKSPACE")
    if env:
        root = Path(env).expanduser().resolve()
        if _looks_like_workspace(root):
            return Workspace(root)
        raise FileNotFoundError(
            f"KB_WORKSPACE={env} is not a knowledge-base workspace "
            f"(expected constraints.md and a {MEMORY_DIR}/ dir)"
        )

    cur = (start or Path.cwd()).resolve()
    for candidate in [cur, *cur.parents]:
        if _looks_like_workspace(candidate):
            return Workspace(candidate)
    raise FileNotFoundError(
        "no knowledge-base workspace found (looked for constraints.md + "
        f"{MEMORY_DIR}/ from cwd upward). Set KB_WORKSPACE or run from inside one."
    )


def _looks_like_workspace(root: Path) -> bool:
    return (root / "constraints.md").exists() and (root / MEMORY_DIR).is_dir()


__all__ = [
    "Workspace",
    "discover",
    "find_anchors",
    "OQ_ANCHOR_RE",
    "frontmatter",
]
