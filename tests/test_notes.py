from pathlib import Path

from kakikata_review.config import ReviewConfig
from kakikata_review.extract import extract
from kakikata_review.notes import (build_glossary, detect_style_violations, detect_variants, empty_notes,
                             fit_notes, merge_notes, parse_loc)
from kakikata_review.profiles import PreferredForm, StyleRules


def test_parse_loc():
    assert parse_loc("p.3 段落12") == ("3", 12)
    assert parse_loc("行5") == (None, 5)
    assert parse_loc("p.7") == ("7", None)
    assert parse_loc(None) == (None, None)


def test_merge_terms_by_variant_key():
    n = empty_notes()
    merge_notes(n, {"terms": [{"term": "ユーザー", "forms": [{"form": "ユーザー", "locs": ["p.1"]}]}]})
    merge_notes(n, {"terms": [{"term": "ユーザ", "forms": [{"form": "ユーザ", "locs": ["p.5"]}], "defined_at": "p.1"}]})
    assert len(n["terms"]) == 1
    t = n["terms"][0]
    assert {f["form"] for f in t["forms"]} == {"ユーザー", "ユーザ"} and t["defined_at"] == ("1", None)


def test_fit_notes_shrinks():
    n = empty_notes()
    merge_notes(n, {"page_summaries": [{"loc": f"p.{i}", "summary": "あ" * 300} for i in range(100)]})
    full = fit_notes(n, 10**9)
    small = fit_notes(n, 3000)
    assert len(small) <= 3100 < len(full)


def _doc(tmp_path: Path, text: str):
    p = tmp_path / "a.txt"
    p.write_text(text, encoding="utf-8")
    return extract(p, ReviewConfig())


def test_detect_variants(tmp_path: Path):
    doc = _doc(tmp_path, "サーバーに接続する。\nサーバの設定。\nデータベースとデータ。\nＡＩとAI")
    keys = {tuple(sorted(f["form"] for f in g["forms"])) for g in detect_variants(doc)}
    assert ("サーバ", "サーバー") in keys
    assert ("AI", "ＡＩ") in keys
    assert not any("データ" in k for ks in keys for k in ks)


def test_style_violations(tmp_path: Path):
    doc = _doc(tmp_path, "ユーザーが使う。\nユーザが使います。\n")
    rules = StyleRules("t", [PreferredForm("ユーザー", ["ユーザ"])], "である")
    v = detect_style_violations(doc, rules)
    assert any(x.get("avoid") == "ユーザ" and x["locs"] == [(None, 2)] for x in v)
    assert any("文体" in x["description"] and x["locs"] == [(None, 2)] for x in v)


def test_glossary_variants_first():
    n = empty_notes()
    merge_notes(n, {"terms": [{"term": "実験", "forms": [{"form": "実験", "locs": ["p.1"]}]},
                              {"term": "ユーザー", "forms": [{"form": "ユーザー", "locs": ["p.1"]},
                                                           {"form": "ユーザ", "locs": ["p.2"]}]}]})
    g = build_glossary(n, [])
    assert g[0]["term"] == "ユーザー" and g[0]["variant"] and not g[1]["variant"]


def test_notes_from_terms_groups_forms_and_accepts_old_shape():
    from kakikata_review.notes import notes_from_terms
    n = notes_from_terms({"terms": [{"term": "ユーザー", "form": "ユーザー", "locs": ["段落1"]},
                                    {"term": "ユーザー", "form": "ユーザ", "locs": ["段落4"], "defined_at": "段落1"},
                                    {"term": "AI", "forms": [{"form": "ＡＩ", "locs": ["段落2"]}]}],
                          "abbreviations": [{"abbr": "LMS", "full": "学習管理システム", "defined_at": "段落3"}, {"abbr": ""}]})
    t = {x["term"]: x for x in n["terms"]}
    assert [f["form"] for f in t["ユーザー"]["forms"]] == ["ユーザー", "ユーザ"] and t["ユーザー"]["defined_at"] == (None, 1)
    assert t["ユーザー"]["forms"][1]["locs"] == [(None, 4)]
    assert t["AI"]["forms"][0]["form"] == "ＡＩ"
    assert [a["abbr"] for a in n["abbreviations"]] == ["LMS"]


