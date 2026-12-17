"""附件的「机器可读副本」:上传时解析一次,存进 kb_attach_text。

原件原样留在 .kb/raw/doc-<文档id>/;这里存的是从它读出来的文字 —— 进检索、给 AI 读、在附件页给人核对。
文本类(PDF / Word / 表格 / 压缩包 / 代码 / 网页)用 extract 抽字;图片、以及抽不出字的 PDF(扫描件)让模型看图转写。
"""
from __future__ import annotations

import base64
import datetime as dt
from pathlib import Path

from . import docs, extract, llm, uploads
from . import workspace as ws

KEEP = 200_000            # 每个附件最多存这么多字(够一份上百页的制度);再长的截断并注明
PDF_BYTES = 20_000_000    # 给模型看的 PDF 上限(base64 后仍在接口的 32 MB 请求上限内)
BACKFILL = 200            # 每轮刷新最多补解析这么多个旧附件

VISION = """你在把一份文件转成可检索的文字,供之后回答问题时查阅。
- 把画面里的全部文字原样转写出来(表格按行列写成 Markdown 表格,保持原有顺序)。
- 流程图、架构图、界面截图:再用几句话写清结构 —— 有哪些步骤或模块、谁指向谁、判断条件和金额/期限等数字。
- 只写文件里有的,不要推测、不要评价、不要加开场白。看不清的地方写「(看不清)」。"""


def parse(name: str, data: bytes) -> tuple[str, str, str]:
    """返回 (文字, 方式, 没读出来的原因)。方式: text 抽字 / vision 模型看图 / none 没读出来。"""
    ext = Path(name).suffix.lower()
    why = ""
    if ext not in uploads.IMAGE:
        try:
            return extract.extract_text(name, data).strip(), "text", ""
        except (extract.ExtractError, RuntimeError) as e:
            if ext != ".pdf":
                return "", "none", str(e)[:300]
            why = str(e)                                   # PDF 抽不出字(扫描件,或没装 pypdf)→ 让模型直接看
    mime = "application/pdf" if ext == ".pdf" else uploads._image_mime(data)
    if not mime:
        return "", "none", "不是有效的图片文件"
    if len(data) > (PDF_BYTES if ext == ".pdf" else uploads.IMAGE_BYTES):
        return "", "none", (why + ";" if why else "") + "文件太大,模型看不了(图片上限 3.5 MB,PDF 上限 20 MB)"
    if not llm.available():
        return "", "none", "还没配置模型,无法识图"
    block = {"type": "document" if ext == ".pdf" else "image",
             "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode()}}
    try:
        text = llm.complete_blocks(VISION, [block, {"type": "text", "text": f"文件名:{name}"}],
                                   effort="low", max_tokens=16000, purpose="attachment")
    except Exception as e:  # noqa: BLE001 — 识图失败不能让上传失败;记下原因,下轮刷新再试
        return "", "none", f"{type(e).__name__}: {e}"[:300]
    return text.strip(), "vision", ""


def index(w: ws.Workspace, rel: str, name: str, data: bytes | None = None) -> dict:
    """解析一个附件并存下来(重复调用 = 重新解析)。模型调用在事务外。"""
    doc_id = docs._row(w, rel)[0]
    if data is None:
        data = docs.attachment_path(w, rel, name).read_bytes()
    text, how, err = parse(name, data)
    if len(text) > KEEP:
        text = text[:KEEP] + f"\n…(原文更长,只收录了前 {KEEP} 字)"
    with w.db.tx():
        w.db.q("DELETE FROM kb_attach_text WHERE doc_id = ? AND name = ?", (doc_id, name))
        w.db.q("INSERT INTO kb_attach_text (doc_id, name, how, err, body, parsed_at) VALUES (?, ?, ?, ?, ?, ?)",
               (doc_id, name, how, err, text, dt.datetime.now().replace(microsecond=0)))
        w.db.bump()
    return {"name": name, "how": how, "err": err, "text": text}


def read(w: ws.Workspace, rel: str, name: str) -> dict:
    """给 AI 读:存下来的文字;还没解析过(老附件)就现在解析。"""
    name = docs.attachment_path(w, rel, name).name
    r = w.db.one("SELECT how, err, body FROM kb_attach_text WHERE doc_id = ? AND name = ?", (docs._row(w, rel)[0], name))
    return {"name": name, "how": r[0], "err": r[1], "text": r[2]} if r else index(w, rel, name)


def backfill(w: ws.Workspace) -> int:
    """补解析:没解析过的老附件,和上次没读出来的(模型当时不可用等)。随每日刷新跑。"""
    have = {(r[0], r[1]) for r in w.db.q("SELECT doc_id, name FROM kb_attach_text WHERE how <> 'none'")}
    live = {r[0]: r[1] for r in w.db.q("SELECT id, path FROM kb_docs WHERE live = 1")}
    todo = [(live[int(d.name[4:])], f.name) for d in sorted((w.root / ".kb" / "raw").glob("doc-*"))
            if d.name[4:].isdigit() and int(d.name[4:]) in live
            for f in sorted(d.iterdir()) if f.is_file() and (int(d.name[4:]), f.name) not in have]
    for rel, name in todo[:BACKFILL]:       # ponytail: 串行;一次性补几百个旧附件嫌慢时改成线程池
        index(w, rel, name)
    return min(len(todo), BACKFILL)
