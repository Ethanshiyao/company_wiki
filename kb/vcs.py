"""Git as an embedded versioning engine — NOT GitHub (DESIGN.md §2, option A).

We shell out to the local `git` binary for version storage, diff, history, and
freeze (tags). The platform owns the experience (review/freeze/semantic-diff/
badges live in our own code); git is the invisible, durable, diffable store.
No GitHub, no remote, no CI platform required.
"""

from __future__ import annotations

import re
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


# git 的"空树"对象(所有仓库都一样)。用它当 diff 基线 = 把整篇文档当成全新增,
# 给"从未冻结过"的文档算 propose 评审 diff 时用得到。
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def safe_slug(slug: str) -> str:
    """把 slug 变成合法的 git ref 片段:空格/括号/~^:?*[\\ 等非法字符 → `_`;CJK/字母数字/-/_ 保留。
    (\\w 在 Python 正则下含 CJK。)纯 CJK/ascii 的 slug 不变 → 老标签仍可命中。"""
    s = re.sub(r"[^\w-]", "_", slug, flags=re.UNICODE)
    return re.sub(r"_+", "_", s).strip("_") or "doc"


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


def snapshot(root: Path, paths: list[str], message: str, author: str = "kb") -> str:
    """Stage `paths` and commit. Returns the new commit sha (or '' if nothing to commit)."""
    if paths:
        _git(root, "add", "--", *paths)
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


def authors_since(root: Path, path: str, base: str | None) -> list[str]:
    """base..HEAD 之间 touch 了 path 的提交作者(base 为空则取全部历史)。
    用于判断"这些待评审改动里有没有当前用户自己的提交"。"""
    rng = f"{base}..HEAD" if base else "HEAD"
    out = _git(root, "log", rng, "--format=%an", "--", path, check=False)
    return [a for a in out.splitlines() if a.strip()]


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


def ls_tree(root: Path, rev: str, dir_rel: str) -> list[str]:
    """rev 下某目录里的文件相对路径(给读历史版本的 questions 用)。"""
    out = _git(root, "ls-tree", "--name-only", "-r", rev, f"{dir_rel}/", check=False)
    return [line for line in out.splitlines() if line.strip()]




def tag(root: Path, name: str, message: str, author: str = "kb") -> None:
    _git(root, *_ident(author), "tag", "-a", name, "-m", message)


def tags_with_prefix(root: Path, prefix: str) -> list[str]:
    if not has_commits(root):
        return []
    out = _git(root, "tag", "--list", f"{prefix}*", check=False)
    return [t for t in out.splitlines() if t.strip()]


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


def freeze_tag_name(slug: str, version) -> str:
    # 版本号是字符串:主版本 "4" 或分支小版本 "4.1"。slashes 是合法 ref 层级;避开 '@'。
    return f"kb-freeze/{safe_slug(slug)}/v{version}"


def _ver_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return (0,)


def freeze_versions(root: Path, slug: str) -> list[str]:
    """该 slug 所有冻结版本号(按版本序升序),如 ["1","2","4","4.1","4.2","5"]。"""
    prefix = freeze_tag_name(slug, "")   # kb-freeze/<slug>/v
    out = [t[len(prefix):] for t in tags_with_prefix(root, prefix) if t.startswith(prefix) and t[len(prefix):]]
    return sorted(out, key=_ver_tuple)


def latest_freeze(root: Path, slug: str) -> str | None:
    vs = freeze_versions(root, slug)
    return freeze_tag_name(slug, vs[-1]) if vs else None


def next_freeze_version(root: Path, slug: str, fork_base: str | None = None) -> str:
    """下一个冻结版本号。主线(fork_base 空)→ 下一个主版本;分支(fork_base=如 '4')→ 该主版本下的下一个小版本 '4.x'。"""
    vs = freeze_versions(root, slug)
    if not fork_base:
        majors = [_ver_tuple(v)[0] for v in vs if "." not in v]
        return str(max(majors, default=0) + 1)
    major = _ver_tuple(str(fork_base))[0]
    minors = [_ver_tuple(v)[1] for v in vs if "." in v and _ver_tuple(v)[0] == major]
    return f"{major}.{max(minors, default=0) + 1}"


# --- merge baseline (轻量"已并入正文"水位线,独立于冻结) -----------------------
# 一篇文档的改动 commit 后仍算"待评审",owner 批准合并才把基线推进到当前 = 并入正文。
# 用一个会移动的 tag kb-merged/<slug> 记录基线(在 git 仓库里,全员共享)。

def merged_baseline(root: Path, slug: str) -> str | None:
    """该文档上次被批准合并到的提交(kb-merged/<slug>);从未合并过返回 None。"""
    out = _git(root, "rev-parse", "--verify", "-q", f"refs/tags/kb-merged/{safe_slug(slug)}", check=False).strip()
    return out or None


def set_merged(root: Path, slug: str, rev: str = "HEAD") -> str:
    """把合并基线推进到 rev(默认 HEAD)= 把当前改动并入正文。返回基线指向的 sha。"""
    target = _git(root, "rev-parse", rev).strip()
    _git(root, "tag", "-f", f"kb-merged/{safe_slug(slug)}", target)
    return target
