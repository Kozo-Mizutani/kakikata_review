"""文書の構造（見出し・図表の題名）の読み取り。"""
from __future__ import annotations

from pathlib import Path

import docx
from docx.shared import Pt

from kakikata_review.config import ReviewConfig
from kakikata_review.extract import extract
from kakikata_review.llm import LLMTruncated
from kakikata_review.profiles import load_profile
from kakikata_review.structure import outline_lines, read_structure

from conftest import FakeLLM


def _doc(tmp_path: Path) -> Path:
    d = docx.Document()
    d.add_paragraph("実験データの管理", style="Title")
    d.add_paragraph("1. はじめに", style="Heading 1")
    d.add_paragraph("本文です。" * 50)
    p = d.add_paragraph()
    r = p.add_run("2. 方法")          # 見出しスタイルなし、太字・大きい文字
    r.bold, r.font.size = True, Pt(14)
    d.add_paragraph("1. 質問紙を配る．")
    d.add_paragraph("図 1　全体の流れ")
    path = tmp_path / "s.docx"
    d.save(str(path))
    return path


def test_outline_lines_show_hints_and_shorten_long_paragraphs(tmp_path):
    doc = extract(_doc(tmp_path), ReviewConfig())
    lines = outline_lines(doc)
    assert lines[0].startswith("@1 (8字) 実験データの管理 〔スタイル「Title」")
    assert "スタイル「heading 1」" in lines[1] and "アウトライン レベル1" in lines[1]
    assert " … " in lines[2] and len(lines[2]) < 100           # 長い段落は先頭と末尾だけ
    assert "〔太字・14pt" in lines[3]
    assert "〔" not in lines[4]


def test_read_structure_uses_llm_and_rejects_mismatches(tmp_path):
    doc = extract(_doc(tmp_path), ReviewConfig())
    llm = FakeLLM({"structure": {"headings": [
        {"para": 1, "level": 0, "title": "実験データの管理"},
        {"para": 2, "level": 1, "title": "1. はじめに"},
        {"para": 4, "level": 1, "title": "2. 方法"},
        {"para": 5, "level": 2, "title": "全く違う題名"},        # 段落と一致しない → 除外
        {"para": 99, "level": 1, "title": "存在しない"}],         # 範囲外 → 除外
        "captions": [{"para": "@6", "kind": "図", "label": "図 1", "title": "図 1　全体の流れ"}]}})
    st = read_structure(llm, load_profile("default"), doc, 10_000)
    assert st.source == "llm"
    assert [(h.index, h.level) for h in st.headings] == [(0, 0), (1, 1), (3, 1)]
    assert [(c.index, c.kind, c.label) for c in st.captions] == [(5, "図", "図1")]
    assert "2 件を除外" in st.note
    assert st.section_of(4).title == "2. 方法" and st.section_of(0) is None


def test_read_structure_falls_back_to_heading_styles(tmp_path):
    doc = extract(_doc(tmp_path), ReviewConfig())

    def fail(_messages):
        raise LLMTruncated("切れた")
    st = read_structure(FakeLLM({"structure": fail}), load_profile("default"), doc, 10_000)
    assert st.source == "style" and "失敗" in st.note
    assert [(h.index, h.level) for h in st.headings] == [(0, 0), (1, 1)]   # 書式だけの「2. 方法」は拾えない
    assert [c.label for c in st.captions] == ["図1"]


def test_read_structure_splits_long_outline(tmp_path):
    doc = extract(_doc(tmp_path), ReviewConfig())
    llm = FakeLLM({"structure": {"headings": [], "captions": []}})
    read_structure(llm, load_profile("default"), doc, 120)
    assert len([t for t, _ in llm.calls if t.startswith("structure")]) >= 2


def test_read_structure_guards_against_bad_llm_judgments(tmp_path):
    doc = extract(_doc(tmp_path), ReviewConfig())
    # 長い段落（150 字超）を見出しとした判断は捨て、LLM が見逃した見出しスタイルの段落は加える
    llm = FakeLLM({"structure": {"headings": [
        {"para": 2, "level": 1, "title": "1. はじめに"},
        {"para": 3, "level": 1, "title": "本文です。本文です。"},
        {"para": 4, "level": 1, "title": "2. 方法"}], "captions": []}})
    st = read_structure(llm, load_profile("default"), doc, 10_000)
    assert [(h.index, h.level) for h in st.headings] == [(0, 0), (1, 1), (3, 1)]
    assert "長い段落" in st.note and "見出しスタイルの段落 1 件を加えた" in st.note


def test_read_structure_falls_back_when_llm_disagrees_with_styles(tmp_path):
    d = docx.Document()
    for i in range(4):
        d.add_paragraph(f"{i + 1}. 節", style="Heading 1")
        d.add_paragraph("本文。" * 10)
    path = tmp_path / "h.docx"
    d.save(str(path))
    doc = extract(path, ReviewConfig())
    llm = FakeLLM({"structure": {"headings": [{"para": 1, "level": 1, "title": "1. 節"}], "captions": []}})
    st = read_structure(llm, load_profile("default"), doc, 10_000)
    assert st.source == "style" and len(st.headings) == 4 and "食い違った" in st.note


def test_read_structure_splits_outline_when_truncated(tmp_path):
    d = docx.Document()
    for i in range(30):
        d.add_paragraph(f"{i + 1}. 節", style="Heading 1")
        d.add_paragraph("本文。" * 10)
    path = tmp_path / "long.docx"
    d.save(str(path))
    doc = extract(path, ReviewConfig())

    def answer(messages):
        text = messages[-1]["content"]
        nums = [int(x) for x in __import__("re").findall(r"^@(\d+) ", text, __import__("re").M)]
        return {"headings": [{"para": n, "level": 1, "title": doc.blocks[n - 1].text} for n in nums if n % 2 == 1],
                "captions": []}
    llm = FakeLLM({"structure1.": answer, "structure1": LLMTruncatedResp()})
    st = read_structure(llm, load_profile("default"), doc, 100_000)
    tasks = [t for t, _ in llm.calls]
    assert tasks[:3] == ["structure1", "structure1.1", "structure1.2"]
    assert st.source == "llm" and len(st.headings) == 30


class LLMTruncatedResp:
    def __call__(self, _messages):
        raise LLMTruncated("切れた")
