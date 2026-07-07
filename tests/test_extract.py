"""Tests for file text extraction (draft import)."""

from __future__ import annotations

import io
import zipfile

import pytest

from kb import extract


def test_md_and_txt():
    assert extract.extract_text("notes.md", "# 标题\n正文".encode("utf-8")) == "# 标题\n正文"
    assert "限流" in extract.extract_text("a.txt", "搜索加了限流".encode("utf-8"))


def test_gb18030_decode():
    data = "中文内容".encode("gb18030")
    assert "中文内容" in extract.extract_text("x.txt", data)


def _make_docx(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc = (
        '<?xml version="1.0"?><w:document xmlns:w="x"><w:body>' + body + "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def test_docx_extract_zero_deps():
    data = _make_docx(["第一段 Redis 缓存", "第二段 限流 500 QPS"])
    text = extract.extract_text("经验.docx", data)
    assert "第一段 Redis 缓存" in text
    assert "第二段 限流 500 QPS" in text
    assert "<w:" not in text  # tags stripped


def test_docx_entities_unescaped():
    data = _make_docx(["a &amp; b &lt; c"])
    assert "a & b < c" in extract.extract_text("x.docx", data)


def test_html_extract_strips_tags_and_chrome():
    html = (
        b"<html><head><title>T</title><style>.x{color:red}</style></head>"
        b"<body><h1>Redis \xe7\xbc\x93\xe5\xad\x98</h1>"
        b"<p>\xe7\xac\xac\xe4\xb8\x80\xe6\xae\xb5 a &amp; b</p>"
        b"<script>var z=1;</script>"
        b"<ul><li>\xe9\x99\x90\xe6\xb5\x81 500 QPS</li></ul></body></html>"
    )
    text = extract.extract_text("page.html", html)
    assert "Redis 缓存" in text
    assert "第一段 a & b" in text          # entities unescaped
    assert "限流 500 QPS" in text
    assert "<" not in text and ">" not in text  # tags gone
    assert "var z" not in text and "color:red" not in text  # script/style dropped


def test_htm_extension_supported():
    assert "正文内容" in extract.extract_text("x.htm", b"<p>\xe6\xad\xa3\xe6\x96\x87\xe5\x86\x85\xe5\xae\xb9</p>")


def test_bad_docx_raises():
    with pytest.raises(extract.ExtractError):
        extract.extract_text("x.docx", b"not a zip")


def test_unsupported_ext():
    with pytest.raises(extract.ExtractError):
        extract.extract_text("a.xlsx", b"...")


def test_too_large():
    with pytest.raises(extract.ExtractError):
        extract.extract_text("big.md", b"x" * (extract.MAX_BYTES + 1))


def test_pdf_if_available():
    pytest.importorskip("pypdf")
    # build a tiny 1-page PDF with text using pypdf's writer if available
    try:
        from pypdf import PdfWriter
    except Exception:
        pytest.skip("pypdf writer unavailable")
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    # a blank page has no text -> our extractor raises the "no text" error; that's expected behavior
    with pytest.raises(extract.ExtractError):
        extract.extract_text("blank.pdf", buf.getvalue())
