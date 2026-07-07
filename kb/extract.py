"""Extract plain text from uploaded files for 起草经验 (draft).

By extension:
  .md/.txt/.markdown : stdlib decode (zero deps)
  .html/.htm         : stdlib html.parser (zero deps — strip tags, drop script/style)
  .docx              : stdlib zip + xml (zero deps — docx is a zip of XML)
  .pdf               : pypdf (optional; clear message if missing)
  .doc (legacy)      : antiword / libreoffice if present, else ask to convert

The extracted text becomes the raw material fed to the draft agent.
"""

from __future__ import annotations

import html
import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path

MAX_BYTES = 20 * 1024 * 1024  # 20MB upload cap


class ExtractError(RuntimeError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise ExtractError(f"文件过大(>{MAX_BYTES // 1024 // 1024}MB)")
    ext = Path(filename).suffix.lower()
    if ext in (".md", ".markdown", ".txt", ""):
        return _decode(data)
    if ext in (".html", ".htm"):
        return _html(data)
    if ext == ".docx":
        return _docx(data)
    if ext == ".pdf":
        return _pdf(data)
    if ext == ".doc":
        return _doc(data)
    raise ExtractError(f"不支持的文件类型: {ext}(支持 .md/.txt/.html/.pdf/.doc/.docx)")


def _decode(data: bytes) -> str:
    for enc in ("utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except (zipfile.BadZipFile, KeyError) as e:
        raise ExtractError("不是有效的 .docx 文件") from e
    # paragraphs -> newlines; tabs; then strip all tags; unescape entities
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab\b[^>]*/>", "\t", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _HTMLText(HTMLParser):
    """Strip HTML to readable prose: drop script/style/head, turn block tags into
    line breaks, keep text + entities (convert_charrefs unescapes &amp; etc.)."""

    _BLOCK = {"p", "div", "br", "hr", "li", "tr", "blockquote", "pre", "section",
              "article", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
              "ul", "ol", "table", "figcaption"}
    # content-bearing tags whose text is not prose — must have proper close tags
    # (no void elements like <meta>/<link>, which would never decrement the depth)
    _SKIP = {"script", "style", "title", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._skip == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _html(data: bytes) -> str:
    p = _HTMLText()
    try:
        p.feed(_decode(data))
        p.close()
    except Exception as e:  # noqa: BLE001 — malformed HTML
        raise ExtractError(f"HTML 解析失败: {e}") from e
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in p.text().split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not text:
        raise ExtractError("HTML 没提取到正文文本")
    return text


def pdf_pages(data: bytes) -> list[str]:
    """按页返回 PDF 文本(1 页 1 条,含空页占位)。供溯源"按页精确锚点"用(id=<file>#p<n>)。"""
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise ExtractError("解析 PDF 需要 pypdf:在服务器 pip install pypdf(已在 requirements.txt)") from e
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001
        raise ExtractError(f"PDF 解析失败: {e}") from e
    return [(p.extract_text() or "").strip() for p in reader.pages]


def _pdf(data: bytes) -> str:
    text = "\n\n".join(p for p in pdf_pages(data) if p)
    if not text.strip():
        raise ExtractError("PDF 没提取到文本(可能是扫描件/图片 PDF,需 OCR,暂不支持)")
    return text


def _doc(data: bytes) -> str:
    """Legacy binary .doc — best effort via system tools."""
    if shutil.which("antiword"):
        with tempfile.NamedTemporaryFile(suffix=".doc") as f:
            f.write(data)
            f.flush()
            out = subprocess.run(["antiword", f.name], capture_output=True, text=True)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout
    if shutil.which("soffice"):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "in.doc"
            src.write_bytes(data)
            r = subprocess.run(
                ["soffice", "--headless", "--convert-to", "txt:Text", "--outdir", d, str(src)],
                capture_output=True, text=True, timeout=60,
            )
            txt = Path(d) / "in.txt"
            if r.returncode == 0 and txt.exists():
                return _decode(txt.read_bytes())
    raise ExtractError("旧版 .doc 需服务器安装 antiword 或 libreoffice;最省事的办法是另存为 .docx 或 .pdf 再上传")
