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
    assert {f["form"] for f in t["forms"]} == {"ユーザー", "ユーザ"} and t["defined_at"] == "p.1"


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
    assert any(x.get("avoid") == "ユーザ" and x["locs"] == ["行2"] for x in v)
    assert any("文体" in x["description"] and x["locs"] == ["行2"] for x in v)


def test_glossary_variants_first():
    n = empty_notes()
    merge_notes(n, {"terms": [{"term": "実験", "forms": [{"form": "実験", "locs": ["p.1"]}]},
                              {"term": "ユーザー", "forms": [{"form": "ユーザー", "locs": ["p.1"]},
                                                           {"form": "ユーザ", "locs": ["p.2"]}]}]})
    g = build_glossary(n, [])
    assert g[0]["term"] == "ユーザー" and g[0]["variant"] and not g[1]["variant"]