def test_structure_notes_and_abbreviation_usage(tmp_path):
    from kakikata_review.extract import Block, Document
    from kakikata_review.notes import abbreviation_usage, notes_from_terms, structure_notes
    from kakikata_review.structure import Caption, Heading, Structure
    texts = ["1. はじめに", "LMS を使う（図 1）。", "LMS（学習管理システム）とは何か。", "図 1　全体の構成",
             "表 2 と Fig. 3 に示す。LMS の機能。"]
    doc = Document(tmp_path / "a.docx", "docx", [Block(i + 1, None, t) for i, t in enumerate(texts)], False, "段落")
    doc.blocks[0].heading = True
    st = Structure([Heading(0, 1, "1. はじめに")], [Caption(3, "図", "図1", "図 1　全体の構成")], "llm")
    sn = structure_notes(doc, st)
    assert sn["sections"] == [{"title": "1. はじめに", "loc": (None, 1)}]
    figs = {f["label"]: f for f in sn["figures"]}
    assert figs["図1"]["loc"] == (None, 4) and figs["図1"]["referenced_at"] == [(None, 2)]
    assert figs["表2"]["loc"] is None and figs["図3"]["referenced_at"] == [(None, 5)]   # 題名がない → 参照だけ
    notes = empty_notes()
    merge_notes(notes, notes_from_terms({"abbreviations": [{"abbr": "LMS", "full": "学習管理システム",
                                                            "defined_at": "段落3"}]}))
    abbreviation_usage(doc, notes)
    assert notes["abbreviations"][0]["used_before_definition"] == [(None, 2)]


def test_notes_keep_numbers_and_prompts_use_markers(tmp_path):
    """読書メモの位置は番号で持ち、依頼文には @番号（範囲は @5〜@8）で書く。LLM の「段落N」も受け付ける。"""
    from kakikata_review.notes import notes_from_facts, render_notes, to_range
    n = empty_notes()
    merge_notes(n, notes_from_facts({"summaries": [{"loc": "段落5〜8", "summary": "目的"}, {"loc": "@9〜@23", "summary": "方法"}],
                                     "facts": [{"subject": "回数", "value": "5 回", "loc": "@20"}],
                                     "claims": [{"claim": "結論", "loc": "段落63"}]}))
    assert n["page_summaries"][0]["range"] == ((None, 5), (None, 8))
    assert n["facts"][0]["loc"] == (None, 20) and n["claims"][0]["loc"] == (None, 63)
    text = render_notes(n)
    assert "- @5〜@8: 目的" in text and "- @9〜@23: 方法" in text and "回数 = 5 回（@20）" in text and "段落" not in text
    assert to_range("p.3〜p.5") == (("3", None), ("5", None)) and to_range("@4") == ((None, 4), (None, 4))


def test_prompts_ask_for_marker_positions_and_no_location(tmp_path):
    from kakikata_review.chunking import make_chunks
    from kakikata_review.profiles import load_profile
    from kakikata_review.prompts import notes_messages, review_messages, verify_messages
    doc = _doc(tmp_path, "一行目。\n二行目。\n")
    chunk = make_chunks(doc, 10_000)[0]
    notes = notes_messages(load_profile("default"), doc, chunk, 1, "facts")[-1]["content"]
    assert "@番号 をそのまま" in notes and "@1〜@12" in notes and "「行N」" not in notes
    review = review_messages(load_profile("default"), doc, chunk, 1)[-1]["content"]
    assert '"location"' not in review and "para に @番号 の数字" in review and "段落番号も書かない" in review
    verify = verify_messages(load_profile("default"), doc, [{"type": "表記ゆれ", "description": "d",
                                                             "excerpts": [{"label": "@1", "text": "@1 一行目。"}]}], None)
    assert '"location"' not in verify[-1]["content"] and "〔@1〕" in verify[-1]["content"]
