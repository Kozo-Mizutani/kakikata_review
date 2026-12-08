"""読書メモ（仕様 7.3）の統合・表示・圧縮と、表記ゆれの機械的な検出。"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any

from .extract import Document

NOTE_KEYS = ("sections", "page_summaries", "terms", "abbreviations", "facts", "figures", "claims")


def empty_notes() -> dict[str, list]:
    return {k: [] for k in NOTE_KEYS}


# ---------------------------------------------------------------- 位置の解釈

_LOC_PAGE = re.compile(r"p\.?\s*(\d+)", re.I)
_LOC_PARA = re.compile(r"(?:段落|行|¶|\[)\s*(\d+)")


def parse_loc(loc: Any) -> tuple[str | None, int | None]:
    """"p.3 段落12" / "段落12" / "行5" / "[12]" / "p.3" → (page, para)。"""
    s = str(loc or "")
    m1, m2 = _LOC_PAGE.search(s), _LOC_PARA.search(s)
    return (m1.group(1) if m1 else None, int(m2.group(1)) if m2 else None)


def loc_list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if x not in (None, "")]
    return [str(v)] if str(v) else []


# ---------------------------------------------------------------- 統合

def term_key(term: str) -> str:
    """表記ゆれを同一視するためのキー（NFKC、小文字化、長音・中黒・空白・ハイフンの除去）。"""
    s = unicodedata.normalize("NFKC", term).lower()
    return re.sub(r"[\sー‐\-・･_]", "", s)


def merge_notes(acc: dict[str, list], new: dict[str, Any]) -> dict[str, list]:
    """範囲ごとのメモ（LLM 出力）を累積メモに統合する。"""
    for k in ("sections", "page_summaries", "facts", "claims"):
        for x in new.get(k) or []:
            if isinstance(x, dict):
                acc[k].append(x)
    # 用語は同一視キーでまとめ、表記と位置を合算する
    by_key = {term_key(t.get("term", "")): t for t in acc["terms"]}
    for t in new.get("terms") or []:
        if not isinstance(t, dict) or not t.get("term"):
            continue
        key = term_key(str(t["term"]))
        cur = by_key.get(key)
        if cur is None:
            cur = {"term": str(t["term"]), "forms": [], "defined_at": t.get("defined_at")}
            acc["terms"].append(cur)
            by_key[key] = cur
        if not cur.get("defined_at") and t.get("defined_at"):
            cur["defined_at"] = t.get("defined_at")
        forms = {f["form"]: f for f in cur["forms"]}
        for f in t.get("forms") or [{"form": t["term"], "locs": []}]:
            if not isinstance(f, dict) or not f.get("form"):
                continue
            ex = forms.get(str(f["form"]))
            if ex is None:
                ex = {"form": str(f["form"]), "locs": []}
                cur["forms"].append(ex)
                forms[ex["form"]] = ex
            ex["locs"] += [x for x in loc_list(f.get("locs")) if x not in ex["locs"]]
    by_abbr = {a.get("abbr"): a for a in acc["abbreviations"]}
    for a in new.get("abbreviations") or []:
        if not isinstance(a, dict) or not a.get("abbr"):
            continue
        cur = by_abbr.get(a["abbr"])
        if cur is None:
            cur = {"abbr": a["abbr"], "full": a.get("full"), "defined_at": a.get("defined_at"),
                   "used_before_definition": []}
            acc["abbreviations"].append(cur)
            by_abbr[a["abbr"]] = cur
        for k in ("full", "defined_at"):
            if not cur.get(k) and a.get(k):
                cur[k] = a[k]
        cur["used_before_definition"] += loc_list(a.get("used_before_definition"))
    by_fig = {f.get("label"): f for f in acc["figures"]}
    for f in new.get("figures") or []:
        if not isinstance(f, dict) or not f.get("label"):
            continue
        cur = by_fig.get(f["label"])
        if cur is None:
            cur = {"label": f["label"], "title": f.get("title"), "loc": f.get("loc"), "referenced_at": []}
            acc["figures"].append(cur)
            by_fig[f["label"]] = cur
        for k in ("title", "loc"):
            if not cur.get(k) and f.get(k):
                cur[k] = f[k]
        cur["referenced_at"] += loc_list(f.get("referenced_at"))
    return acc


# ---------------------------------------------------------------- 表示・圧縮

def render_notes(notes: dict[str, list], level: int = 0) -> str:
    """プロンプト用の読書メモ。level が大きいほど簡潔にする。"""
    cut = {0: 400, 1: 120, 2: 50, 3: 0}[min(level, 3)]
    cap = {0: 10_000, 1: 300, 2: 120, 3: 50}[min(level, 3)]
    out: list[str] = []
    if notes["sections"]:
        out.append("【構成】")
        out += [f"- {s.get('title', '')}（{s.get('loc', '')}）" for s in notes["sections"][:cap * 2]]
    if notes["page_summaries"] and cut:
        out.append("【範囲ごとの要約】")
        out += [f"- {s.get('loc', '')}: {str(s.get('summary', ''))[:cut]}" for s in notes["page_summaries"]]
    if notes["terms"]:
        out.append("【用語・表記】（表記: 位置）")
        terms = sorted(notes["terms"], key=lambda t: -len(t.get("forms", [])))
        for t in terms[:cap]:
            forms = " / ".join(f"{f['form']}（{', '.join(f['locs'][:6])}）" for f in t.get("forms", []))
            d = f" 定義: {t['defined_at']}" if t.get("defined_at") else ""
            out.append(f"- {t['term']}: {forms}{d}")
    if notes["abbreviations"]:
        out.append("【略語】")
        for a in notes["abbreviations"][:cap]:
            ub = f" 定義前の使用: {', '.join(a['used_before_definition'][:5])}" if a.get("used_before_definition") else ""
            out.append(f"- {a['abbr']} = {a.get('full') or '（正式名称なし）'} 定義: {a.get('defined_at') or 'なし'}{ub}")
    if notes["facts"]:
        out.append("【数値・事実】")
        out += [f"- {f.get('subject', '')} = {f.get('value', '')}（{f.get('loc', '')}）" for f in notes["facts"][:cap * 2]]
    if notes["figures"]:
        out.append("【図表】")
        for f in notes["figures"][:cap]:
            ref = ", ".join(f.get("referenced_at", [])[:5])
            out.append(f"- {f['label']}「{f.get('title') or ''}」（{f.get('loc') or '位置不明'}） 参照: {ref or 'なし'}")
    if notes["claims"]:
        out.append("【主な主張】")
        out += [f"- {c.get('claim', '')}（{c.get('loc', '')}）" for c in notes["claims"][:cap]]
    return "\n".join(out)


def fit_notes(notes: dict[str, list], budget: int) -> str:
    """読書メモを budget 文字以内に収める（要約を短くし、件数を減らしていく）。"""
    text = ""
    for level in range(4):
        text = render_notes(notes, level)
        if len(text) <= budget:
            return text
    return text[:budget] + "\n……（メモの残りは省略）"


# ---------------------------------------------------------------- 表記ゆれの機械的な検出

_KATAKANA = re.compile(r"[ァ-ヴー・]{3,}")
_ALNUM = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ][A-Za-z0-9Ａ-Ｚａ-ｚ０-９\-]{1,}")


def detect_variants(doc: Document) -> list[dict[str, Any]]:
    """カタカナ語の長音・中黒の有無、英数字の全角半角による表記ゆれを機械的に検出する。"""
    occ: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for b in doc.blocks:
        loc = doc.position(b.page, b.no) or f"p.{b.page}"
        for rx in (_KATAKANA, _ALNUM):
            for m in rx.finditer(b.text):
                w = m.group(0).strip("・").lstrip("ー") if rx is _KATAKANA else m.group(0)
                if len(w) < 2:
                    continue
                key = term_key(w)
                if len(key) < 2:
                    continue
                locs = occ[key][w]
                if loc not in locs:
                    locs.append(loc)
    out = []
    for key, forms in occ.items():
        if len(forms) < 2:
            continue
        # 「サーバ」と「サーバー」は同じキーなので対象、「データ」と「データベース」は別キーなので対象外
        out.append({"key": key, "forms": [{"form": f, "locs": l} for f, l in
                                          sorted(forms.items(), key=lambda x: -len(x[1]))]})
    return out


def detect_style_violations(doc: Document, rules: Any) -> list[dict[str, Any]]:
    """表記ルール（StyleRules）の避ける表記・文体の違反を機械的に検出する。"""
    if rules is None:
        return []
    out: list[dict[str, Any]] = []
    for pf in rules.preferred:
        for avoid in pf.avoid:
            locs = []
            for b in doc.blocks:
                # 避ける表記が推奨表記の一部（例: 避ける「ユーザ」/ 推奨「ユーザー」）の場合は推奨表記を除いて探す
                text = b.text.replace(pf.use, "\u0000") if avoid in pf.use else b.text
                if avoid in text:
                    loc = doc.position(b.page, b.no) or f"p.{b.page}"
                    if loc not in locs:
                        locs.append(loc)
            if locs:
                out.append({"type": "表記ルール", "description": f"「{avoid}」は表記ルールで「{pf.use}」に統一することになっている",
                            "locs": locs[:20], "use": pf.use, "avoid": avoid})
    if rules.style:
        target = re.compile(r"(?:です|ます|でした|ました|でしょう|ません)[。．]" if rules.style == "である"
                            else r"(?:である|だ|であった|であろう)[。．]")
        locs = []
        for b in doc.blocks:
            if target.search(b.text):
                loc = doc.position(b.page, b.no) or f"p.{b.page}"
                if loc not in locs:
                    locs.append(loc)
        if locs:
            other = "です・ます" if rules.style == "である" else "である"
            out.append({"type": "表記ルール", "description": f"文体は「{rules.style}」調に統一することになっているが、「{other}」調の文がある",
                        "locs": locs[:20]})
    return out


def build_glossary(notes: dict[str, list], variants: list[dict[str, Any]], rules: Any = None) -> list[dict[str, Any]]:
    """付録「用語・表記一覧」の元データ。表記ゆれのある用語を先頭にする。"""
    preferred = {}
    if rules is not None:
        for pf in rules.preferred:
            preferred[term_key(pf.use)] = pf.use
    entries: dict[str, dict[str, Any]] = {}
    for t in notes.get("terms", []):
        key = term_key(t["term"])
        entries[key] = {"term": t["term"], "forms": [{"form": f["form"], "count": len(f["locs"]), "locs": f["locs"][:8]}
                                                    for f in t.get("forms", [])],
                        "defined_at": t.get("defined_at") or ""}
    for v in variants:
        e = entries.get(v["key"])
        if e is None:
            e = {"term": v["forms"][0]["form"], "forms": [], "defined_at": ""}
            entries[v["key"]] = e
        have = {f["form"] for f in e["forms"]}
        for f in v["forms"]:
            if f["form"] in have:
                for g in e["forms"]:
                    if g["form"] == f["form"]:
                        g["count"] = max(g["count"], len(f["locs"]))
            else:
                e["forms"].append({"form": f["form"], "count": len(f["locs"]), "locs": f["locs"][:8]})
    out = []
    for key, e in entries.items():
        e["variant"] = len(e["forms"]) > 1
        e["preferred"] = preferred.get(key, "")
        out.append(e)
    out.sort(key=lambda e: (not e["variant"], e["term"]))
    return out
