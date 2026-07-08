"""档1 knowledge graph — a *projection* of the markdown, never a second truth source.

The graph is compiled from edges that already exist in the repo: frontmatter
(`entities`, `supersedes`, `related`, `author`, `source_person`, `owner`),
shared-contract references in bodies, and conflicts.md rows. Every edge carries
`source_file` + `source_line`; an edge that can't be traced back to a real line
is a hard error (DESIGN.md §10). The only way to change the graph is to edit a
document and recompile. Output is a `report.md` of one-click-actionable todos —
not an interactive graph browser.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import workspace as ws
from .frontmatter import load

ENTITY_HEADER_RE = re.compile(r"^###\s+(.+)$", re.MULTILINE)
SHARED_REF_RE = re.compile(r"@contract:([A-Za-z0-9_\-]+)|\$ref:\s*shared/([A-Za-z0-9_\-]+)")


@dataclass
class Edge:
    src: str
    rel: str  # attaches_to | supersedes | references | sourced_by | conflicts_with
    dst: str
    source_file: str
    source_line: int


@dataclass
class Graph:
    nodes: dict[str, str] = field(default_factory=dict)  # id -> kind
    edges: list[Edge] = field(default_factory=list)
    dangling: list[Edge] = field(default_factory=list)

    def add_node(self, nid: str, kind: str) -> None:
        # decisions/contracts declared explicitly win over inferred placeholders
        if nid not in self.nodes or self.nodes[nid] == "?":
            self.nodes[nid] = kind

    def to_dict(self) -> dict:
        """给前端"星图"知识图谱用的结构:节点(含连接度)+ 边(关系类型)。"""
        deg: dict[str, int] = {}
        for e in self.edges:
            deg[e.src] = deg.get(e.src, 0) + 1
            deg[e.dst] = deg.get(e.dst, 0) + 1
        return {
            "nodes": [{"id": nid, "kind": kind, "deg": deg.get(nid, 0)} for nid, kind in self.nodes.items()],
            "edges": [{"s": e.src, "d": e.dst, "rel": e.rel} for e in self.edges],
        }

    def inbound(self, nid: str, rel: str | None = None) -> list[Edge]:
        return [e for e in self.edges if e.dst == nid and (rel is None or e.rel == rel)]

    def outbound(self, nid: str, rel: str | None = None) -> list[Edge]:
        return [e for e in self.edges if e.src == nid and (rel is None or e.rel == rel)]


def _as_list(v) -> list:
    """frontmatter 列表字段的健壮读法:标量字符串当单元素列表(否则 for 会把字符串逐字符拆开)。"""
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    return list(v)


def _fm_line(path: Path, key: str) -> int:
    try:
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith(f"{key}:"):
                return i
    except OSError:
        pass
    return 1


def build(workspace: ws.Workspace) -> Graph:
    g = Graph()

    # 1. Decisions / canonical anchors from entities.md
    declared_entities: set[str] = set()
    if workspace.entities_file.exists():
        for m in ENTITY_HEADER_RE.finditer(workspace.entities_file.read_text(encoding="utf-8")):
            name = m.group(1).split("|")[0].strip()
            declared_entities.add(name)
            g.add_node(name, "Decision")

    # 2. Contracts
    declared_contracts: set[str] = set()
    for cf in workspace.contract_files():
        declared_contracts.add(cf.stem)
        g.add_node(cf.stem, "Contract")

    # 3. Documents and their edges
    for path in workspace.all_docs() + workspace.research_docs():
        rel = workspace.rel(path)
        kind = ("Experience" if path.name == "经验.md"
                else "Research" if path.name == "调研.md"
                else "Engineering")
        g.add_node(rel, kind)
        doc = load(path)
        fm = doc.frontmatter

        for ent in _as_list(fm.get("entities")):   # _as_list:标量 "x" 也当 ["x"],否则会被逐字符拆开
            ent = str(ent).strip()
            if ent:
                g.add_node(ent, "Decision" if ent in declared_entities else "?")
                g.edges.append(Edge(rel, "attaches_to", ent, rel, _fm_line(path, "entities")))

        for sup in _as_list(fm.get("supersedes")):
            sup = str(sup).strip()
            if sup:
                g.add_node(sup, "?")
                g.edges.append(Edge(rel, "supersedes", sup, rel, _fm_line(path, "supersedes")))

        for rel_to in _as_list(fm.get("related")):   # 文档↔文档关联(「建议关联」采纳后写入)
            rel_to = str(rel_to).strip()
            if rel_to:
                g.add_node(rel_to, "?")   # 指向真实文档 → 该文档自身迭代时会把 "?" 升级成真实 kind
                g.edges.append(Edge(rel, "relates_to", rel_to, rel, _fm_line(path, "related")))

        for who_key in ("author", "source_person", "owner"):
            who = fm.get(who_key)
            if who:
                who = str(who).strip()
                g.add_node(who, "Person")
                g.edges.append(Edge(rel, "sourced_by", who, rel, _fm_line(path, who_key)))

        body_lines = doc.body.splitlines()
        for i, line in enumerate(body_lines, 1):
            for m in SHARED_REF_RE.finditer(line):
                cid = (m.group(1) or m.group(2)).split("@")[0]
                g.add_node(cid, "Contract" if cid in declared_contracts else "?")
                g.edges.append(Edge(rel, "references", cid, rel, i))

    # 4. Conflicts from conflicts.md (loose parse: "A ... 与 B ... 冲突")
    if workspace.conflicts_file.exists():
        for i, line in enumerate(workspace.conflicts_file.read_text(encoding="utf-8").splitlines(), 1):
            if "冲突" in line and "status: open" in line.replace(" ", " "):
                g.edges.append(Edge(line.strip()[:40], "conflicts_with", "?", "memory/conflicts.md", i))

    # 5. Dangling = edge whose dst node was only inferred ("?") and never declared
    for e in g.edges:
        if e.rel in ("attaches_to", "references", "supersedes", "relates_to") and g.nodes.get(e.dst) == "?":
            g.dangling.append(e)
    return g


# --- queries ----------------------------------------------------------------

def blast_radius(g: Graph, decision: str) -> list[str]:
    """Docs/contracts transitively affected if `decision` changes."""
    seen: set[str] = set()
    frontier = [decision]
    while frontier:
        node = frontier.pop()
        for e in g.inbound(node):  # who depends on this node
            if e.src not in seen:
                seen.add(e.src)
                frontier.append(e.src)
    return sorted(seen)


def orphans(g: Graph) -> list[str]:
    out = []
    for nid, kind in g.nodes.items():
        if kind == "Decision" and not g.inbound(nid, "attaches_to"):
            out.append(f"Decision『{nid}』无任何经验/spec 挂载")
        if kind in ("Experience", "Engineering") and not g.outbound(nid, "attaches_to"):
            out.append(f"{kind} {nid} 未挂载到任何 canonical 决策点")
    return sorted(out)


def cycles(g: Graph) -> list[list[str]]:
    """Cycles in the supersedes relation (口径打架)."""
    adj: dict[str, list[str]] = {}
    for e in g.edges:
        if e.rel == "supersedes":
            adj.setdefault(e.src, []).append(e.dst)
    found: list[list[str]] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}

    def dfs(node: str, stack: list[str]) -> None:
        color[node] = GRAY
        stack.append(node)
        for nxt in adj.get(node, []):
            if color.get(nxt, WHITE) == GRAY:
                cyc = stack[stack.index(nxt):] + [nxt]
                found.append(cyc)
            elif color.get(nxt, WHITE) == WHITE:
                dfs(nxt, stack)
        stack.pop()
        color[node] = BLACK

    for n in list(adj):
        if color.get(n, WHITE) == WHITE:
            dfs(n, [])
    return found


def report(workspace: ws.Workspace, g: Graph) -> str:
    lines = [
        "<!-- GENERATED by `kb graph report` — DO NOT EDIT. Edit the docs and recompile. -->",
        "# 知识库体检报告\n",
        f"节点 {len(g.nodes)} · 边 {len(g.edges)}\n",
    ]

    def block(title: str, items: list[str]) -> None:
        lines.append(f"## {title}")
        if items:
            lines.extend(f"- [ ] {it}" for it in items)
        else:
            lines.append("- ✓ 无")
        lines.append("")

    block("Dangling 边(指向不存在的决策/契约,需补 entities.md 或修正引用)",
          [f"{e.source_file}:{e.source_line} {e.src} --{e.rel}--> 『{e.dst}』(未声明)" for e in g.dangling])
    block("孤儿(未挂载 / 无人引用)", orphans(g))
    block("循环 supersede(结论口径打架,需仲裁)",
          [" → ".join(c) for c in cycles(g)])

    return "\n".join(lines)
