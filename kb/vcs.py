"""git 作为内嵌的版本引擎(纯本地,不需要 GitHub):每次改动一个署名提交,历史、diff、还原、回收站都靠它。"""

from __future__ import annotations

import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

# 进程级写锁:git index 不能并发写。所有"写盘 + 提交"段都在它内串行(app.py 端点、commands 的写段共用同一把)。
# 用 RLock(可重入)——同一线程即便嵌套获取也不会自锁死;慢的 LLM 调用一律放在锁外,别拖累别人保存。
GIT_LOCK = threading.RLock()


class GitError(RuntimeError):
    pass


# git 的"空树"对象:根提交没有父提交时,用它当 diff 基线(= 全文新增)。
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def available() -> bool:
    return shutil.which("git") is not None


def _git(root: Path, *args: str, check: bool = True) -> str:
    if not available():
        raise GitError("本机未安装 git。git 是版本引擎的依赖(纯本地,不需要 GitHub)。")
    proc = subprocess.run(
        # core.quotepath=false: 输出中文等非 ASCII 路径不转义,直接给 UTF-8
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {' '.join(args)} 失败")
    return proc.stdout


def is_repo(root: Path) -> bool:
    if not available():
        return False
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def has_commits(root: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def init(root: Path) -> None:
    _git(root, "init", "-q")
    # ensure a default branch name
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main", check=False)


def _ident(author: str) -> list[str]:
    name = author or "kb"
    return ["-c", f"user.name={name}", "-c", f"user.email={name}@kb.local"]


_EXCLUDED: set[str] = set()


def _exclude_operational(root: Path) -> None:
    """.kb/(账号密码哈希、签名密钥、会话日志、配置里的 API key)绝不进 git —— git 按设计不物删,误提交=永久入库。
    写进 .git/info/exclude(不依赖工作区有没有 .gitignore),每个仓库每进程只检查一次。"""
    key = str(root)
    if key in _EXCLUDED:
        return
    f = root / ".git" / "info" / "exclude"
    if (root / ".git").is_dir():
        cur = f.read_text(encoding="utf-8") if f.exists() else ""
        if ".kb/" not in cur.split():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(cur.rstrip("\n") + "\n.kb/\n", encoding="utf-8")
    _EXCLUDED.add(key)


def snapshot(root: Path, paths: list[str], message: str, author: str = "kb") -> str:
    """Stage `paths` and commit. Returns the new commit sha (or '' if nothing to commit)."""
    _exclude_operational(root)
    if paths:
        live = [p for p in paths if (root / p).exists()]   # 已被 git mv / git rm 的旧路径本身就已暂存
        if live:
            _git(root, "add", "-A", "--", *live)
    else:
        _git(root, "add", "-A")
    # nothing staged?
    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--cached", "--quiet"], capture_output=True
    )
    if diff.returncode == 0:
        return ""
    _git(root, *_ident(author), "commit", "-q", "-m", message)
    return current_rev(root)


def current_rev(root: Path) -> str:
    return _git(root, "rev-parse", "HEAD").strip()


def changed_paths(root: Path) -> list[str]:
    """Working-tree changes vs HEAD (porcelain)."""
    out = _git(root, "status", "--porcelain")
    paths = []
    for line in out.splitlines():
        if line[3:].strip():
            paths.append(line[3:].strip())
    return paths


def diff(root: Path, path: str, rev_a: str | None = None, rev_b: str | None = None) -> str:
    if rev_a and rev_b:
        return _git(root, "diff", rev_a, rev_b, "--", path, check=False)
    if rev_a:
        return _git(root, "diff", rev_a, "--", path, check=False)
    return _git(root, "diff", "HEAD", "--", path, check=False)


def diff_commit(root: Path, path: str, rev: str) -> str:
    """某次提交对 path 的改动(相对其父提交;根提交无父则相对空树=全文新增)。
    给"版本&diff"页看「这一版改了什么」用——原始文本 diff,不烧 token。"""
    parent = _git(root, "rev-parse", "--verify", "-q", f"{rev}^", check=False).strip()
    return _git(root, "diff", parent or EMPTY_TREE, rev, "--", path, check=False)


@dataclass
class Commit:
    rev: str
    short: str
    author: str
    date: str
    subject: str


def history(root: Path, path: str, limit: int = 50) -> list[Commit]:
    if not has_commits(root):
        return []
    fmt = "%H%x1f%h%x1f%an%x1f%ad%x1f%s"
    out = _git(
        root, "log", f"-n{limit}", f"--format={fmt}", "--date=short", "--", path, check=False
    )
    commits = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 5:
            commits.append(Commit(*parts))
    return commits


def show(root: Path, rev: str, path: str) -> str:
    """Read the content of `path` at a specific revision/tag (the frozen version)."""
    return _git(root, "show", f"{rev}:{path}")


def deleted_paths(root: Path, limit: int = 50) -> list[tuple[str, str, str]]:
    """Recently deleted paths: (path, delete_commit, date). For a recovery list."""
    if not has_commits(root):
        return []
    out = _git(root, "log", f"-n{limit}", "--diff-filter=D", "--name-only",
               "--format=%x01%H%x01%ad", "--date=short", check=False)
    result: list[tuple[str, str, str]] = []
    commit = date = ""
    for line in out.splitlines():
        if line.startswith("\x01"):
            _, commit, date = line.split("\x01")
        elif line.strip():
            result.append((line.strip(), commit, date))
    return result


def touched(root: Path) -> dict[str, tuple[str, str]]:
    """一次 git log 拿到每个路径最近一次被改的 (日期时间, 作者)。列表页用,避免每篇文档各跑一次 git。"""
    if not has_commits(root):
        return {}
    out = _git(root, "log", "--name-only", "--format=%x01%ad%x01%an", "--date=format:%Y-%m-%d %H:%M", check=False)
    seen: dict[str, tuple[str, str]] = {}
    when = who = ""
    for line in out.splitlines():
        if line.startswith("\x01"):
            _, when, who = line.split("\x01")
        elif line.strip() and line not in seen:
            seen[line] = (when, who)
    return seen


def move(root: Path, src: str, dst: str) -> None:
    _git(root, "mv", "--", src, dst)


def remove(root: Path, path: str) -> None:
    _git(root, "rm", "-r", "-q", "--", path)


def restore(root: Path, path: str, author: str = "kb") -> str:
    """Restore a deleted file/dir from the commit just before it was deleted.
    Returns the delete commit it was recovered from."""
    if not is_repo(root):
        raise GitError("工作区不是 git 仓库,无法恢复")
    out = _git(root, "log", "--diff-filter=D", "--format=%H", "-n1", "--", path, check=False).strip()
    if not out:
        raise GitError(f"git 历史里找不到 `{path}` 的删除记录(路径写对了吗?可用 `kb deleted` 列出已删除项)")
    delete_commit = out.splitlines()[0]
    _git(root, "checkout", f"{delete_commit}^", "--", path)  # 从删除提交的父提交恢复
    snapshot(root, [path], f"restore {path}", author=author)
    return delete_commit


def restore_to(root: Path, path: str, rev: str, author: str = "kb") -> str:
    """把 path 的内容还原到历史版本 rev。前向还原:作为一次新提交落库,不改写历史
    (旧版本仍在,可再还原回去)。返回新提交 sha,若内容与当前一致则返回 ''。"""
    if not is_repo(root):
        raise GitError("工作区不是 git 仓库,无法还原")
    short = _git(root, "rev-parse", "--short", rev, check=False).strip() or rev[:7]
    _git(root, "checkout", rev, "--", path)  # 取该版本的文件内容到工作区
    return snapshot(root, [path], f"restore {path} to {short} (by {author})", author=author)
