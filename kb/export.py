"""Export a 工程转化.md into a self-contained, pasteable spec package (DESIGN.md §7).

The differentiator is not prettier prose — it is injecting org context the
individual engineer can't recall: the constraints, the *inlined* current text of
every referenced shared contract (external agents can't open your git), and the
reusable-asset inventory. The '背景与理由' section is dropped (marked not-for-agent).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import workspace as ws
from .frontmatter import load

SHARED_REF_RE = re.compile(r"@contract:([A-Za-z0-9_\-]+)|\$ref:\s*shared/([A-Za-z0-9_\-]+)")
_NOT_FOR_AGENT_RE = re.compile(r"^##\s+背景与理由.*?(?=^##\s+|\Z)", re.MULTILINE | re.DOTALL)

PASTE_HEADER = """\
# 任务上下文(由知识库平台生成,勿改)

你将收到一份工程实现 spec。它已注入本组织的技术约束、相关的共享契约全文(及内容哈希)、
以及可复用资产清单。请严格遵守这些约束;凡 spec 中标注"复用现有 X"的,不要重新实现。
**先根据末尾的「验收用例」写测试,再写实现,让测试通过。**
"""


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def export(workspace: ws.Workspace, spec_path: Path) -> str:
    doc = load(spec_path)
    body = _NOT_FOR_AGENT_RE.sub("", doc.body).strip()

    parts: list[str] = [PASTE_HEADER]

    # 1. constraints
    if workspace.constraints.exists():
        parts.append("## 技术约束(constraints.md)\n")
        parts.append(workspace.constraints.read_text(encoding="utf-8").strip())

    # 2. inline referenced shared contracts (full text + content hash)
    ref_ids: list[str] = []
    for m in SHARED_REF_RE.finditer(doc.body):
        cid = (m.group(1) or m.group(2)).split("@")[0]
        if cid not in ref_ids:
            ref_ids.append(cid)
    if ref_ids:
        parts.append("\n## 引用的共享契约(内联当前全文,勿凭记忆重定义)\n")
        for cid in ref_ids:
            cf = workspace.contracts_dir / f"{cid}.md"
            if cf.exists():
                text = cf.read_text(encoding="utf-8")
                parts.append(f"### shared/contracts/{cid}.md  (content-hash: {_short_hash(text)})\n")
                parts.append(text.strip())
            else:
                parts.append(f"### shared/contracts/{cid}.md  ⚠️ 缺失 — 请补充该契约后再导出\n")

    # 3. reusable-asset inventory (all known shared contracts, one line each)
    contracts = workspace.contract_files()
    if contracts:
        parts.append("\n## 可复用资产清单(已存在,优先复用)\n")
        for cf in contracts:
            cdoc = load(cf)
            summary = cdoc.get("summary") or _first_line(cdoc.body)
            parts.append(f"- `{cf.stem}` — {summary}")

    # 4. the spec body (4 machine blocks, prose-rationale stripped)
    parts.append("\n## 实现 spec\n")
    parts.append(body)

    return "\n".join(parts).strip() + "\n"


def _first_line(body: str) -> str:
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:80]
    return "(无摘要)"
