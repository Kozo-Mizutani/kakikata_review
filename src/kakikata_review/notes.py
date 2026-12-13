"""読書メモ（仕様 7.3）の統合・表示・圧縮と、表記ゆれの機械的な検出。"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any, Callable

from .extract import Document, Loc, as_loc

NOTE_KEYS = ("sections", "page_summaries", "terms", "abbreviations", "facts", "figures", "claims")


def empty_notes() -> dict[str, list]:
    return {k: [] for k in NOTE_KEYS}


# ---------------------------------------------------------------- 位置の解釈

_LOC_PAGE = re.compile(r"p\.?\s*(\d+)", re.I)
_LOC_PARA = re.compile(r"(?:段落|行|¶|\[|@)\s*(\d+)")


def parse_loc(loc: Any) -> tuple[str | None, int | None]:
    """"p.3 段落12" / "段落12" / "行5" / "@12" / "[12]" / "p.3" → (page, para)。"""
    s = str(loc or "")
    m1, m2 = _LOC_PAGE.search(s), _LOC_PARA.search(s)
    return (m1.group(1) if m1 else None, int(m2.group(1)) if m2 else None)


def to_loc(v: Any) -> Loc | None:
    """LLM が書いた位置（"@12"、"段落12"、"p.3"）や内部の位置を Loc にする。解釈できなければ None。"""
    loc = as_loc(v)
    if loc is not None:
        return loc
    if v is None or isinstance(v, (list, tuple, dict, bool)):
        return None
    if isinstance(v, int):          # 段落番号だけを数値で書いた場合
        return (None, v)
    page, para = parse_loc(v)
    return (page, para) if page is not None or para is not None else None


def to_locs(v: Any) -> list[Loc]:
    """位置の一覧（文字列 1 つ・一覧・内部の位置）を Loc の一覧にする。解釈できないものは除く。"""
    if v is None:
        return []
    items = [v] if as_loc(v) is not None or not isinstance(v, (list, tuple)) else list(v)
    out: list[Loc] = []
    for x in items:
        loc = to_loc(x)
        if loc is not None and loc not in out:
            out.append(loc)
    return out


_RANGE_SPLIT = re.compile(r"\s*[〜~～\-–—]\s*")


def to_range(v: Any) -> tuple[Loc, Loc] | None:
    """範囲（"@5〜@8"、"段落5〜8"、"段落5〜段落8"、"p.3〜p.5"）を (始まり, 終わり) にする。1 か所なら同じ位置の組。"""
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(as_loc(x) is not None for x in v):
        return as_loc(v[0]), as_loc(v[1])  # type: ignore[return-value]
    s = str(v or "").strip()
    if not s:
        return None
    parts = _RANGE_SPLIT.split(s, maxsplit=1)
    a = to_loc(parts[0])
    if a is None:
        return None
    if len(parts) == 1:
        return a, a
    b = to_loc(parts[1])
    if b is None and re.fullmatch(r"\d+", parts[1]):
        b = (a[0], int(parts[1])) if a[1] is not None else (parts[1], None)
    return (a, b) if b is not None else (a, a)


def loc_text(loc: Loc) -> str:
    """プロンプトに書く位置（@12。ページだけなら p.3）。"""
    page, para = loc
    if para is not None:
        return f"@{para}"
    return f"p.{page}" if page is not None else ""


LocFmt = Callable[[Loc], str]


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
                acc[k].append(x)    # 位置はそれぞれの変換（notes_from_* など）で内部の形にしてある
    # 用語は同一視キーでまとめ、表記と位置を合算する
    by_key = {term_key(t.get("term", "")): t for t in acc["terms"]}
    for t in new.get("terms") or []:
        if not isinstance(t, dict) or not t.get("term"):
            continue
        key = term_key(str(t["term"]))
        cur = by_key.get(key)
        if cur is None:
            cur = {"term": str(t["term"]), "forms": [], "defined_at": to_loc(t.get("defined_at"))}
            acc["terms"].append(cur)
            by_key[key] = cur
        if not cur.get("defined_at") and to_loc(t.get("defined_at")):
            cur["defined_at"] = to_loc(t.get("defined_at"))
        forms = {f["form"]: f for f in cur["forms"]}
        for f in t.get("forms") or [{"form": t["term"], "locs": []}]:
            if not isinstance(f, dict) or not f.get("form"):
                continue
            ex = forms.get(str(f["form"]))
            if ex is None:
                ex = {"form": str(f["form"]), "locs": []}
                cur["forms"].append(ex)
                forms[ex["form"]] = ex
            ex["locs"] += [x for x in to_locs(f.get("locs")) if x not in ex["locs"]]
    by_abbr = {a.get("abbr"): a for a in acc["abbreviations"]}
    for a in new.get("abbreviations") or []:
        if not isinstance(a, dict) or not a.get("abbr"):
            continue
        cur = by_abbr.get(a["abbr"])
        if cur is None:
            cur = {"abbr": a["abbr"], "full": a.get("full"), "defined_at": to_loc(a.get("defined_at")),
                   "used_before_definition": []}
            acc["abbreviations"].append(cur)
            by_abbr[a["abbr"]] = cur
        if not cur.get("full") and a.get("full"):
            cur["full"] = a["full"]
        if not cur.get("defined_at") and to_loc(a.get("defined_at")):
            cur["defined_at"] = to_loc(a.get("defined_at"))
        cur["used_before_definition"] += to_locs(a.get("used_before_definition"))
    by_fig = {f.get("label"): f for f in acc["figures"]}
    for f in new.get("figures") or []:
        if not isinstance(f, dict) or not f.get("label"):
            continue
        cur = by_fig.get(f["label"])
        if cur is None:
            cur = {"label": f["label"], "title": f.get("title"), "loc": to_loc(f.get("loc")), "referenced_at": []}
            acc["figures"].append(cur)
            by_fig[f["label"]] = cur
        if not cur.get("title") and f.get("title"):
            cur["title"] = f["title"]
        if not cur.get("loc") and to_loc(f.get("loc")):
            cur["loc"] = to_loc(f.get("loc"))
        cur["referenced_at"] += to_locs(f.get("referenced_at"))
    return acc


# ---------------------------------------------------------------- 依頼ごとの出力 → 読書メモ（仕様 7.3）

def notes_from_terms(out: dict[str, Any]) -> dict[str, list]:
    """用語・略語の依頼の出力（表記ごとに 1 件の浅い形）を、読書メモの形（用語 → 表記 → 位置）にする。"""
    terms: dict[str, dict[str, Any]] = {}
    for t in out.get("terms") or []:
        if not isinstance(t, dict):
            continue
        if isinstance(t.get("forms"), list):       # 従来の形（用語 → 表記の一覧）もそのまま受け付ける
            merge_notes(n := empty_notes(), {"terms": [t]})
            for x in n["terms"]:
                cur = terms.setdefault(term_key(x["term"]), {"term": x["term"], "forms": [], "defined_at": x.get("defined_at")})  # noqa: E501
                cur["forms"] += x["forms"]
            continue
        term = str(t.get("term") or t.get("form") or "").strip()
        form = str(t.get("form") or term).strip()
        if not term:
            continue
        cur = terms.setdefault(term_key(term), {"term": term, "forms": [], "defined_at": to_loc(t.get("defined_at"))})
        if not cur.get("defined_at") and to_loc(t.get("defined_at")):
            cur["defined_at"] = to_loc(t.get("defined_at"))
        cur["forms"].append({"form": form, "locs": to_locs(t.get("locs"))})
    abbrs = [{"abbr": str(a["abbr"]).strip(), "full": a.get("full"), "defined_at": to_loc(a.get("defined_at")),
              "used_before_definition": to_locs(a.get("used_before_definition"))}
             for a in out.get("abbreviations") or [] if isinstance(a, dict) and str(a.get("abbr") or "").strip()]
    return {"terms": list(terms.values()), "abbreviations": abbrs}


def notes_from_facts(out: dict[str, Any]) -> dict[str, list]:
    """要約・数値・事実・主張の依頼の出力を、読書メモの形にする。"""
    pick = lambda k: [x for x in out.get(k) or [] if isinstance(x, dict)]  # noqa: E731
    summaries = [{"range": to_range(x.get("loc")), "summary": x.get("summary", "")}
                 for x in pick("summaries") + pick("page_summaries")]
    facts = [{"subject": x.get("subject", ""), "value": x.get("value", ""), "loc": to_loc(x.get("loc"))}
             for x in pick("facts")]
    claims = [{"claim": x.get("claim", ""), "loc": to_loc(x.get("loc"))} for x in pick("claims")]
    return {"page_summaries": summaries, "facts": facts, "claims": claims}


_FIG_REF = re.compile(r"(図|表|Fig(?:ure)?\.?|Table|TABLE)\s*([0-9０-９]+|[IVX]{1,5}\b)")
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10,
          "XI": 11, "XII": 12, "XIII": 13, "XIV": 14, "XV": 15}


def figure_label(kind: str, num: str) -> str | None:
    """「図 1」「Fig. 1」「TABLE II」などを「図1」「表2」の形にする。"""
    k = "表" if kind.lower().startswith(("表", "table")) else "図"
    n = unicodedata.normalize("NFKC", num)
    if n.isdigit():
        return f"{k}{int(n)}"
    return f"{k}{_ROMAN[n]}" if n in _ROMAN else None


def structure_notes(doc: Document, structure: Any) -> dict[str, list]:
    """節（見出し）と図表（題名の位置・本文での参照の位置）を、文書の構造と本文から機械的に作る。"""
    pos = lambda i: doc.loc_of(doc.blocks[i])  # noqa: E731
    sections = [{"title": h.title, "loc": pos(h.index)} for h in structure.headings if h.level >= 1]
    figs: dict[str, dict[str, Any]] = {}
    caption_at = set()
    for c in structure.captions:
        m = _FIG_REF.match(doc.blocks[c.index].text.strip())
        label = figure_label(m.group(1), m.group(2)) if m else None
        if not label:
            continue
        caption_at.add(c.index)
        figs.setdefault(label, {"label": label, "title": c.title, "loc": pos(c.index), "referenced_at": []})
    for i, b in enumerate(doc.blocks):
        if i in caption_at or b.heading:
            continue
        for m in _FIG_REF.finditer(b.text):
            label = figure_label(m.group(1), m.group(2))
            if not label:
                continue
            f = figs.setdefault(label, {"label": label, "title": None, "loc": None, "referenced_at": []})
            if pos(i) not in f["referenced_at"]:
                f["referenced_at"].append(pos(i))
    order = lambda f: (f["label"][0], int(re.sub(r"\D", "", f["label"]) or 0))  # noqa: E731
    return {"sections": sections, "figures": sorted(figs.values(), key=order)}


def abbreviation_usage(doc: Document, notes: dict[str, list]) -> None:
    """略語の正式名称を示した位置と、それより前に略語を使った箇所を、本文から機械的に求める。

    LLM は正式名称を自分の知識で補い、最初に使った位置を「定義した位置」と答えることがある（検証: gemma4）。
    そのため、略語と正式名称が同じ段落にある段落、または略語の直前・直後にかっこがある段落（「学習管理システム（LMS」
    「LMS（Learning」）のうち最初のものを、正式名称を示した位置とする。見つからなければ定義なしとする。
    """
    for a in notes.get("abbreviations", []):
        abbr = str(a.get("abbr") or "")
        if len(abbr) < 2:
            a["used_before_definition"] = []
            continue
        rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(abbr)}(?![A-Za-z0-9])") if abbr.isascii() else None
        full = _norm_text(str(a.get("full") or ""))
        paren = re.compile(rf"[（(]\s*{re.escape(abbr)}(?![A-Za-z0-9])|(?<![A-Za-z0-9]){re.escape(abbr)}\s*[（(]")
        di = None
        for i, b in enumerate(doc.blocks):
            if b.heading or not (rx.search(b.text) if rx else abbr in b.text):
                continue
            if paren.search(b.text) or (len(full) >= 2 and full in _norm_text(b.text)):
                di = i
                break
        if di is None:
            a["defined_at"] = None
            a["used_before_definition"] = []
            continue
        a["defined_at"] = doc.loc_of(doc.blocks[di])
        found = []
        for b in doc.blocks[:di]:
            if b.heading:
                continue
            if (rx.search(b.text) if rx else abbr in b.text):
                found.append(doc.loc_of(b))
        a["used_before_definition"] = found[:5]


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).lower()


def render_terms(notes: dict[str, list], budget: int) -> str:
    """用語・略語の依頼に渡す、前の範囲までの用語・略語。"""
    lines = []
    for t in notes["terms"]:
        lines.append(f"- {t['term']}: " + " / ".join(f["form"] for f in t.get("forms", [])))
    for a in notes["abbreviations"]:
        lines.append(f"- {a['abbr']} = {a.get('full') or '（正式名称なし）'}")
    text = "\n".join(lines)
    return text if len(text) <= budget else text[:budget] + "\n……"


# ---------------------------------------------------------------- 表示・圧縮

def render_notes(notes: dict[str, list], level: int = 0, fmt: LocFmt = loc_text) -> str:
    """プロンプト用の読書メモ。level が大きいほど簡潔にする。位置は fmt で書く（既定は @12 の形）。"""
    def one(v: Any) -> str:
        loc = as_loc(v)
        return fmt(loc) if loc is not None else ""

    def many(vs: Any, n: int) -> str:
        return ", ".join(t for t in (one(v) for v in (vs or [])[:n]) if t)

    def rng(v: Any) -> str:
        if not v:
            return ""
        a, b = one(v[0]), one(v[1])
        return a if a == b else f"{a}〜{b}"

    cut = {0: 400, 1: 120, 2: 50, 3: 0}[min(level, 3)]
    cap = {0: 10_000, 1: 300, 2: 120, 3: 50}[min(level, 3)]
    out: list[str] = []
    if notes["sections"]:
        out.append("【構成】")
        out += [f"- {s.get('title', '')}（{one(s.get('loc'))}）" for s in notes["sections"][:cap * 2]]
    if notes["page_summaries"] and cut:
        out.append("【範囲ごとの要約】")
        out += [f"- {rng(s.get('range'))}: {str(s.get('summary', ''))[:cut]}" for s in notes["page_summaries"]]
    if notes["terms"]:
        out.append("【用語・表記】（表記: 位置）")
        terms = sorted(notes["terms"], key=lambda t: -len(t.get("forms", [])))
        for t in terms[:cap]:
            forms = " / ".join(f"{f['form']}（{many(f['locs'], 6)}）" for f in t.get("forms", []))
            d = f" 定義: {one(t['defined_at'])}" if t.get("defined_at") else ""
            out.append(f"- {t['term']}: {forms}{d}")
    if notes["abbreviations"]:
        out.append("【略語】")
        for a in notes["abbreviations"][:cap]:
            ub = f" 定義前の使用: {many(a['used_before_definition'], 5)}" if a.get("used_before_definition") else ""
            out.append(f"- {a['abbr']} = {a.get('full') or '（正式名称なし）'} 定義: {one(a.get('defined_at')) or 'なし'}{ub}")
    if notes["facts"]:
        out.append("【数値・事実】")
        out += [f"- {f.get('subject', '')} = {f.get('value', '')}（{one(f.get('loc'))}）" for f in notes["facts"][:cap * 2]]
    if notes["figures"]:
        out.append("【図表】")
        for f in notes["figures"][:cap]:
            ref = many(f.get("referenced_at"), 5)
            out.append(f"- {f['label']}「{f.get('title') or ''}」（{one(f.get('loc')) or '位置不明'}） 参照: {ref or 'なし'}")
    if notes["claims"]:
        out.append("【主な主張】")
        out += [f"- {c.get('claim', '')}（{one(c.get('loc'))}）" for c in notes["claims"][:cap]]
    return "\n".join(out)


def fit_notes(notes: dict[str, list], budget: int, fmt: LocFmt = loc_text) -> str:
    """読書メモを budget 文字以内に収める（要約を短くし、件数を減らしていく）。"""
    text = ""
    for level in range(4):
        text = render_notes(notes, level, fmt)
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
        loc = doc.loc_of(b)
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
                    loc = doc.loc_of(b)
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
                loc = doc.loc_of(b)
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
                        "defined_at": t.get("defined_at")}
    for v in variants:
        e = entries.get(v["key"])
        if e is None:
            e = {"term": v["forms"][0]["form"], "forms": [], "defined_at": None}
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
