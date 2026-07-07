"""Deterministic linters — the free, zero-hallucination first gate (DESIGN.md §6.4).

We never ask an LLM to check what a regex can. These checks block a document from
reaching Frozen:
  * experience: falsifiability — is it specific enough to be challenged?
  * engineering: structure — are the 4 contract blocks present, TODO(human)
    cleared, acceptance present, shared refs resolvable?
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import workspace as ws
from .frontmatter import Document, load

# --- shared helpers ---------------------------------------------------------

_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
# Abstract filler that makes "正确的废话". A [规律] containing only these is empty.
ABSTRACT_BLACKLIST = ["沟通", "对齐", "重视", "加强", "提升意识", "做好", "协同", "赋能"]
CONCRETE_RE = re.compile(r"\d|[A-Za-z]{2,}|`[^`]+`")  # a number, a word, or code span
TAG_RE = re.compile(r"\[(事实|判断|一次性|规律)\]")
TODO_HUMAN_RE = re.compile(r"TODO\(human\)")


@dataclass
class Finding:
    level: str  # "error" | "warn"
    message: str
    doc: str = ""

    def __str__(self) -> str:
        icon = "✗" if self.level == "error" else "⚠"
        loc = f"{self.doc}: " if self.doc else ""
        return f"  {icon} {loc}{self.message}"


def _sections(body: str) -> dict[str, str]:
    """Split body into {heading: section_text} by level-2 headings."""
    out: dict[str, str] = {}
    matches = list(_SECTION_RE.finditer(body))
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        out[m.group(1).strip()] = body[start:end].strip()
    return out


def _section(sections: dict[str, str], *names: str) -> str | None:
    for name in names:
        for k, v in sections.items():
            if name in k:
                return v
    return None


# --- experience -------------------------------------------------------------

EXPERIENCE_SECTIONS = [
    "情境快照",
    "关键决策",
    "为什么这么决",
    "结果",
    "可复用教训",
    "适用边界",
]
EXPERIENCE_FM_REQUIRED = ["owner", "author", "source_type", "date", "confidence", "status"]

# 调研/参考文档:比"经验"轻——只客观呈现现状/发现/待确认,不套决策 6 段、不逼可复用教训。
# 冻结门禁只硬性要求"背景与目的"和"关键发现"两段(其余段落缺失只提醒),其它段落是模板建议。
RESEARCH_SECTIONS = ["调研背景与目的", "现状描述", "关键发现", "涉及系统 / 数据 / 角色", "待确认问题", "参考与来源"]
RESEARCH_REQUIRED = ["调研背景与目的", "关键发现"]
RESEARCH_FM_REQUIRED = ["owner", "author", "date", "status"]


def lint_research(doc: Document) -> list[Finding]:
    f: list[Finding] = []
    for key in RESEARCH_FM_REQUIRED:
        if not doc.frontmatter.get(key):
            f.append(Finding("error", f"frontmatter 缺少必填字段 `{key}`"))
    sections = _sections(doc.body)
    for name in RESEARCH_REQUIRED:                       # 硬门槛:只这两段
        sec = _section(sections, name)
        if sec is None:
            f.append(Finding("error", f"缺少必需段落 `## {name}`"))
        elif not sec.strip() or sec.strip() == "(材料未提供)":
            f.append(Finding("error", f"段落 `## {name}` 不能为空"))
    for name in RESEARCH_SECTIONS:                       # 其余段落:缺了只提醒,不拦冻结
        if name not in RESEARCH_REQUIRED and _section(sections, name) is None:
            f.append(Finding("warn", f"建议补上段落 `## {name}`"))
    return f


def lint_experience(doc: Document) -> list[Finding]:
    f: list[Finding] = []
    fm = doc.frontmatter
    for key in EXPERIENCE_FM_REQUIRED:
        if not fm.get(key):
            f.append(Finding("error", f"frontmatter 缺少必填字段 `{key}`"))

    sections = _sections(doc.body)
    for name in EXPERIENCE_SECTIONS:
        if _section(sections, name) is None:
            f.append(Finding("error", f"缺少必需段落 `## {name}`"))

    lessons = _section(sections, "可复用教训")
    if lessons:
        bullets = [ln for ln in lessons.splitlines() if ln.strip().startswith(("-", "*"))]
        for ln in bullets:
            tags = TAG_RE.findall(ln)
            if not tags:
                continue
            if "规律" not in tags and any(t in ("一次性", "判断") for t in tags):
                f.append(Finding(
                    "error",
                    f"`可复用教训`段只允许 [规律];发现 [{'/'.join(tags)}]: {ln.strip()[:50]}",
                ))
        # each 规律 should carry concrete content + an evidence [事实] nearby
        if "[规律]" in lessons and "[事实]" not in lessons:
            f.append(Finding("error", "`可复用教训`中的 [规律] 缺少 [事实] 作证据"))
        if "[规律]" in lessons and "边界" not in lessons:
            f.append(Finding("warn", "`可复用教训`中的 [规律] 未就近给出边界(应在`适用边界`补全)"))
        for ln in bullets:
            if "[规律]" in ln and not CONCRETE_RE.search(TAG_RE.sub("", ln)):
                f.append(Finding("warn", f"规律过于抽象、不可证伪: {ln.strip()[:50]}"))
            if "[规律]" in ln and any(w in ln for w in ABSTRACT_BLACKLIST) and not re.search(r"\d", ln):
                f.append(Finding("warn", f"规律疑似'正确的废话'(命中抽象词且无具体数据): {ln.strip()[:50]}"))

    boundary = _section(sections, "适用边界")
    if boundary and "[规律]" in (lessons or ""):
        for sub in ("前提", "失效信号", "已知不适用"):
            if sub not in boundary:
                f.append(Finding("error", f"`适用边界`缺少子字段 `{sub}`"))
    return f


# --- engineering spec -------------------------------------------------------

CONTRACT_BLOCKS = ["数据契约", "API 契约", "不变量", "验收用例"]
SHARED_REF_RE = re.compile(r"@contract:([A-Za-z0-9_\-]+)|\$ref:\s*shared/([A-Za-z0-9_\-]+)")


def lint_engineering(doc: Document, workspace: ws.Workspace | None = None) -> list[Finding]:
    f: list[Finding] = []
    if not doc.frontmatter.get("owner"):
        f.append(Finding("error", "frontmatter 缺少必填字段 `owner`"))

    sections = _sections(doc.body)
    for name in CONTRACT_BLOCKS:
        sec = _section(sections, name)
        if sec is None:
            f.append(Finding("error", f"缺少必需契约块 `## {name}`"))
        elif len(sec.strip()) < 10:
            f.append(Finding("error", f"契约块 `## {name}` 为空(冻结前必须填写)"))

    todos = TODO_HUMAN_RE.findall(doc.body)
    if todos:
        f.append(Finding(
            "error",
            f"仍有 {len(todos)} 个 TODO(human) 未清空 — 文档无法冻结(状态卡在 Reviewed)",
        ))

    acc = _section(sections, "验收用例")
    if acc is not None and not re.search(r"(GIVEN|给定|assert|断言|->|→|期望)", acc, re.IGNORECASE):
        f.append(Finding("warn", "`验收用例`未发现可执行断言/样例(应有 请求->期望 或 assert)"))

    # cross-reference: shared contract refs must resolve to a real file
    if workspace is not None:
        for m in SHARED_REF_RE.finditer(doc.body):
            cid = (m.group(1) or m.group(2)).split("@")[0]
            target = workspace.contracts_dir / f"{cid}.md"
            if not target.exists():
                f.append(Finding("error", f"引用的共享契约不存在: shared/contracts/{cid}.md"))

    # open-question anchors must be cleared before freeze (checked fully by oq gate)
    open_anchors = ws.find_anchors(doc.body)
    if open_anchors:
        f.append(Finding(
            "warn",
            f"仍有 {len(set(open_anchors))} 个开放问题锚点未解决: {', '.join(sorted(set(open_anchors)))}",
        ))
    return f


# --- dispatch ---------------------------------------------------------------

def lint_path(path: Path, workspace: ws.Workspace | None = None) -> list[Finding]:
    doc = load(path)
    rel = workspace.rel(path) if workspace else str(path)
    if path.name == "经验.md":
        findings = lint_experience(doc)
    elif path.name == "工程转化.md":
        findings = lint_engineering(doc, workspace)
    elif path.name == "调研.md":
        findings = lint_research(doc)
    elif EXPERIENCE_SECTIONS[0] in doc.body:
        findings = lint_experience(doc)
    elif CONTRACT_BLOCKS[0] in doc.body:
        findings = lint_engineering(doc, workspace)
    elif RESEARCH_SECTIONS[0] in doc.body:
        findings = lint_research(doc)
    else:
        findings = [Finding("warn", "无法判断文档类型(既非经验也非工程转化)")]
    for fi in findings:
        fi.doc = rel
    return findings
