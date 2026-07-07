"""Self-built review layer — propose / approve / reject + lazy approval.

This is the part we deliberately DON'T delegate to GitHub PRs: GitHub's PR model
is too heavy/generic for "几十人沉淀知识 + lazy approval + 单一具名 owner". A
proposal is a pending change to a doc awaiting its owner's nod; approve commits
it via the git engine (kb.vcs). No GitHub, no CI platform. (DESIGN.md §11)

Proposals are small JSON records under <root>/.kb/proposals/ — operational state,
not knowledge (the committed git history is the real version record).
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import vcs
from . import workspace as ws
from .frontmatter import load

SLA_DAYS = 3  # lazy approval: owner silence beyond this = eligible to auto-approve


@dataclass
class Proposal:
    id: str
    path: str          # doc path relative to workspace root
    author: str        # who proposed the change
    created: str       # ISO date
    status: str        # pending | approved | rejected
    base_rev: str      # HEAD when proposed (for reference)
    semantic_diff: str = ""
    note: str = ""
    resolved_by: str = ""
    resolved_at: str = ""
    requesters: list[str] = field(default_factory=list)  # 一篇文档一条评审请求,累加所有发起人


def _dir(workspace: ws.Workspace) -> Path:
    d = workspace.root / ".kb" / "proposals"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _today() -> str:
    return _dt.date.today().isoformat()


def _next_id(workspace: ws.Workspace) -> str:
    existing = [int(p.stem[1:]) for p in _dir(workspace).glob("P*.json") if p.stem[1:].isdigit()]
    return f"P{max(existing, default=0) + 1}"


def list_proposals(workspace: ws.Workspace) -> list[Proposal]:
    out = []
    for f in sorted(_dir(workspace).glob("P*.json")):
        out.append(Proposal(**json.loads(f.read_text(encoding="utf-8"))))
    return out


def get(workspace: ws.Workspace, pid: str) -> Proposal:
    f = _dir(workspace) / f"{pid}.json"
    if not f.exists():
        raise FileNotFoundError(f"提案不存在: {pid}")
    return Proposal(**json.loads(f.read_text(encoding="utf-8")))


def _save(workspace: ws.Workspace, p: Proposal) -> None:
    (_dir(workspace) / f"{p.id}.json").write_text(
        json.dumps(asdict(p), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def propose(workspace: ws.Workspace, path: Path, author: str, semantic_diff: str = "", note: str = "") -> Proposal:
    rel = workspace.rel(path)
    # 一篇文档同时只保留一条待评审请求:合并是文档级的(基线→HEAD,一次合并全部改动),
    # 多条并存会误导(每条都像可独立合并)且批准一条后其余成孤儿。已有就更新它(累加发起人、刷新 diff)。
    for p in list_proposals(workspace):
        if p.path == rel and p.status == "pending":
            if author not in p.requesters:
                p.requesters.append(author)
            if semantic_diff:
                p.semantic_diff = semantic_diff
            if note:
                p.note = note
            _save(workspace, p)
            return p
    base = vcs.current_rev(workspace.root) if vcs.is_repo(workspace.root) and vcs.has_commits(workspace.root) else ""
    p = Proposal(
        id=_next_id(workspace), path=rel, author=author, created=_today(), status="pending",
        base_rev=base, semantic_diff=semantic_diff, note=note, requesters=[author],
    )
    _save(workspace, p)
    return p


def resolve_pending(workspace: ws.Workspace, rel_path: str, by: str) -> int:
    """把某文档所有待评审请求标记为已合并(approve/merge/freeze 时调用,避免孤儿)。返回处理条数。"""
    n = 0
    for p in list_proposals(workspace):
        if p.path == rel_path and p.status == "pending":
            p.status = "approved"
            p.resolved_by = by
            p.resolved_at = _today()
            _save(workspace, p)
            n += 1
    return n


def _owner_of(workspace: ws.Workspace, rel_path: str) -> str:
    try:
        return str(load(workspace.root / rel_path).get("owner", "")) or ""
    except (FileNotFoundError, ValueError):
        return ""


def approve(workspace: ws.Workspace, pid: str, approver: str, *, lazy: bool = False, is_admin: bool = False) -> str:
    p = get(workspace, pid)
    if p.status != "pending":
        raise ValueError(f"{pid} 已是 {p.status},不能重复处理")
    owner = _owner_of(workspace, p.path)
    # 权限:owner 本人 / 管理员随时可批;lazy(SLA 到期、owner 沉默 → §11)仅允许「提案发起人」
    # 自行推进,不让无关成员越权批别人的改动——owner 被晾着 N 天,当事人可自解;路人不行。
    involved = approver == p.author or approver in p.requesters
    allowed = is_admin or (owner and approver == owner) or (lazy and involved)
    if owner and not allowed:
        hint = "(lazy 通过仅限提案发起人)" if lazy else "(SLA 到期后可由提案发起人自行 lazy 通过)"
        raise PermissionError(
            f"只有 owner『{owner}』或管理员能批准 {p.path};当前操作人『{approver}』。{hint}"
        )
    # 批准 = 合并:把该文档的合并基线推进到当前提交,待评审改动正式并入正文。
    # (内容本身早已 commit 落库;approve 不再产生新提交,只移动"已合并"水位线。)
    rev = ""
    if vcs.is_repo(workspace.root):
        rev = vcs.set_merged(workspace.root, Path(p.path).parent.name, "HEAD")
    # 合并是文档级的 → 该文档的待评审请求一并解决(含历史遗留的多条),避免孤儿
    resolve_pending(workspace, p.path, f"{approver}{' (lazy)' if lazy else ''}")
    return rev


def reject(workspace: ws.Workspace, pid: str, approver: str, reason: str = "") -> None:
    p = get(workspace, pid)
    if p.status != "pending":
        raise ValueError(f"{pid} 已是 {p.status}")
    p.status = "rejected"
    p.note = (p.note + f"\n[rejected: {reason}]").strip()
    p.resolved_by = approver
    p.resolved_at = _today()
    _save(workspace, p)


def lazy_eligible(p: Proposal, sla_days: int = SLA_DAYS) -> bool:
    """True if a pending proposal has sat past the SLA — owner silence = pass."""
    if p.status != "pending":
        return False
    try:
        created = _dt.date.fromisoformat(p.created)
    except ValueError:
        return False
    return (_dt.date.today() - created).days >= sla_days
