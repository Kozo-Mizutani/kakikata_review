from pathlib import Path

from conftest import make_docx, make_pdf
from kakikata_review.chunking import make_chunks
from kakikata_review.config import ReviewConfig
from kakikata_review.extract import extract


def test_txt_line_numbers_without_pages(tmp_path: Path):
    p = tmp_path / "a.txt"
    p.write_text("一行目\n\n三行目です\n", encoding="cp932")
    doc = extract(p, ReviewConfig())
    assert not doc.has_pages and doc.unit == "行"
    assert [(b.no, b.text) for b in doc.blocks] == [(1, "一行目"), (3, "三行目です")]
    assert doc.position(None, 3) == "行3"
    assert "[3] 三行目です" in doc.render()
    assert any("行番号" in w for w in doc.warnings)


def test_txt_form_feed_pages(tmp_path: Path):
    p = tmp_path / "a.txt"
    p.write_text("p1の文\n\fp2の文\n続き", encoding="utf-8")
    doc = extract(p, ReviewConfig())
    assert doc.has_pages and doc.page_count == 2
    assert [(b.page, b.no) for b in doc.blocks] == [("1", 1), ("2", 2), ("2", 3)]
    assert "=== p.2 ===" in doc.render()
    assert doc.position("2", 3) == "p.2 行3"


def test_docx_page_break_table_heading(tmp_path: Path):
    p = make_docx(tmp_path / "a.docx", ["第一段落", "第二段落", "第三段落"], page_break_after=1,
                  table=[["項目", "値"], ["A", "1"]], heading="はじめに")
    doc = extract(p, ReviewConfig())
    assert doc.has_pages and doc.unit == "段落"
    texts = [(b.page, b.no, b.text) for b in doc.blocks]
    assert texts[0] == ("1", 1, "はじめに") and doc.blocks[0].heading
    assert ("1", 3, "第二段落") in texts
    assert ("2", 4, "第三段落") in texts
    assert any(t[2] == "| 項目 | 値 |" for t in texts)


def test_docx_without_pages_uses_paragraph_numbers(tmp_path: Path):
    p = make_docx(tmp_path / "a.docx", ["一", "二"])
    doc = extract(p, ReviewConfig())
    assert not doc.has_pages
    assert doc.position(None, 2) == "段落2"
    assert all(b.page is None for b in doc.blocks)


def test_pdf_pages(tmp_path: Path):
    p = make_pdf(tmp_path / "a.pdf", ["これは一ページ目の本文です。十分な長さのテキストを入れておきます。",
                                      "二ページ目の本文です。こちらも十分な長さのテキストを入れておきます。"])
    doc = extract(p, ReviewConfig())
    assert doc.kind == "pdf" and doc.page_count == 2 and doc.unit is None
    assert {b.page for b in doc.blocks} == {"1", "2"}
    assert doc.position("2", 5) == "p.2"


def test_chunks_respect_pages_and_limit(tmp_path: Path):
    p = tmp_path / "a.txt"
    p.write_text("\f".join("あ" * 300 for _ in range(10)), encoding="utf-8")
    doc = extract(p, ReviewConfig())
    chunks = make_chunks(doc, 1000)
    assert len(chunks) > 1
    assert all(len(c.text) <= 1100 for c in chunks)
    pages = [b.page for c in chunks for b in c.blocks]
    assert pages == [str(i) for i in range(1, 11)]
    # 1 ページが上限を超える場合は分割される
    big = make_chunks(doc, 200)
    assert len(big) >= 10
