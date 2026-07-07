"""Open questions — the heartbeat of sedimentation (DESIGN.md §5, §6).

An open question is an inline anchor `<!-- OQ:Qn -->` in a document bound to a
`questions/Qn.md` mini-issue by id. This module keeps the two sides consistent
(`sync`), enforces the freeze gate (`gate`), and creates new questions (`new`).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import workspace as ws
from .frontmatter import Document, load, parse

QUESTION_TEMPLATE = """\
---
id: {qid}
status: open            # open | claimed | answered | resolved | wont_confirm
question_type: {qtype}  # engineering | experience
raised_by: {raised_by}  # agent | human
raised_by_user: {raised_by_user}   # 发起人用户名(他和 owner/管理员可删除此提问)
blocks_freeze: {blocks}
source_person: {source_person}   # 经验侧:亲历者(答案只在他脑子里);工程侧留空走研究
assignee:
due:
anchors:
  - {anchor}
quoted_span: |
  {quoted_span}
---

# {question}

## 答案 / 研究结论
（研究者把答案写在这里,并把 status 改成 answered。然后运行 `kb deposit {qid}`。）
"""


@dataclass
class SyncResult:
    orphan_anchors: list[tuple[str, str]]   # (doc, qid) anchor with no question file
    orphan_questions: list[str]             # open question file with no anchor anywhere
    ok: bool

    def report(self) -> str:
        lines = []
        for doc, qid in self.orphan_anchors:
            lines.append(f"  ✗ {doc}: 锚点 {qid} 没有对应的 questions/{qid}.md")
        for qid in self.orphan_questions:
            lines.append(f"  ✗ {qid}: 未解决,但没有任何文档锚点引用它(已漂移)")
        return "\n".join(lines) if lines else "  ✓ 开放问题与锚点双向一致"


def sync(workspace: ws.Workspace) -> SyncResult:
    """双向一致性,按"每篇文档各自的问题集"校验(锚点 Qn ↔ <文档目录>/questions/Qn.md)。"""
    orphan_anchors: list[tuple[str, str]] = []
    orphan_questions: list[str] = []
    for path in workspace.all_docs() + workspace.contract_files():
        rel = workspace.rel(path)
        anchors = set(ws.find_anchors(path.read_text(encoding="utf-8")))
        qids = {qf.stem for qf in workspace.question_files_for(path)}
        for qid in anchors - qids:
            orphan_anchors.append((rel, qid))            # 锚点没有对应问题文件
        for qf in workspace.question_files_for(path):
            status = str(load(qf).get("status", "open"))
            if status not in ("resolved", "wont_confirm", "answered") and qf.stem not in anchors:
                orphan_questions.append(f"{rel}:{qf.stem}")   # 未解决但无锚点引用(已漂移)
    ok = not orphan_anchors and not orphan_questions
    return SyncResult(orphan_anchors, orphan_questions, ok)


@dataclass
class GateResult:
    doc: str
    blocking_open: list[str]
    todo_human: int
    leftover_anchors: list[str]
    passed: bool

    def report(self) -> str:
        if self.passed:
            return f"  ✓ {self.doc}: 通过冻结门禁(可以打 tag)"
        lines = [f"  ✗ {self.doc}: 冻结门禁未通过"]
        if self.blocking_open:
            lines.append(f"      阻塞性开放问题未关闭: {', '.join(self.blocking_open)}")
        if self.todo_human:
            lines.append(f"      仍有 {self.todo_human} 个 TODO(human) 未清空")
        if self.leftover_anchors:
            lines.append(f"      正文残留锚点: {', '.join(sorted(set(self.leftover_anchors)))}")
        return "\n".join(lines)


def gate(workspace: ws.Workspace, doc_path: Path) -> GateResult:
    """A document may freeze when every blocking question that references it is
    resolved/wont_confirm/answered, no TODO(human) remain, and no anchors are left.
    问题集是这篇文档自己的(<文档目录>/questions/)。"""
    rel = workspace.rel(doc_path)
    text = doc_path.read_text(encoding="utf-8")
    anchors = ws.find_anchors(text)

    blocking_open: list[str] = []
    for qf in workspace.question_files_for(doc_path):   # 只看本文档的问题集
        q = load(qf)
        blocks = bool(q.get("blocks_freeze", True))
        status = str(q.get("status", "open"))
        # 回答即完成:answered 与 resolved/wont_confirm 一样不再阻塞(沉淀是可选的,见 DESIGN 留言模型)
        if blocks and status not in ("resolved", "wont_confirm", "answered"):
            blocking_open.append(qf.stem)

    todo_human = text.count("TODO(human)")
    leftover = [a for a in anchors if a in blocking_open]   # 锚点仍指向未解决的阻塞问题

    passed = not blocking_open and todo_human == 0 and not leftover
    return GateResult(rel, sorted(set(blocking_open)), todo_human, leftover, passed)


def new(
    workspace: ws.Workspace,
    doc_path: Path,
    question: str,
    *,
    qtype: str = "experience",
    raised_by: str = "human",
    raised_by_user: str = "",
    blocks: bool = True,
    source_person: str = "",
    quoted_span: str = "",
) -> str:
    """Create a question file in THIS doc's own question set and append an anchor to its body。"""
    qid = workspace.next_question_id_for(doc_path)          # 编号在本文档内从 Q1 起
    workspace.questions_dir_for(doc_path).mkdir(parents=True, exist_ok=True)
    content = QUESTION_TEMPLATE.format(
        qid=qid,
        qtype=qtype,
        raised_by=raised_by,
        raised_by_user=raised_by_user or "",
        blocks=str(blocks).lower(),
        source_person=source_person or "",
        anchor=workspace.rel(doc_path),
        quoted_span=(quoted_span or "（选中的原文片段，防止正文编辑后失锚）").replace("\n", " "),
        question=question,
    )
    workspace.question_path_for(doc_path, qid).write_text(content, encoding="utf-8")

    # append the anchor to the doc body (verbatim round-trip via frontmatter)
    doc = load(doc_path)
    owner = doc.get("owner", "?")
    anchor = f"\n<!-- OQ:{qid} owner={owner} -->\n"
    doc = Document(path=doc.path, frontmatter=doc.frontmatter, body=doc.body.rstrip() + "\n" + anchor)
    doc.save()
    return qid
