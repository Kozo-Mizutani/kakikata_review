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
    assert "@3 三行目です" in doc.render()
    assert not doc.has_pages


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


def test_marker_leak_is_removed_but_not_mail_or_code():
    from kakikata_review.extract import Layout, normalize_prose, strip_markers
    from kakikata_review.notes import parse_loc
    assert strip_markers("@287 [10] 林 由美：アンケート調査") == "[10] 林 由美：アンケート調査"
    assert strip_markers("@12") == ""
    # メールアドレス、アカウント名、単価、コード、時刻は残す
    for s in ("taro@example.ac.jp", "連絡は @example まで", "@100円", "x@1;", "a@12 b", "集合 @10:30"):
        assert strip_markers(s) == s
    # 指摘の文の目印は、結果ファイルを作るときに利用者向けの表記にする（見出しがなければ段落番号）
    lay = Layout("段落", False, [(n, None, False) for n in range(1, 300)])
    assert lay.display_prose("@108 の記述と @12 が矛盾") == "段落108 の記述と 段落12 が矛盾"
    assert lay.display_prose("taro@example.ac.jp") == "taro@example.ac.jp"
    assert lay.display_prose("直前の段落（@258）と（@157-160）") == "直前の段落（段落258）と（段落157〜160）"
    assert lay.display_prose("@example と a@1b") == "@example と a@1b"
    assert normalize_prose("段落34と段落2〜4、2 段落目", "段落") == "@34と@2〜@4、2 段落目"
    assert parse_loc("@12") == (None, 12)


def test_chunks_are_balanced_and_cut_before_headings(tmp_path):
    from kakikata_review.chunking import make_chunks
    from kakikata_review.extract import Block, Document
    blocks, no = [], 0
    for sec in range(6):                       # 6 節 × (見出し + 本文 4 段落 × 500 字)
        no += 1
        blocks.append(Block(no, None, f"{sec + 1}. 節", heading=True))
        for _ in range(4):
            no += 1
            blocks.append(Block(no, None, "あ" * 500))
    doc = Document(tmp_path / "x.docx", "docx", blocks, False, "段落")
    chunks = make_chunks(doc, 9_000)           # 全体約 12,000 字 → 2 範囲（前から詰めると 9,000 字と 3,000 字）
    assert len(chunks) == 2
    assert all(c.blocks[0].heading for c in chunks)
    sizes = [len(c.text) for c in chunks]
    assert max(sizes) - min(sizes) < 2_500


def test_docx_superscript_citation_numbers(tmp_path):
    import docx
    d = docx.Document()
    p = d.add_paragraph("先行研究で報告されている")
    p.add_run("1,").font.superscript = True
    p.add_run("2").font.superscript = True
    p.add_run("。面積は 3 m")
    p.add_run("2").font.superscript = True
    p.add_run(" である。")
    path = tmp_path / "s.docx"
    d.save(str(path))
    doc = extract(path, ReviewConfig())
    assert doc.blocks[0].text == "先行研究で報告されている[1,2]。面積は 3 m2 である。"


def test_display_position_by_section_and_quote_check(tmp_path):
    from kakikata_review.extract import Block, Document
    texts = ["卒業論文の題名", "1. はじめに", "本研究では出席の管理を扱う。", "次に方法を述べる。",
             "2. 方法", "| 項目 | 値 |", "| 人数 | 20 |", "対象は 20 名である。"]
    blocks = [Block(i + 1, None, t, hints="表の行" if t.startswith("|") else "") for i, t in enumerate(texts)]
    doc = Document(tmp_path / "a.docx", "docx", blocks, False, "段落")
    assert doc.layout().display_position(None, 3) == "段落3"                       # 見出しがなければ従来の表記
    doc.heads = [(1, "1. はじめに"), (4, "2. 方法")]
    assert doc.layout().display_position(None, 1) == "文書の冒頭から 1 段落目"
    assert doc.layout().display_position(None, 2) == "見出し「1. はじめに」"
    assert doc.layout().display_position(None, 4) == "「1. はじめに」の 2 段落目"
    assert doc.layout().display_position(None, 7) == "「2. 方法」の表の 2 行目"
    assert doc.layout().display_position(None, 8) == "「2. 方法」の 1 段落目"         # 表の行は段落に数えない
    assert doc.locate_quote("出席の管理", 3) == (3, None)                  # その段落にある
    assert doc.locate_quote("対象は 20 名", 3) == (8, None)                # 別の段落に 1 か所 → 位置を直す
    assert doc.locate_quote("本研究では出席を管理", 3) == (3, "本研究では出席の管理")  # 少し違う → 原文どおりに
    assert doc.locate_quote("まったく関係のない文言です", 3) == (3, "")       # 見つからない
