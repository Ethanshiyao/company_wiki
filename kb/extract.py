"""Extract plain text from uploaded files for 起草经验 (draft).

By extension:
  .md/.txt/.markdown : stdlib decode (zero deps)
  .html/.htm         : stdlib html.parser (zero deps — strip tags, drop script/style)
  .docx              : stdlib zip + xml (zero deps — docx is a zip of XML)
  .pdf               : pypdf (optional; clear message if missing)
  .doc (legacy)      : antiword / libreoffice if present, else ask to convert
  .csv/.json/.svg/代码… : 纯文本,直接解码(svg 给的是它的 XML 源码)
  .xlsx              : stdlib zip + xml,每个工作表转成制表符分隔的行
  .zip               : 文件清单 + 里面能读的文件的文字(不解压到磁盘、不递归、有总量上限)
图片、音视频读不出文字(图片由对话上传时直接给模型看,见 uploads.py)。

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
TEXT_EXT = {".md", ".markdown", ".txt", "", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".svg", ".log", ".yaml", ".yml", ".ini",
            ".toml", ".sql", ".py", ".js", ".ts", ".java", ".go", ".sh", ".css", ".properties", ".conf"}
ZIP_FILES, ZIP_MEMBER, ZIP_TOTAL, ZIP_CHARS = 200, 5 * 1024 * 1024, 30 * 1024 * 1024, 6000   # 压缩包:最多列多少个、单个/合计最多读多少字节、每个文件留多少字
XLSX_ROWS = 2000


class ExtractError(RuntimeError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_BYTES:
        raise ExtractError(f"文件过大(>{MAX_BYTES // 1024 // 1024}MB)")
    ext = Path(filename).suffix.lower()
    if ext in TEXT_EXT:
        return _decode(data)
    if ext == ".xlsx":
        return _xlsx(data)
    if ext == ".zip":
        return _zip(data)
    if ext in (".html", ".htm"):
        return _html(data)
    if ext == ".docx":
        return _docx(data)
    if ext == ".pdf":
        return _pdf(data)
    if ext == ".doc":
        return _doc(data)
    raise ExtractError(f"读不出文字的文件类型: {ext}(能读:文本/代码、.csv、.json、.svg、.html、.pdf、.doc/.docx、.xlsx、.zip)")


def _xlsx(data: bytes) -> str:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        from xml.etree import ElementTree as ET
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = ["".join(t.text or "" for t in si.iter(ns + "t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si")]
        out, left = [], XLSX_ROWS
        for name in sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)):
            out.append(f"## {Path(name).stem}")
            for row in ET.fromstring(z.read(name)).iter(ns + "row"):
                cells = []
                for c in row.iter(ns + "c"):
                    v = c.find(ns + "v")
                    val = "".join(t.text or "" for t in c.iter(ns + "t")) if c.get("t") == "inlineStr" else (v.text or "" if v is not None else "")
                    if c.get("t") == "s" and val.isdigit() and int(val) < len(shared):
                        val = shared[int(val)]
                    cells.append(val.replace("\t", " ").replace("\n", " "))
                if any(cells):
                    out.append("\t".join(cells)); left -= 1
                if left <= 0:
                    return "\n".join(out) + f"\n…(只读了前 {XLSX_ROWS} 行)"
        return "\n".join(out)
    except (zipfile.BadZipFile, KeyError, SyntaxError) as e:
        raise ExtractError("不是有效的 .xlsx 文件") from e


def _zip(data: bytes) -> str:
    """只在内存里读:不落盘(没有路径穿越)、不递归解压、按声明大小和实际读取量两头设上限(防压缩炸弹)。"""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ExtractError("不是有效的 .zip 文件") from e
    infos = [i for i in z.infolist() if not i.is_dir()]
    out = [f"压缩包,共 {len(infos)} 个文件:"] + [f"- {i.filename} ({i.file_size} 字节)" for i in infos[:ZIP_FILES]]
    if len(infos) > ZIP_FILES:
        out.append(f"…(只列了前 {ZIP_FILES} 个)")
    budget = ZIP_TOTAL
    for i in infos[:ZIP_FILES]:
        ext = Path(i.filename).suffix.lower()
        if ext == ".zip" or i.file_size > ZIP_MEMBER or i.file_size > budget or not (ext in TEXT_EXT or ext in (".html", ".htm", ".docx", ".pdf", ".xlsx")):
            continue
        try:
            with z.open(i) as fh:
                raw = fh.read(ZIP_MEMBER + 1)
            if len(raw) > ZIP_MEMBER:
                continue
            budget -= len(raw)
            text = extract_text(Path(i.filename).name, raw).strip()
        except (ExtractError, RuntimeError, NotImplementedError, zipfile.BadZipFile, OSError):   # 加密、损坏、不支持的压缩方式:跳过这个文件
            continue
        if text:
            out.append(f"\n## {i.filename}\n{text[:ZIP_CHARS]}" + ("\n…(已截断)" if len(text) > ZIP_CHARS else ""))
    return "\n".join(out)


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
